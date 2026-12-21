"""C5: the page graph with a fake model."""

import json
from collections.abc import Mapping, Sequence
from typing import Any

import litellm
import pytest

from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import Citation, DraftClaim, RepairedClaim, Section
from evidence_warden.agents.structured import ModelChoice, RunRecord, StructuredOutputError
from evidence_warden.agents.writer import (
    MAX_CLAIMS,
    ClaimState,
    EmptyContextError,
    PageResult,
    PageWriter,
    apply_repairs,
    cut_claims,
    format_failures,
)
from evidence_warden.guard.citations import CheckError
from support.demo_repo import demo_view

VIEW = demo_view()
SPEC = PageSpec(
    slug="core",
    position=2,
    kind="module",
    title="Core",
    focus="How loading works.",
    paths=["src/demo/core.py"],
    symbols=[],
)
CORE = "src/demo/core.py"


def claim(text: str, *cites: tuple[str, int, int], kind: str = "behavior") -> dict[str, Any]:
    return {
        "text": text,
        "kind": kind,
        "citations": [{"path": p, "start": s, "end": e} for p, s, e in cites],
    }


GOOD = claim("`load` returns the result of `Loader.run`.", (CORE, 20, 22))
UNGROUNDED = claim("`parse_line` is called by `load`.", (CORE, 20, 22))
GROUNDED = claim("`Loader.run` calls `parse_line`.", (CORE, 16, 17))
NO_FILE = claim("Settings come from a file.", ("src/demo/missing.py", 1, 2))


def output(
    sections: Sequence[dict[str, Any]] = (),
    *,
    title: str = "",
    repaired: Sequence[dict[str, Any]] = (),
    dropped: Sequence[str] = (),
) -> str:
    return json.dumps(
        {
            "title": title,
            "sections": list(sections),
            "repaired": list(repaired),
            "dropped": list(dropped),
        }
    )


def draft(*claims: dict[str, Any], title: str = "Core loading") -> str:
    return output([{"heading": "Loading", "claims": list(claims)}], title=title)


def repairs(fixed: Sequence[tuple[str, dict[str, Any]]] = (), dropped: Sequence[str] = ()) -> str:
    return output(repaired=[{"id": i, **c} for i, c in fixed], dropped=dropped)


class FakeModel:
    """Answers drafts and repairs (told apart by the failures in a repair task) from scripts."""

    def __init__(self, drafts: Sequence[str], repairs: Sequence[str] = ()) -> None:
        self.scripts = {"draft": list(drafts), "repair": list(repairs)}
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        assert params["response_format"]["json_schema"]["name"] == "WriterOutput"
        task = messages[-1]["content"][-1]["text"]
        kind = "repair" if "\nfailed:\n" in task else "draft"
        self.calls.append({"kind": kind, "messages": messages, **params})
        content = self.scripts[kind].pop(0)
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}]
        )
        response._hidden_params["response_cost"] = 0.01
        return response

    def kinds(self) -> list[str]:
        return [c["kind"] for c in self.calls]


def writer(model: FakeModel) -> tuple[PageWriter, list[RunRecord], list[PageResult]]:
    records: list[RunRecord] = []
    saved: list[PageResult] = []
    page_writer = PageWriter(
        VIEW,
        ModelChoice("cheap", "test/model", "medium"),
        records.append,
        complete=model,
        save_page=saved.append,
    )
    return page_writer, records, saved


def test_a_valid_draft_is_saved_without_repair() -> None:
    model = FakeModel([draft(GOOD, GROUNDED)])
    page_writer, records, saved = writer(model)
    result = page_writer.write(SPEC)
    assert model.kinds() == ["draft"]
    assert saved == [result]
    assert result.title == "Core loading"
    assert [c.id for c in result.published()] == ["c1", "c2"]
    assert result.stats["claims_drafted"] == 2
    assert result.stats["valid_at_draft"] == 2
    assert result.stats["valid_location_at_draft"] == 2
    assert result.stats["rounds"] == 0
    assert result.stats["published"] == 2
    assert result.stats["pack_files"] == 1
    assert result.prompt_version == load_prompt("writer").version
    assert [(r.kind, r.page_slug, r.ok) for r in records] == [("draft", "core", True)]


