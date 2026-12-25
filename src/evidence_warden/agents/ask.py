"""The Ask agent (spec: docs/specs/m4-ask-mcp.md, scope 2): a LangGraph tool loop.

`model` streams one call with the shared tools; `tools` runs the calls it asked for; the loop
ends when the model answers, or at the step limit, where the last call may not use tools. `check`
then keeps only citations of lines a tool showed (guard/answers.py). Callers iterate the events:
step, token, answer, or error.
"""

import copy
import json
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from evidence_warden import llm
from evidence_warden.agents.messages import CACHE_CONTROL
from evidence_warden.agents.prompts import Prompt, load_prompt
from evidence_warden.agents.structured import (
    ModelChoice,
    RunRecord,
    RunSink,
    Usage,
    inline_refs,
    read_usage,
)
from evidence_warden.guard.answers import CheckedAnswer, check_answer
from evidence_warden.render import blob_url
from evidence_warden.tools.repo import (
    CLAIMS_LIMIT,
    CLAIMS_MAX,
    SEARCH_K,
    SEARCH_MAX_K,
    RepoTools,
    Shown,
    ToolOutput,
    merge_shown,
)

MAX_STEPS = 8
"""Most model calls per question; the last one may not call tools."""
MAX_TOOL_CALLS = 20
STEP_MAX_TOKENS = 8_000
MAX_QUESTION_CHARS = 500
DEFAULT_EFFORT = "low"

StreamFn = Callable[..., Iterator[Any]]
CollectFn = Callable[[Sequence[Any], Sequence[Mapping[str, Any]]], llm.Collected]


class AskError(ValueError):
    """The question can't be asked (empty, too long); nothing was called."""


# -- tools ----------------------------------------------------------------------------------------


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchArgs(_Args):
    query: str
    k: int = Field(default=SEARCH_K, ge=1, le=SEARCH_MAX_K)


class SymbolArgs(_Args):
    qualname: str


class ReadArgs(_Args):
    path: str
    start: int
    end: int


class ClaimsArgs(_Args):
    path: str | None = None
    symbol: str | None = None
    status: Literal["confirmed", "plausible", "unverifiable", "unverified"] | None = None
    page: str | None = None
    limit: int = Field(default=CLAIMS_LIMIT, ge=1, le=CLAIMS_MAX)


class NoArgs(_Args):
    pass


@dataclass(frozen=True)
class ToolSpec:
    name: str
    args: type[_Args]
    run: Callable[[RepoTools, Any], ToolOutput]


TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec("search_code", SearchArgs, lambda t, a: t.search_code(a.query, a.k)),
    ToolSpec("get_symbol", SymbolArgs, lambda t, a: t.get_symbol(a.qualname)),
    ToolSpec("callers", SymbolArgs, lambda t, a: t.callers(a.qualname)),
    ToolSpec("callees", SymbolArgs, lambda t, a: t.callees(a.qualname)),
    ToolSpec("read_lines", ReadArgs, lambda t, a: t.read_lines(a.path, a.start, a.end)),
    ToolSpec(
        "get_claims",
        ClaimsArgs,
        lambda t, a: t.get_claims(a.path, a.symbol, a.status, a.page, a.limit),
    ),
    ToolSpec("list_pages", NoArgs, lambda t, a: t.list_pages()),
)


def tool_definitions(descriptions: Prompt) -> list[dict[str, Any]]:
    """The tools in the OpenAI function format LiteLLM expects, described from `tools.md`."""
    return [
        {
            "type": "function",
            "function": {
                "name": spec.name,
                "description": descriptions.section(spec.name),
                "parameters": inline_refs(spec.args.model_json_schema()),
            },
        }
        for spec in TOOL_SPECS
    ]


# -- events and results ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolCallRecord:
    step: int
    name: str
    args: dict[str, Any]
    chars: int
    error: bool


@dataclass(frozen=True)
class StepEvent:
    step: int
    tools: tuple[tuple[str, dict[str, Any]], ...]

    def data(self) -> dict[str, Any]:
        return {"step": self.step, "tools": [{"name": n, "args": a} for n, a in self.tools]}


