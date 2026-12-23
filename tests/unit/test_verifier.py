"""C1-C3: what the verifier sees, how claims are batched, and how labels are applied."""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import litellm
import pytest

from evidence_warden.agents.context import RepoView
from evidence_warden.agents.schemas import Citation, ClaimLabel, VerifierOutput
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import (
    MAX_REASON_CHARS,
    Batch,
    Verdict,
    Verifier,
    VerifyClaim,
    VerifyError,
    apply_labels,
    batch_task,
    citation_ranges,
    claim_ranges,
    make_batches,
    verify_repository,
)
from support.demo_repo import COMMIT, TEXTS, demo_view

VIEW = demo_view()
CORE = "src/demo/core.py"
PARSE = "src/demo/parse.py"
CHOICE = ModelChoice("verifier", "test/verifier-model", "medium")


def cite(path: str, start: int, end: int) -> Citation:
    return Citation(path=path, start=start, end=end)


def vclaim(key: str, text: str, *cites: tuple[str, int, int], page: str = "page") -> VerifyClaim:
    return VerifyClaim(key, text, tuple(cite(*c) for c in cites), page)


# -- C1: what the verifier sees ------------------------------------------------------------------


def test_a_citation_shows_its_lines_a_margin_and_the_enclosing_headers() -> None:
    # Line 17 is inside `Loader.run` (16-17), inside `class Loader` (10).
    assert citation_ranges(VIEW, cite(CORE, 17, 17)) == [(10, 10), (14, 20)]


def test_the_margin_is_clipped_to_the_file() -> None:
    assert citation_ranges(VIEW, cite(CORE, 1, 1)) == [(1, 4)]
    assert citation_ranges(VIEW, cite(CORE, 22, 22)) == [(19, 22)]


def test_a_long_header_shows_its_first_three_lines_and_its_last() -> None:
    params = "".join(f"    p{i},\n" for i in range(8))
    body = "".join(f"    x{i} = {i}\n" for i in range(20))
    view = RepoView.from_texts(
        "acme/long", "https://github.com/acme/long", COMMIT, {"m.py": f"def f(\n{params}):\n{body}"}
    )
    # `def f(` is line 1, the header ends on line 10 (`):`), the body runs to line 30.
    assert citation_ranges(view, cite("m.py", 25, 25)) == [(1, 3), (10, 10), (22, 28)]


def test_a_text_file_shows_only_the_lines_and_the_margin() -> None:
    assert citation_ranges(VIEW, cite("pyproject.toml", 4, 5)) == [(1, 8)]


class FakeModel:
    """Labels every claim of a task: contradicted if its text says "wrong", else confirmed.

    `drop` leaves claims (by text) out of the first answer for them, `never` out of every answer;
    `script` replaces answers outright.
    """

    def __init__(
        self,
        *,
        drop: Sequence[str] = (),
        never: Sequence[str] = (),
        script: Sequence[str] = (),
        edit: Callable[[list[dict[str, str]]], list[dict[str, str]]] | None = None,
    ) -> None:
        self.drop = set(drop)
        self.never = set(never)
        self.script = list(script)
        self.edit = edit
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        self.calls.append({"alias": alias, "messages": messages, **params})
        task = messages[-1]["content"][-1]["text"]
        if self.script:
            content = self.script.pop(0)
        else:
            labels = []
            for local, text in re.findall(r"^- (c\d+): (.*)$", task, flags=re.M):
                if text in self.never:
                    continue
                if text in self.drop:
                    self.drop.discard(text)
                    continue
                label = "contradicted" if "wrong" in text else "confirmed"
                labels.append({"id": local, "label": label, "reason": f"Line shows it ({local})."})
            if self.edit is not None:
                labels = self.edit(labels)
            content = json.dumps({"labels": labels})
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}]
        )
        response._hidden_params["response_cost"] = 0.001
        return response

    def text(self, call: int = 0) -> str:
        messages = self.calls[call]["messages"]
        return "\n".join(
            m["content"]
            if isinstance(m["content"], str)
            else "\n".join(b["text"] for b in m["content"])
            for m in messages
        )


def verifier(model: FakeModel, **kwargs: Any) -> tuple[Verifier, list[RunRecord]]:
    records: list[RunRecord] = []
    return Verifier(VIEW, CHOICE, records.append, complete=model, **kwargs), records


def test_the_prompt_holds_only_the_claims_their_citations_and_the_code() -> None:
    model = FakeModel()
    v, _ = verifier(model)
    claim = vclaim("7", "`run` calls `parse_line`.", (CORE, 17, 17), page="secret-page-slug")
    v.run([claim])
    text = model.text()
    assert "- c1: `run` calls `parse_line`.\n  cites: src/demo/core.py:17" in text
    assert "17|         return parse_line(self.path)" in text
    assert '<repository_data source="acme/demo@cccccccccccc">' in text
    assert "secret-page-slug" not in text
    assert "behavior" not in text  # the claim's kind
    assert "writer" not in text.lower().replace("wrote each claim", "")
    assert " 1| " not in text  # lines outside the citation, margin and headers