def test_invalid_claims_are_repaired_then_dropped() -> None:
    model = FakeModel(
        [draft(GOOD, UNGROUNDED, NO_FILE)],
        [repairs(fixed=[("c2", GROUNDED)]), repairs(dropped=["c3"])],
    )
    page_writer, records, _ = writer(model)
    result = page_writer.write(SPEC)
    assert model.kinds() == ["draft", "repair", "repair"]
    stats = result.stats
    assert stats["valid_at_draft"] == 1
    assert stats["valid_location_at_draft"] == 2  # the ungrounded claim cites real lines
    assert stats["draft_failures"] == {"grounding": 1, "path": 1}
    examples = stats["draft_failure_examples"]
    assert [e["text"] for e in examples] == [UNGROUNDED["text"], NO_FILE["text"]]
    assert examples[1]["errors"][0]["check"] == "path"
    assert examples[1]["citations"] == NO_FILE["citations"]
    assert stats["valid_after_round"] == [2, 2]
    assert stats["dropped"] == 1
    assert stats["repaired"] == 1
    assert stats["published"] == 2
    assert stats["rounds"] == 2
    assert [(c.id, c.repair_round) for c in result.claims] == [("c1", 0), ("c2", 1)]
    assert [r.kind for r in records] == ["draft", "repair", "repair"]


def test_repair_reuses_the_cached_data_and_lists_only_failing_claims() -> None:
    model = FakeModel([draft(GOOD, UNGROUNDED)], [repairs(fixed=[("c2", GROUNDED)])])
    page_writer, _, _ = writer(model)
    page_writer.write(SPEC)
    draft_call, repair_call = model.calls
    draft_data, draft_task = draft_call["messages"][1]["content"]
    repair_data, repair_task = repair_call["messages"][1]["content"]
    assert draft_call["messages"][0] == repair_call["messages"][0]
    assert draft_data == repair_data
    # the same schema keeps the request prefix identical, so the cache entry is shared
    assert draft_call["response_format"] == repair_call["response_format"]
    assert draft_data["cache_control"] == {"type": "ephemeral"}
    assert "Focus: How loading works." in draft_task["text"]
    assert "id: c2" in repair_task["text"]
    assert "id: c1" not in repair_task["text"]
    assert "`parse_line` does not appear in the cited lines" in repair_task["text"]
    assert draft_call["max_tokens"] > repair_call["max_tokens"]


def test_at_most_two_repair_rounds_then_invalid_claims_are_stored_unpublished() -> None:
    model = FakeModel([draft(GOOD, NO_FILE)], [repairs(), repairs()])
    page_writer, _, saved = writer(model)
    result = page_writer.write(SPEC)
    assert model.kinds() == ["draft", "repair", "repair"]
    assert [c.id for c in result.claims] == ["c1", "c2"]
    assert [c.id for c in result.published()] == ["c1"]
    stuck = result.claims[1]
    assert not stuck.valid
    assert stuck.repair_round == 2
    assert stuck.errors[0].check == "path"
    assert saved == [result]


def test_a_schema_failure_is_retried_once() -> None:
    model = FakeModel(['{"title": "missing sections"}', draft(GOOD)])
    page_writer, records, _ = writer(model)
    result = page_writer.write(SPEC)
    assert result.stats["published"] == 1
    assert [(r.kind, r.ok) for r in records] == [("draft", False), ("draft", True)]


def test_two_schema_failures_fail_the_page_without_saving() -> None:
    model = FakeModel(["nope", "still nope"])
    page_writer, records, saved = writer(model)
    with pytest.raises(StructuredOutputError):
        page_writer.write(SPEC)
    assert saved == []
    assert len(records) == 2


def test_claims_beyond_the_limit_are_cut() -> None:
    model = FakeModel([draft(*[GOOD] * (MAX_CLAIMS + 4))])
    page_writer, _, _ = writer(model)
    result = page_writer.write(SPEC)
    assert len(result.claims) == MAX_CLAIMS
    assert result.stats["over_limit"] == 4
    assert result.stats["claims_drafted"] == MAX_CLAIMS


