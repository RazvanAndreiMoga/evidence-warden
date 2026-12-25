"""Spec m4-ask-mcp A3: the Ask agent with a fake streaming model."""

import json
from collections.abc import Sequence
from typing import Any, get_args

import pytest
from test_tools import FakeSearch, make_tools

from evidence_warden.agents.ask import (
    MAX_QUESTION_CHARS,
    TOOL_SPECS,
    AnswerEvent,
    Asker,
    AskError,
    AskEvent,
    ClaimsArgs,
    ErrorEvent,
    StepEvent,
    TokenEvent,
    tool_definitions,
    with_cache,
)
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.guard.fence import LABEL
from evidence_warden.llm import FORBIDDEN_PARAMS
from evidence_warden.tools.repo import STATUSES
from support.fake_ask import Call, Clock, FakeModel, Step


def asker(model: FakeModel, **kwargs: Any) -> tuple[Asker, list[RunRecord]]:
    records: list[RunRecord] = []
    tools = make_tools(FakeSearch())
    choice = ModelChoice("asker", "provider/configured-model", "medium")
    agent = Asker(
        tools,
        choice,
        records.append,
        stream=model.stream,
        collect=model.collect,
        clock=Clock(),
        **kwargs,
    )
    return agent, records


def run(agent: Asker, question: str = "What does load do?") -> list[AskEvent]:
    return list(agent.run(question, ask_id="a" * 32))


READ = ("read_lines", {"path": "src/demo/core.py", "start": 20, "end": 22})
ANSWER = Step(text=["`load` builds a ", "`Loader` [src/demo/core.py:20-22]."])


def answer_of(events: Sequence[AskEvent]) -> AnswerEvent:
    found = [e for e in events if isinstance(e, AnswerEvent)]
    assert len(found) == 1
    return found[0]


def test_a_question_that_cost_too_much_must_answer_with_its_next_call() -> None:
    """m7-ui-deploy G4. Every fake call costs $0.01."""
    model = FakeModel([Step(calls=[READ]), Step(calls=[READ]), ANSWER])
    agent, records = asker(model, max_cost_usd=0.02)
    result = answer_of(run(agent)).result
    assert [c.get("tool_choice") for c in model.calls] == [None, None, "none"]
    assert result.checked.status == "grounded"
    assert len(records) == 3
    # Without a limit the same script runs as before.
    free = FakeModel([Step(calls=[READ]), Step(calls=[READ]), ANSWER])
    run(asker(free)[0])
    assert [c.get("tool_choice") for c in free.calls] == [None, None, None]


def test_the_loop_reads_code_then_answers_with_a_kept_citation() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER])
    agent, _ = asker(model)
    events = run(agent)
    assert [type(e) for e in events] == [StepEvent, TokenEvent, TokenEvent, AnswerEvent]
    step = events[0]
    assert isinstance(step, StepEvent)
    assert step.data() == {"step": 1, "tools": [{"name": READ[0], "args": READ[1]}]}
    result = answer_of(events).result
    assert result.checked.status == "grounded"
    assert result.checked.markdown.startswith("`load` builds a `Loader`[^1].")
    assert result.checked.citations[0].url == (
        "https://github.com/acme/demo/blob/" + "c" * 40 + "/src/demo/core.py#L20-L22"
    )
    assert result.steps == 2
    assert [c.name for c in result.tool_calls] == ["read_lines"]
    assert result.model == "provider/answering-model"
    assert result.cost_usd == pytest.approx(0.02)
    assert result.first_token_seconds is not None
    data = answer_of(events).data()
    assert data["status"] == "grounded"
    assert data["ask_id"] == "a" * 32


def test_each_call_is_one_run_with_the_answering_model_and_one_trace() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER])
    agent, records = asker(model)
    run(agent)
    assert [r.kind for r in records] == ["ask", "ask"]
    assert {r.model for r in records} == {"provider/answering-model"}
    assert len({r.trace_id for r in records}) == 1
    assert {r.prompt_version for r in records} == {agent.prompt_version}
    assert agent.prompt_version == f"{load_prompt('asker').version}+{load_prompt('tools').version}"
    assert all(r.ok for r in records)


def test_the_proxy_not_naming_a_model_falls_back_to_the_configured_one() -> None:
    model = FakeModel([Step(text=["Not enough evidence."], model=None)])
    agent, records = asker(model)
    run(agent)
    assert records[0].model == "provider/configured-model"


def test_calls_send_tools_effort_and_no_sampling_parameters() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER])
    agent, _ = asker(model)
    run(agent)
    first = model.calls[0]
    assert first["alias"] == "asker"
    assert first["reasoning_effort"] == "medium"
    assert first["max_tokens"] == 8000
    assert [t["function"]["name"] for t in first["tools"]] == [s.name for s in TOOL_SPECS]
    assert "tool_choice" not in first
    for call in model.calls:
        assert not FORBIDDEN_PARAMS & call.keys()


def test_the_question_and_the_rules_reach_the_model() -> None:
    model = FakeModel([ANSWER])
    agent, _ = asker(model)
    run(agent, "  What does load do?  ")
    system, user = model.calls[0]["messages"][:2]
    assert "at most 8 steps and 20 tool calls" in system["content"][0]["text"]
    assert "Repository: acme/demo at commit " + "c" * 40 in user["content"][0]["text"]
    assert "<question>\nWhat does load do?\n</question>" in user["content"][0]["text"]