@dataclass(frozen=True)
class TokenEvent:
    text: str

    def data(self) -> dict[str, Any]:
        return {"text": self.text}


@dataclass
class AskResult:
    ask_id: str
    repo: str
    repo_id: int | None
    commit: str
    question: str
    checked: CheckedAnswer
    steps: int
    tool_calls: list[ToolCallRecord]
    records: list[RunRecord]
    alias: str
    model: str
    effort: str | None
    prompt_version: str
    seconds: float
    first_token_seconds: float | None

    @property
    def tokens_in(self) -> int:
        return sum(r.tokens_in for r in self.records)

    @property
    def tokens_out(self) -> int:
        return sum(r.tokens_out for r in self.records)

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.records)

    def data(self) -> dict[str, Any]:
        """The `answer` event (spec, "Server-sent events")."""
        checked = self.checked.as_json()
        return {
            "ask_id": self.ask_id,
            "status": checked["status"],
            "markdown": checked["markdown"],
            "draft": checked["draft"],
            "citations": checked["citations"],
            "dropped": checked["dropped"],
            "uncited": checked["uncited"],
            "truncated": checked["truncated"],
            "steps": self.steps,
            "model": self.model,
            "cost_usd": round(self.cost_usd, 6),
            "seconds": round(self.seconds, 3),
            "first_token_seconds": (
                None if self.first_token_seconds is None else round(self.first_token_seconds, 3)
            ),
        }


@dataclass(frozen=True)
class AnswerEvent:
    result: AskResult

    def data(self) -> dict[str, Any]:
        return self.result.data()


@dataclass(frozen=True)
class ErrorEvent:
    message: str

    def data(self) -> dict[str, Any]:
        return {"message": self.message}


AskEvent = StepEvent | TokenEvent | AnswerEvent | ErrorEvent

EVENT_NAMES: dict[type, str] = {
    StepEvent: "step",
    TokenEvent: "token",
    AnswerEvent: "answer",
    ErrorEvent: "error",
}


def check_question(question: str) -> str:
    text = question.strip()
    if not text:
        raise AskError("the question is empty")
    if len(text) > MAX_QUESTION_CHARS:
        raise AskError(f"the question is {len(text)} characters; the limit is {MAX_QUESTION_CHARS}")
    return text


# -- the graph ------------------------------------------------------------------------------------


class _AskState(TypedDict, total=False):
    messages: list[dict[str, Any]]
    step: int
    pending: list[Any]
    """Tool calls the last model call asked for."""
    draft: str
    finish: str | None
    evidence: list[Shown]
    tool_log: list[ToolCallRecord]
    tool_count: int
    first_token: float | None
    """Seconds from the question to the first text of the latest model call."""
    error: str | None