def test_the_system_prompt_carries_the_label_definitions() -> None:
    model = FakeModel()
    v, _ = verifier(model)
    v.run([vclaim("1", "x", (CORE, 17, 17))])
    system = model.calls[0]["messages"][0]["content"]
    for label in ("`confirmed`", "`plausible`", "`unverifiable`", "`contradicted`"):
        assert label in system
    assert "$" not in system


# -- C2: batches ---------------------------------------------------------------------------------


def test_claims_are_grouped_by_their_first_file_and_sorted_by_line() -> None:
    claims = [
        vclaim("a", "a", (CORE, 20, 22)),
        vclaim("b", "b", (PARSE, 1, 2)),
        vclaim("c", "c", (CORE, 16, 17)),
        vclaim("d", "d", (PARSE, 5, 6), (CORE, 20, 20)),
    ]
    batches = make_batches(VIEW, claims)
    assert [[c.key for c in b.claims] for b in batches] == [["c", "a"], ["b", "d"]]


def test_a_batch_holds_at_most_the_claim_limit() -> None:
    claims = [vclaim(str(n), f"claim {n}", (CORE, n, n)) for n in range(1, 8)]
    batches = make_batches(VIEW, claims, max_claims=3)
    assert [len(b.claims) for b in batches] == [3, 3, 1]


def test_a_batch_stays_within_the_character_budget() -> None:
    claims = [vclaim("a", "a", (CORE, 1, 2)), vclaim("b", "b", (CORE, 20, 22))]
    budget = 200
    batches = make_batches(VIEW, claims, max_chars=budget)
    assert [[c.key for c in b.claims] for b in batches] == [["a"], ["b"]]


def test_a_claim_brings_its_other_files_into_the_batch() -> None:
    claim = vclaim("d", "d", (PARSE, 5, 6), (CORE, 20, 20))
    (batch,) = make_batches(VIEW, [claim])
    assert set(batch.ranges) == {PARSE, CORE}
    assert batch.ranges == claim_ranges(VIEW, claim)


def test_batch_task_numbers_claims_and_lists_every_citation() -> None:
    batch = Batch(
        (
            vclaim("x", "First\n claim.", (CORE, 17, 17)),
            vclaim("y", "Second.", (CORE, 1, 2), (PARSE, 1, 1)),
        ),
        {},
    )
    task, ids = batch_task(batch)
    assert ids == {"c1": "x", "c2": "y"}
    assert task == (
        "- c1: First claim.\n  cites: src/demo/core.py:17\n"
        "- c2: Second.\n  cites: src/demo/core.py:1-2, src/demo/parse.py:1"
    )


# -- C3: labels ----------------------------------------------------------------------------------


def label(local: str, value: str = "confirmed", reason: str = "Shown.") -> ClaimLabel:
    return ClaimLabel(id=local, label=value, reason=reason)


def test_labels_are_applied_by_local_id_whatever_their_order() -> None:
    output = VerifierOutput(labels=[label("c2", "contradicted"), label(" c1 ")])
    verdicts, missing = apply_labels({"c1": "k1", "c2": "k2"}, output)
    assert verdicts == {
        "k1": Verdict("k1", "confirmed", "Shown."),
        "k2": Verdict("k2", "contradicted", "Shown."),
    }
    assert missing == []


def test_unknown_ids_are_ignored_and_the_first_of_a_repeated_id_counts() -> None:
    output = VerifierOutput(
        labels=[label("c9"), label("c1", "plausible"), label("c1", "confirmed")]
    )
    verdicts, missing = apply_labels({"c1": "k1", "c2": "k2"}, output)
    assert verdicts == {"k1": Verdict("k1", "plausible", "Shown.")}
    assert missing == ["k2"]


def test_long_reasons_are_cut() -> None:
    output = VerifierOutput(labels=[label("c1", reason="word " * 200)])
    verdicts, _ = apply_labels({"c1": "k1"}, output)
    assert len(verdicts["k1"].reason) == MAX_REASON_CHARS
    assert verdicts["k1"].reason.endswith("…")


def test_claims_left_without_a_label_get_one_more_call_of_their_own() -> None:
    model = FakeModel(drop=["Second."])
    v, records = verifier(model)
    result = v.run([vclaim("1", "First.", (CORE, 16, 17)), vclaim("2", "Second.", (CORE, 20, 22))])
    assert set(result.verdicts) == {"1", "2"}
    assert result.missing == []
    assert len(model.calls) == 2
    assert "- c1: Second." in model.text(1)
    assert "First." not in model.text(1)
    assert [r.kind for r in records] == ["verify", "verify"]