def test_tool_results_are_fenced_and_the_latest_message_is_cached() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER])
    agent, _ = asker(model)
    run(agent)
    messages = model.calls[1]["messages"]
    tool = messages[-1]
    assert tool["role"] == "tool"
    assert tool["tool_call_id"] == "call_0_0"
    assert tool["content"][0]["text"].startswith(LABEL)
    assert tool["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert messages[0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in json.dumps(messages[1:-1])


def test_with_cache_does_not_change_the_history() -> None:
    history: list[dict[str, Any]] = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": [{"type": "text", "text": "q"}]},
    ]
    marked = with_cache(history)
    assert marked[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert history[1]["content"] == [{"type": "text", "text": "q"}]


def test_the_last_step_may_not_call_tools_and_is_told_why() -> None:
    model = FakeModel([Step(calls=[READ])])  # it would call tools forever
    agent, records = asker(model, max_steps=3)
    events = run(agent)
    assert len(model.calls) == 3
    assert "tool_choice" not in model.calls[1]
    last = model.calls[2]
    assert last["tool_choice"] == "none"
    assert "step limit" in last["messages"][-1]["content"][0]["text"]
    assert len(records) == 3
    result = answer_of(events).result
    assert result.steps == 3
    assert result.checked.status == "ungrounded"


def test_tool_calls_past_the_budget_are_refused_without_running() -> None:
    reads = [READ, READ, READ]
    model = FakeModel([Step(calls=reads), ANSWER])
    agent, _ = asker(model, max_tool_calls=2)
    result = answer_of(run(agent)).result
    assert [c.error for c in result.tool_calls] == [False, False, True]
    tool_messages = [m for m in model.calls[1]["messages"] if m["role"] == "tool"]
    assert "budget of 2 tool calls is used up" in str(tool_messages[-1]["content"])


@pytest.mark.parametrize(
    ("call", "message"),
    [
        (("rm_rf", {}), "there is no tool 'rm_rf'"),
        (("read_lines", {"path": "x.py"}), "bad arguments for read_lines: start"),
        (("search_code", {"query": "x", "k": 99}), "bad arguments for search_code: k"),
        (("get_claims", {"status": "contradicted"}), "bad arguments for get_claims: status"),
        (("list_pages", {"extra": 1}), "bad arguments for list_pages: extra"),
    ],
)
def test_unknown_tools_and_bad_arguments_get_an_error_and_the_loop_goes_on(
    call: Call, message: str
) -> None:
    model = FakeModel([Step(calls=[call]), ANSWER])
    agent, _ = asker(model)
    result = answer_of(run(agent)).result
    assert result.tool_calls[0].error
    tool = next(m for m in model.calls[1]["messages"] if m["role"] == "tool")
    assert message in str(tool["content"])
    assert len(model.calls) == 2


def test_a_citation_of_lines_never_shown_is_dropped() -> None:
    model = FakeModel([Step(calls=[READ]), Step(text=["It parses [src/demo/core.py:16-17]."])])
    agent, _ = asker(model)
    result = answer_of(run(agent)).result
    assert result.checked.status == "ungrounded"
    assert result.checked.dropped[0].reason == "not shown"


def test_a_failed_model_call_ends_with_an_error_and_keeps_its_run() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER], fail_at=1)
    agent, records = asker(model)
    events = run(agent)
    assert isinstance(events[-1], ErrorEvent)
    assert "RuntimeError: provider down" in events[-1].message
    assert not any(isinstance(e, AnswerEvent) for e in events)
    assert [r.ok for r in records] == [True, False]


def test_an_answer_cut_by_max_tokens_is_flagged() -> None:
    model = FakeModel([Step(text=["Not enough evidence"], finish="length")])
    agent, _ = asker(model)
    assert answer_of(run(agent)).result.checked.truncated


def test_a_cancelled_question_stops_before_the_next_model_call() -> None:
    model = FakeModel([Step(calls=[READ]), ANSWER])
    agent, _ = asker(model)
    events = list(agent.run("What does load do?", cancelled=lambda: True))
    assert len(model.calls) == 1
    assert not any(isinstance(e, AnswerEvent) for e in events)


@pytest.mark.parametrize("question", ["", "   ", "x" * (MAX_QUESTION_CHARS + 1)])
def test_bad_questions_fail_before_any_model_call(question: str) -> None:
    model = FakeModel([ANSWER])
    agent, _ = asker(model)
    with pytest.raises(AskError):
        next(agent.run(question))
    assert model.calls == []


def test_tool_definitions_come_from_the_prompt_file() -> None:
    descriptions = load_prompt("tools")
    definitions = tool_definitions(descriptions)
    by_name = {d["function"]["name"]: d["function"] for d in definitions}
    assert set(by_name) == {
        "search_code",
        "get_symbol",
        "callers",
        "callees",
        "read_lines",
        "get_claims",
        "list_pages",
    }
    assert by_name["read_lines"]["description"] == descriptions.section("read_lines")
    params = by_name["read_lines"]["parameters"]
    assert params["required"] == ["path", "start", "end"]
    assert params["additionalProperties"] is False
    assert "$defs" not in json.dumps(definitions)


def test_the_claim_status_filter_matches_the_tools() -> None:
    status = ClaimsArgs.model_fields["status"].annotation
    literal = next(arg for arg in get_args(status) if arg is not type(None))
    assert set(get_args(literal)) == set(STATUSES)