def with_cache(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A copy with the system prompt and the latest message marked for prompt caching."""
    marked = [dict(m) for m in messages]
    for index in {0, len(marked) - 1}:
        message = copy.deepcopy(marked[index])
        content = message.get("content")
        if isinstance(content, str):
            message["content"] = [
                {"type": "text", "text": content, "cache_control": dict(CACHE_CONTROL)}
            ]
        elif isinstance(content, list) and content:
            content[-1] = {**content[-1], "cache_control": dict(CACHE_CONTROL)}
        marked[index] = message
    return marked


def _text_delta(chunk: Any) -> str:
    choices = getattr(chunk, "choices", None) or []
    if not choices:
        return ""
    delta = getattr(choices[0], "delta", None)
    return str(getattr(delta, "content", None) or "")


def ask_prompt_version() -> str:
    """The versions of the prompt and of the tool descriptions: the model reads both."""
    return f"{load_prompt('asker').version}+{load_prompt('tools').version}"


@dataclass
class Asker:
    tools: RepoTools
    choice: ModelChoice
    sink: RunSink
    stream: StreamFn = llm.stream
    collect: CollectFn = llm.collect
    clock: Callable[[], float] = time.perf_counter
    max_steps: int = MAX_STEPS
    max_tool_calls: int = MAX_TOOL_CALLS
    max_cost_usd: float | None = None
    """Once the calls so far cost this much, the next one must answer (m7-ui-deploy, scope 3)."""
    _specs: dict[str, ToolSpec] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.prompt = load_prompt("asker")
        self.descriptions = load_prompt("tools")
        self.prompt_version = ask_prompt_version()
        self.definitions = tool_definitions(self.descriptions)
        self._specs = {spec.name: spec for spec in TOOL_SPECS}

    def first_messages(self, question: str) -> list[dict[str, Any]]:
        view = self.tools.view
        system = self.prompt.render("system", steps=self.max_steps, tool_calls=self.max_tool_calls)
        task = self.prompt.render("question", repo=view.name, commit=view.commit, question=question)
        return [{"role": "system", "content": system}, {"role": "user", "content": task}]

    def run(
        self,
        question: str,
        *,
        ask_id: str | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> Iterator[AskEvent]:
        """Ask `question`; yields events, ending with one `AnswerEvent` or `ErrorEvent`.

        Raises AskError before any model call when the question is empty or too long.
        """
        text = check_question(question)
        ask_id = ask_id or uuid.uuid4().hex
        trace_id = llm.new_trace_id()
        started = self.clock()
        records: list[RunRecord] = []

        def record(run: RunRecord) -> None:
            records.append(run)
            self.sink(run)

        def model(state: _AskState) -> _AskState:
            writer = get_stream_writer()
            step = state.get("step", 0) + 1
            messages = list(state["messages"])
            spent = sum(r.cost_usd for r in records)
            last = step >= self.max_steps or (
                self.max_cost_usd is not None and spent >= self.max_cost_usd
            )
            if last:
                messages.append({"role": "user", "content": self.prompt.section("last_step")})
            params: dict[str, Any] = {"tools": self.definitions, "max_tokens": STEP_MAX_TOKENS}
            if last:
                params["tool_choice"] = "none"
            if self.choice.effort is not None:
                params["reasoning_effort"] = self.choice.effort
            call_started = self.clock()
            first: float | None = None
            chunks: list[Any] = []
            try:
                for chunk in self.stream(
                    self.choice.alias, with_cache(messages), trace_id=trace_id, **params
                ):
                    chunks.append(chunk)
                    delta = _text_delta(chunk)
                    if delta:
                        if first is None:
                            first = self.clock() - started
                        writer(TokenEvent(delta))
                collected = self.collect(chunks, messages)
            except Exception as exc:  # report and stop; the runs so far are kept
                record(
                    self._record(
                        Usage(0, 0, 0, 0, 0.0), self.choice.model, call_started, trace_id, False
                    )
                )
                return {"error": f"{type(exc).__name__}: {exc}", "step": step}
            usage = read_usage(collected.response)
            record(
                self._record(
                    usage, collected.model or self.choice.model, call_started, trace_id, True
                )
            )
            choice = collected.response.choices[0]
            message = choice.message
            assistant = message.model_dump(exclude_none=True)
            calls = list(getattr(message, "tool_calls", None) or [])
            return {
                "messages": [*messages, assistant],
                "step": step,
                "pending": [] if last else calls,
                "draft": str(getattr(message, "content", None) or ""),
                "finish": getattr(choice, "finish_reason", None),
                "first_token": first,
            }

        def tools(state: _AskState) -> _AskState:
            writer = get_stream_writer()
            step = state["step"]
            calls = state.get("pending", [])
            parsed = [(c.id, c.function.name, c.function.arguments) for c in calls]
            shown_args = []
            for _, name, raw in parsed:
                try:
                    args = json.loads(raw or "{}")
                except json.JSONDecodeError:
                    args = {"raw": raw}
                shown_args.append((name, args if isinstance(args, dict) else {"raw": args}))
            writer(StepEvent(step, tuple(shown_args)))
            messages = list(state["messages"])
            evidence = list(state.get("evidence", []))
            log = list(state.get("tool_log", []))
            count = state.get("tool_count", 0)
            for (call_id, name, _), (_, args) in zip(parsed, shown_args, strict=True):
                count += 1
                output = self._run_tool(name, args, over_budget=count > self.max_tool_calls)
                evidence.extend(output.shown)
                log.append(ToolCallRecord(step, name, args, len(output.text), output.error))
                messages.append({"role": "tool", "tool_call_id": call_id, "content": output.text})
            return {
                "messages": messages,
                "pending": [],
                "evidence": evidence,
                "tool_log": log,
                "tool_count": count,
            }

        def check(state: _AskState) -> _AskState:
            writer = get_stream_writer()
            view = self.tools.view
            checked = check_answer(
                state.get("draft", ""),
                files={path: len(lines) for path, lines in view.files.items()},
                evidence=merge_shown(state.get("evidence", [])),
                url=lambda p, s, e: blob_url(view.url, view.commit, p, s, e),
                truncated=state.get("finish") == "length",
                flagged=view.flagged,
            )
            result = AskResult(
                ask_id=ask_id,
                repo=view.name,
                repo_id=view.repo_id,
                commit=view.commit,
                question=text,
                checked=checked,
                steps=state.get("step", 0),
                tool_calls=list(state.get("tool_log", [])),
                records=list(records),
                alias=self.choice.alias,
                model=records[-1].model if records else self.choice.model,
                effort=self.choice.effort,
                prompt_version=self.prompt_version,
                seconds=round(self.clock() - started, 3),
                first_token_seconds=state.get("first_token"),
            )
            writer(AnswerEvent(result))
            return {}

        def after_model(state: _AskState) -> str:
            if state.get("error"):
                return END
            if state.get("pending") and not cancelled():
                return "tools"
            return "check" if not cancelled() else END

        def after_tools(state: _AskState) -> str:
            return END if cancelled() else "model"

        graph = StateGraph(_AskState)
        graph.add_node("model", model)
        graph.add_node("tools", tools)
        graph.add_node("check", check)
        graph.add_edge(START, "model")
        graph.add_conditional_edges("model", after_model, ["tools", "check", END])
        graph.add_conditional_edges("tools", after_tools, ["model", END])
        graph.add_edge("check", END)
        compiled = graph.compile()
        initial: _AskState = {"messages": self.first_messages(text), "step": 0}
        error: str | None = None
        for event in compiled.stream(
            initial,
            stream_mode=["custom", "updates"],
            config={"recursion_limit": 2 * self.max_steps + 5},
        ):
            mode, payload = event
            if mode == "custom" and isinstance(payload, AskEvent):
                yield payload
            elif isinstance(payload, dict):
                for update in payload.values():
                    if isinstance(update, dict) and update.get("error"):
                        error = update["error"]
        if error:
            yield ErrorEvent(error)

    def _run_tool(self, name: str, args: dict[str, Any], *, over_budget: bool) -> ToolOutput:
        if over_budget:
            return ToolOutput(
                f"error: the budget of {self.max_tool_calls} tool calls is used up; answer from "
                "what you have",
                error=True,
            )
        spec = self._specs.get(name)
        if spec is None:
            return ToolOutput(
                f"error: there is no tool {name!r}; use one of {', '.join(self._specs)}",
                error=True,
            )
        try:
            parsed = spec.args.model_validate(args)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first.get("loc", ())) or "arguments"
            return ToolOutput(
                f"error: bad arguments for {name}: {where}: {first['msg']}", error=True
            )
        return spec.run(self.tools, parsed)

    def _record(
        self, usage: Usage, model: str, started: float, trace_id: str, ok: bool
    ) -> RunRecord:
        return RunRecord(
            kind="ask",
            page_slug=None,
            alias=self.choice.alias,
            model=model,
            effort=self.choice.effort,
            prompt_version=self.prompt_version,
            tokens_in=usage.tokens_in,
            tokens_out=usage.tokens_out,
            cache_read_tokens=usage.cache_read_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            cost_usd=usage.cost_usd,
            seconds=round(self.clock() - started, 3),
            trace_id=trace_id,
            ok=ok,
        )