def test_claims_still_without_a_label_stay_unverified() -> None:
    model = FakeModel(never=["Second."])
    v, _ = verifier(model)
    result = v.run([vclaim("1", "First.", (CORE, 16, 17)), vclaim("2", "Second.", (CORE, 20, 22))])
    assert set(result.verdicts) == {"1"}
    assert result.missing == ["2"]
    assert len(model.calls) == 2


def test_a_schema_failure_is_retried_once_then_the_batch_stays_unverified() -> None:
    model = FakeModel(script=["not json", '{"labels": "nope"}'])
    v, records = verifier(model)
    result = v.run([vclaim("1", "First.", (CORE, 16, 17))])
    assert result.verdicts == {}
    assert result.missing == ["1"]
    assert result.errors
    assert "StructuredOutputError" in result.errors[0]
    assert [(r.kind, r.ok) for r in records] == [("verify", False), ("verify", False)]


def test_batches_run_in_parallel_and_all_labels_come_back() -> None:
    model = FakeModel()
    v, records = verifier(model, max_claims=2)
    claims = [
        vclaim(str(n), f"claim {n}" + (" wrong" if n == 3 else ""), (CORE, n, n))
        for n in range(1, 8)
    ]
    result = v.run(claims, concurrency=3)
    assert result.batches == 4
    assert {k: v.label for k, v in result.verdicts.items()}["3"] == "contradicted"
    assert len(result.verdicts) == 7
    assert len(records) == 4
    assert result.cost_usd == pytest.approx(0.004)
    assert all(call["reasoning_effort"] == "medium" for call in model.calls)
    assert all("temperature" not in call for call in model.calls)


# -- a repository, with a memory store -----------------------------------------------------------


class MemoryVerifyStore:
    def __init__(self, claims: list[VerifyClaim]) -> None:
        self.claims = claims
        self.runs: list[tuple[str, RunRecord]] = []
        self.saved: list[tuple[str, list[Verdict], list[str], str]] = []

    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None:
        self.runs.append((job_id, record))

    def page_slugs(self, repo_id: int | None) -> list[str]:
        return sorted({c.page for c in self.claims})

    def claims_to_verify(
        self, repo_id: int | None, pages: Sequence[str] | None = None
    ) -> list[VerifyClaim]:
        return [c for c in self.claims if pages is None or c.page in pages]

    def save_verdicts(
        self,
        verify_id: str,
        verdicts: Any,
        unverified: Any,
        choice: ModelChoice,
        prompt_version: str,
    ) -> None:
        self.saved.append((verify_id, list(verdicts), list(unverified), prompt_version))


def test_verify_repository_labels_and_saves_the_selected_pages() -> None:
    store = MemoryVerifyStore(
        [
            vclaim("1", "One.", (CORE, 16, 17), page="core"),
            vclaim("2", "Two wrong.", (CORE, 20, 22), page="core"),
            vclaim("3", "Three.", (PARSE, 1, 2), page="parse"),
        ]
    )
    report = verify_repository(
        VIEW, choice=CHOICE, store=store, pages=["core"], complete=FakeModel(), verify_id="v" * 32
    )
    assert report.pages() == ["core"]
    assert report.counts() == {"confirmed": 1, "contradicted": 1}
    ((verify_id, verdicts, unverified, version),) = store.saved
    assert verify_id == "v" * 32
    assert {v.key for v in verdicts} == {"1", "2"}
    assert unverified == []
    assert len(version) == 12
    assert {job for job, _ in store.runs} == {"v" * 32}


def test_verify_repository_reports_unverified_claims_and_saves_them_as_such() -> None:
    store = MemoryVerifyStore([vclaim("1", "One.", (CORE, 16, 17), page="core")])
    model = FakeModel(edit=lambda labels: [])
    report = verify_repository(VIEW, choice=CHOICE, store=store, complete=model)
    assert report.counts() == {"unverified": 1}
    assert store.saved[0][2] == ["1"]


def test_verify_repository_refuses_unknown_pages_and_empty_repositories() -> None:
    store = MemoryVerifyStore([vclaim("1", "One.", (CORE, 16, 17), page="core")])
    with pytest.raises(VerifyError, match="unknown page slug"):
        verify_repository(VIEW, choice=CHOICE, store=store, pages=["nope"], complete=FakeModel())
    with pytest.raises(VerifyError, match="has no pages"):
        verify_repository(VIEW, choice=CHOICE, store=MemoryVerifyStore([]), complete=FakeModel())


def test_texts_fixture_is_unchanged() -> None:
    assert TEXTS[CORE].count("\n") == 22
