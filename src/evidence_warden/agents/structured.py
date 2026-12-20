"""Structured model calls for the agents, with one run record per call (spec, scope 8).

All calls go through `evidence_warden.llm.complete`, so they use a LiteLLM alias, carry a
Langfuse trace ID and never send sampling parameters.
"""

import copy
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, ValidationError

from evidence_warden import llm


@dataclass(frozen=True)
class ModelChoice:
    alias: str
    model: str
    """The provider model behind the alias at the time of the call, for the records."""
    effort: str | None
    """`reasoning_effort` (low, medium, high); None sends none."""


@dataclass(frozen=True)
class RunRecord:
    kind: str
    """plan, draft or repair."""
    page_slug: str | None
    alias: str
    model: str
    effort: str | None
    prompt_version: str
    tokens_in: int
    tokens_out: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    seconds: float
    trace_id: str
    ok: bool


class RunSink(Protocol):
    def __call__(self, record: RunRecord, /) -> None: ...


class StructuredOutputError(RuntimeError):
    """The model's output failed the schema on every attempt."""


CompleteFn = Callable[..., Any]

ATTEMPTS = 2
"""A schema failure is retried once (spec, edge cases)."""


def inline_refs(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The JSON schema with every `$ref` replaced by its definition and `$defs` removed.

    Some providers' structured outputs do not follow references; the schemas here are not
    recursive, so inlining always terminates.
    """
    definitions = dict(schema.get("$defs", {}))

    def resolve(node: Any, seen: tuple[str, ...]) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                name = ref.removeprefix("#/$defs/")
                if name in seen:
                    raise ValueError(f"recursive schema reference {name!r}")
                return resolve(copy.deepcopy(definitions[name]), (*seen, name))
            return {k: resolve(v, seen) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(item, seen) for item in node]
        return node

    result = resolve(dict(schema), ())
    if not isinstance(result, dict):
        raise TypeError("a JSON schema must be an object")
    return result


def response_format(schema: type[BaseModel]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": schema.__name__,
            "schema": inline_refs(schema.model_json_schema()),
            "strict": True,
        },
    }


@dataclass(frozen=True)
class Usage:
    tokens_in: int
    """All input tokens, cached ones included."""
    tokens_out: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float


def read_usage(response: Any) -> Usage:
    """Token counts and cost from a LiteLLM response; missing values count as zero."""
    usage = getattr(response, "usage", None)
    cache_read = getattr(usage, "cache_read_input_tokens", None)
    if cache_read is None:
        details = getattr(usage, "prompt_tokens_details", None)
        cache_read = getattr(details, "cached_tokens", None)
    hidden = getattr(response, "_hidden_params", None) or {}
    return Usage(
        tokens_in=int(getattr(usage, "prompt_tokens", 0) or 0),
        tokens_out=int(getattr(usage, "completion_tokens", 0) or 0),
        cache_read_tokens=int(cache_read or 0),
        cache_write_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        cost_usd=float(hidden.get("response_cost") or 0.0),
    )


def _content(response: Any) -> str:
    choices = getattr(response, "choices", None) or []
    if not choices:
        return ""
    return str(getattr(choices[0].message, "content", None) or "")


def call_structured[T: BaseModel](
    schema: type[T],
    messages: Sequence[Mapping[str, Any]],
    *,
    choice: ModelChoice,
    kind: str,
    prompt_version: str,
    page_slug: str | None,
    sink: RunSink,
    max_tokens: int,
    complete: CompleteFn = llm.complete,
    clock: Callable[[], float] = time.perf_counter,
) -> T:
    """Call the model and parse its output as `schema`, retrying once if it does not parse.

    Every attempt is recorded in `sink`, including failed ones: they are paid for too.
    """
    params: dict[str, Any] = {"response_format": response_format(schema), "max_tokens": max_tokens}
    if choice.effort is not None:
        params["reasoning_effort"] = choice.effort

    problem = ""
    for _ in range(ATTEMPTS):
        trace_id = llm.new_trace_id()
        started = clock()

        def record(
            usage: Usage, ok: bool, trace_id: str = trace_id, started: float = started
        ) -> None:
            sink(
                RunRecord(
                    kind=kind,
                    page_slug=page_slug,
                    alias=choice.alias,
                    model=choice.model,
                    effort=choice.effort,
                    prompt_version=prompt_version,
                    tokens_in=usage.tokens_in,
                    tokens_out=usage.tokens_out,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                    cost_usd=usage.cost_usd,
                    seconds=round(clock() - started, 3),
                    trace_id=trace_id,
                    ok=ok,
                )
            )

        try:
            response = complete(choice.alias, messages, trace_id=trace_id, **params)
        except Exception:
            record(Usage(0, 0, 0, 0, 0.0), ok=False)
            raise
        usage = read_usage(response)
        try:
            parsed = schema.model_validate_json(_content(response))
        except ValidationError as exc:
            record(usage, ok=False)
            problem = _summarise(exc)
            continue
        record(usage, ok=True)
        return parsed
    raise StructuredOutputError(
        f"{kind}: the output failed the {schema.__name__} schema {ATTEMPTS} times ({problem})"
    )


def _summarise(error: ValidationError) -> str:
    first = error.errors()[0]
    where = ".".join(str(p) for p in first.get("loc", ())) or "output"
    return f"{error.error_count()} error(s); first at {where}: {first.get('msg', '')}"
