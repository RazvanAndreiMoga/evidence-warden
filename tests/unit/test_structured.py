"""C6: structured model calls and prompt versions."""

import hashlib
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

import litellm
import pytest

from evidence_warden.agents.prompts import PROMPT_DIR, load_prompt, parse_prompt, version_of
from evidence_warden.agents.schemas import PagePlan, WriterOutput
from evidence_warden.agents.structured import (
    ModelChoice,
    RunRecord,
    StructuredOutputError,
    call_structured,
    inline_refs,
    read_usage,
    response_format,
)
from evidence_warden.llm import FORBIDDEN_PARAMS

CHOICE = ModelChoice(alias="cheap", model="anthropic/test-model", effort="medium")
GOOD = json.dumps(
    {
        "title": "Loading",
        "sections": [
            {
                "heading": "Basics",
                "claims": [
                    {
                        "text": "It loads.",
                        "kind": "behavior",
                        "citations": [{"path": "a.py", "start": 1, "end": 2}],
                    }
                ],
            }
        ],
        "repaired": [],
        "dropped": [],
    }
)


def model_response(
    content: str, *, cost: float = 0.002, cache_write: int = 0
) -> litellm.ModelResponse:
    usage = litellm.Usage(
        prompt_tokens=1000,
        completion_tokens=200,
        total_tokens=1200,
        cache_read_input_tokens=800,
        cache_creation_input_tokens=cache_write,
    )
    response = litellm.ModelResponse(
        choices=[
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        usage=usage,
    )
    response._hidden_params["response_cost"] = cost
    return response


class FakeModel:
    def __init__(self, *contents: str) -> None:
        self.contents: Iterator[str] = iter(contents)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        self.calls.append({"alias": alias, "messages": messages, **params})
        return model_response(next(self.contents))


def run(model: FakeModel, effort: str | None = "medium") -> tuple[WriterOutput, list[RunRecord]]:
    records: list[RunRecord] = []
    ticks = iter(range(100))
    draft = call_structured(
        WriterOutput,
        [{"role": "user", "content": "write"}],
        choice=ModelChoice("cheap", "anthropic/test-model", effort),
        kind="draft",
        prompt_version="test-version",
        page_slug="loading",
        sink=records.append,
        max_tokens=4000,
        complete=model,
        clock=lambda: float(next(ticks)),
    )
    return draft, records


def walk(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from walk(item)


@pytest.mark.parametrize("schema", [PagePlan, WriterOutput])
def test_response_format_is_a_strict_inline_json_schema(schema: Any) -> None:
    fmt = response_format(schema)
    assert fmt["type"] == "json_schema"
    assert fmt["json_schema"]["name"] == schema.__name__
    assert fmt["json_schema"]["strict"] is True
    body = fmt["json_schema"]["schema"]
    assert "$ref" not in json.dumps(body)
    assert "$defs" not in body
    objects = [n for n in walk(body) if n.get("type") == "object"]
    assert objects
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert set(obj["required"]) == set(obj["properties"])


def test_inline_refs_rejects_recursion() -> None:
    schema = {"$defs": {"A": {"properties": {"a": {"$ref": "#/$defs/A"}}}}, "$ref": "#/$defs/A"}
    with pytest.raises(ValueError, match="recursive"):
        inline_refs(schema)


def test_a_call_sends_schema_and_effort_and_no_sampling_parameters() -> None:
    model = FakeModel(GOOD)
    draft, records = run(model)
    assert draft.sections[0].claims[0].citations[0].end == 2
    (call,) = model.calls
    assert call["alias"] == "cheap"
    assert call["reasoning_effort"] == "medium"
    assert call["max_tokens"] == 4000
    assert call["response_format"] == response_format(WriterOutput)
    assert re.fullmatch(r"[0-9a-f]{32}", call["trace_id"])
    assert not FORBIDDEN_PARAMS & call.keys()
    assert records == [
        RunRecord(
            kind="draft",
            page_slug="loading",
            alias="cheap",
            model="anthropic/test-model",
            effort="medium",
            prompt_version="test-version",
            tokens_in=1000,
            tokens_out=200,
            cache_read_tokens=800,
            cache_write_tokens=0,
            cost_usd=0.002,
            seconds=1.0,
            trace_id=call["trace_id"],
            ok=True,
        )
    ]


def test_no_effort_sends_no_reasoning_effort() -> None:
    model = FakeModel(GOOD)
    run(model, effort=None)
    assert "reasoning_effort" not in model.calls[0]


def test_a_schema_failure_is_retried_once_and_both_attempts_are_recorded() -> None:
    model = FakeModel('{"title": "x"}', GOOD)
    draft, records = run(model)
    assert draft.title == "Loading"
    assert [r.ok for r in records] == [False, True]
    assert records[0].trace_id != records[1].trace_id
    assert records[0].cost_usd == 0.002  # a failed attempt is still paid for


def test_two_schema_failures_raise() -> None:
    model = FakeModel(
        "not json", '{"title": "x", "sections": [], "repaired": [], "dropped": [], "extra": 1}'
    )
    records: list[RunRecord] = []
    with pytest.raises(StructuredOutputError, match="failed the WriterOutput schema 2 times"):
        call_structured(
            WriterOutput,
            [],
            choice=CHOICE,
            kind="draft",
            prompt_version="v",
            page_slug=None,
            sink=records.append,
            max_tokens=10,
            complete=model,
        )
    assert [r.ok for r in records] == [False, False]


def test_a_provider_error_is_recorded_and_raised() -> None:
    def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("proxy down")

    records: list[RunRecord] = []
    with pytest.raises(RuntimeError, match="proxy down"):
        call_structured(
            WriterOutput,
            [],
            choice=CHOICE,
            kind="plan",
            prompt_version="v",
            page_slug=None,
            sink=records.append,
            max_tokens=10,
            complete=broken,
        )
    assert len(records) == 1
    assert not records[0].ok
    assert records[0].tokens_in == 0


def test_read_usage_falls_back_to_prompt_token_details_and_zero() -> None:
    usage = read_usage(model_response("{}", cost=0.5, cache_write=150))
    assert (
        usage.tokens_in,
        usage.tokens_out,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
        usage.cost_usd,
    ) == (1000, 200, 800, 150, 0.5)
    empty = read_usage(object())
    assert (empty.tokens_in, empty.cache_read_tokens, empty.cache_write_tokens) == (0, 0, 0)
    assert empty.cost_usd == 0.0


# -- prompt files --------------------------------------------------------------------------------


def test_a_prompt_version_is_the_hash_of_its_file() -> None:
    for name in ("planner", "writer"):
        text = (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")
        expected = hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()[:12]
        assert load_prompt(name).version == expected


def test_line_endings_do_not_change_the_version() -> None:
    lf = "note\n<!-- section: system -->\nHello $name.\n"
    assert parse_prompt("x", lf).version == parse_prompt("x", lf.replace("\n", "\r\n")).version
    assert version_of(lf) != version_of(lf + " ")


def test_sections_drop_the_preamble_and_fill_placeholders() -> None:
    prompt = parse_prompt(
        "x",
        "for people only\n<!-- section: system -->\nYou help.\n<!-- section: task -->\nDo $job.\n",
    )
    assert prompt.sections == {"system": "You help.", "task": "Do $job."}
    assert prompt.render("task", job="it") == "Do it."
    with pytest.raises(KeyError):
        prompt.render("task")
    with pytest.raises(KeyError, match="no section"):
        prompt.section("repair")


def test_a_file_without_sections_or_with_repeated_ones_is_rejected() -> None:
    with pytest.raises(ValueError, match="no `<!-- section"):
        parse_prompt("x", "just text")
    with pytest.raises(ValueError, match="repeats"):
        parse_prompt("x", "<!-- section: a -->\n1\n<!-- section: a -->\n2")


def test_the_real_prompts_have_their_sections_and_placeholders() -> None:
    planner = load_prompt("planner")
    assert "untrusted" in planner.section("system")
    planner.render("task", repo="o/n", commit="abc")
    writer = load_prompt("writer")
    assert "untrusted" in writer.section("system")
    writer.render(
        "draft", kind="module", title="T", repo="o/n", commit="abc", focus="F", max_claims=30
    )
    writer.render("repair", title="T", failures="- c1 ...")