def test_a_draft_past_the_limit_keeps_every_section() -> None:
    sections = [
        {"heading": "Big", "claims": [GOOD] * (MAX_CLAIMS + 10)},
        {"heading": "Small", "claims": [GROUNDED] * 3},
    ]
    model = FakeModel([output(sections, title="Core")])
    page_writer, _, _ = writer(model)
    result = page_writer.write(SPEC)
    assert [c.section for c in result.claims] == ["Big"] * (MAX_CLAIMS - 3) + ["Small"] * 3
    assert [c.id for c in result.claims] == [f"c{n}" for n in range(1, MAX_CLAIMS + 1)]
    assert [c.position for c in result.claims] == list(range(MAX_CLAIMS))
    assert result.stats["over_limit"] == 13


def test_cut_claims_takes_claims_from_each_section_in_turn() -> None:
    def section(heading: str, n: int) -> Section:
        claims = [DraftClaim.model_validate(claim(f"{heading}{i}", (CORE, 1, 2))) for i in range(n)]
        return Section(heading=heading, claims=claims)

    sections = [section("A", 3), section("B", 1), section("C", 2)]
    kept = cut_claims(sections, 4)
    assert [c.text for _, c in kept] == ["A0", "A1", "B0", "C0"]
    assert [h for h, _ in kept] == ["A", "A", "B", "C"]
    assert len(cut_claims(sections, 10)) == 6


def test_the_draft_task_states_the_claim_limit() -> None:
    model = FakeModel([draft(GOOD)])
    page_writer, _, _ = writer(model)
    page_writer.write(SPEC)
    task = model.calls[0]["messages"][-1]["content"][-1]["text"]
    assert f"at most {MAX_CLAIMS} claims" in task


# -- nodes on their own --------------------------------------------------------------------------


def state_claim(cid: str, *, valid: bool, dropped: bool = False) -> ClaimState:
    errors = () if valid else (CheckError("path", "'x.py' is not an indexed file", 0),)
    return ClaimState(
        id=cid,
        section="S",
        position=0,
        text="Text.",
        kind="behavior",
        citations=(Citation(path="x.py", start=1, end=2),),
        errors=errors,
        checked=True,
        dropped=dropped,
    )


def test_apply_repairs_replaces_drops_and_leaves_the_rest() -> None:
    claims = [
        state_claim("c1", valid=True),
        state_claim("c2", valid=False),
        state_claim("c3", valid=False),
        state_claim("c4", valid=False),
    ]
    fixed = [
        RepairedClaim.model_validate({"id": "c2", **GROUNDED}),
        RepairedClaim.model_validate({"id": "c1", **NO_FILE}),
    ]
    out = apply_repairs(claims, fixed, ["c3"], 1)
    assert out[0] == claims[0]  # valid claims are never touched
    assert (out[1].text, out[1].checked, out[1].repair_round) == (GROUNDED["text"], False, 1)
    assert (out[2].dropped, out[2].repair_round) == (True, 1)
    assert (out[3].errors, out[3].repair_round) == (claims[3].errors, 1)


def test_the_check_node_checks_only_unchecked_claims() -> None:
    page_writer, _, _ = writer(FakeModel([]))
    fresh = ClaimState(
        "c1", "S", 0, "`load` loads.", "behavior", (Citation(path=CORE, start=20, end=22),)
    )
    old = state_claim("c2", valid=False)
    update = page_writer.check({"claims": [fresh, old], "round": 1, "stats": {}})
    checked = update["claims"]
    assert checked[0].valid
    assert checked[1] is old
    assert update["stats"]["valid_after_round"] == [1]


def test_format_failures_shows_citations_and_reasons() -> None:
    text = format_failures([state_claim("c7", valid=False)])
    assert text.split("\n") == [
        "id: c7",
        "section: S",
        "kind: behavior",
        "text: Text.",
        "citations: x.py lines 1-2",
        "failed:",
        "  - path: citation 1: 'x.py' is not an indexed file",
    ]


def test_an_empty_context_pack_fails_before_any_model_call() -> None:
    model = FakeModel([])
    page_writer, records, saved = writer(model)
    empty = SPEC.model_copy(update={"kind": "configuration", "paths": []})  # no search: no hits
    with pytest.raises(EmptyContextError, match="no excerpts"):
        page_writer.write(empty)
    assert model.calls == []
    assert records == []
    assert saved == []
