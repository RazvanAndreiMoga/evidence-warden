"""Spec m5-evals E1: correcting the sentences the verifier found false."""

import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

import pytest

from evidence_warden.agents.rewriter import (
    Contradicted,
    RewriteError,
    RewriteReport,
    Rewritten,
    read_answers,
    rewrite_repository,
)
from evidence_warden.agents.schemas import Citation, RewriterOutput, RewrittenClaim
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import VerifyClaim
from support.demo_repo import demo_view
from support.fake_llm import FakeStructured, text_of

VIEW = demo_view()
CORE = "src/demo/core.py"
PARSE = "src/demo/parse.py"
WRITER = ModelChoice("writer", "test/writer-model", "high")
VERIFIER = ModelChoice("verifier", "test/verifier-model", "medium")
LOAD = (Citation(path=CORE, start=20, end=22),)
SPLIT = (Citation(path=PARSE, start=5, end=6),)


def bad(key: str, text: str, cites: tuple[Citation, ...] = LOAD) -> Contradicted:
    return Contradicted(VerifyClaim(key, text, cites, "core"), f"Line 22 shows otherwise ({key}).")


class Store:
    """Claims in memory; `saved` keeps every save, as the database's history would."""

    def __init__(self, *claims: Contradicted, others: int = 10, unverified: int = 0) -> None:
        self.claims = {c.claim.key: c for c in claims}
        self.labels = dict.fromkeys(self.claims, "contradicted")
        self.others = others
        self.unverified = unverified
        self.saved: list[list[Rewritten]] = []
        self.runs: list[tuple[str, RunRecord]] = []
        self.first = Counter({"contradicted": len(claims), "confirmed": others})

    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None:
        self.runs.append((job_id, record))

    def page_slugs(self, repo_id: int | None) -> list[str]:
        return ["core"]

    def current_labels(self, repo_id: int | None) -> Counter[str]:
        counts = Counter(self.labels.values())
        counts["confirmed"] += self.others
        counts["unverified"] += self.unverified
        return counts

    def first_labels(self, repo_id: int | None) -> Counter[str]:
        return self.first

    def contradicted_claims(self, repo_id: int | None) -> list[Contradicted]:
        return [c for key, c in self.claims.items() if self.labels[key] == "contradicted"]

    def save_rewrites(
        self,
        rewrite_id: str,
        rewritten: Sequence[Rewritten],
        verifier: ModelChoice,
        prompt_version: str,
    ) -> None:
        self.saved.append(list(rewritten))
        for entry in rewritten:
            key = entry.old.claim.key
            self.labels[key] = entry.verdict.label if entry.verdict else "unverified"
            self.claims[key] = Contradicted(
                replace(entry.old.claim, text=entry.text),
                entry.verdict.reason if entry.verdict else "",
                (*entry.old.earlier, entry.old.claim.text),
            )


class Models:
    """Both models. The writer answers from `script`: one dict per writer call, from words in
    the claim's text to the new sentence, or None to drop it. The verifier contradicts every
    sentence with the word "wrong"."""

    def __init__(self, *script: dict[str, str | None]) -> None:
        self.script = list(script)
        self.writer_texts: list[str] = []
        self.verifier_texts: list[str] = []
        self.fake = FakeStructured(self.reply)

    def reply(self, _: int, messages: list[dict[str, Any]]) -> str | Exception:
        text = text_of(messages)
        task = str(messages[1]["content"][1]["text"])
        claims = re.findall(r"^- (c\d+): (.*)$", task, re.MULTILINE)
        if "You check claims" in text:
            self.verifier_texts.append(text)
            labels = [
                {
                    "id": i,
                    "label": "contradicted" if "wrong" in t else "confirmed",
                    "reason": f"Checked: {t}",
                }
                for i, t in claims
                if "unlabelled" not in t
            ]
            return json.dumps({"labels": labels})
        self.writer_texts.append(text)
        answers = self.script[len(self.writer_texts) - 1]
        rewritten, dropped = [], []
        for local, claim in claims:
            for words, new in answers.items():
                if words in claim:
                    if new is None:
                        dropped.append(local)
                    else:
                        rewritten.append({"id": local, "text": new})
        return json.dumps({"rewritten": rewritten, "dropped": dropped})


def run(store: Store, models: Models, **kwargs: Any) -> RewriteReport:
    return rewrite_repository(
        VIEW,
        writer=WRITER,
        verifier=VERIFIER,
        store=store,
        complete=models.fake,
        concurrency=1,
        rewrite_id="r" * 32,
        **kwargs,
    )


GOOD = "`load` returns the result of `run`."


def test_the_writer_sees_the_reason_and_the_code_the_verifier_saw() -> None:
    models = Models({"discards": GOOD})
    run(Store(bad("7", "`load` discards the result.")), models)
    sent = models.writer_texts[0]
    assert "- c1: `load` discards the result.\n  cites: src/demo/core.py:20-22" in sent
    assert "found false because: Line 22 shows otherwise (7)." in sent
    excerpts = [call["messages"][1]["content"][0]["text"] for call in models.fake.calls]
    excerpt = str(excerpts[0])
    # The verifier checks the new sentence against the very same excerpt.
    assert excerpts == [excerpt, excerpt]
    assert "return Loader(path).run()" in excerpt


def test_a_corrected_claim_is_saved_with_the_version_it_replaces() -> None:
    store = Store(bad("7", "`load` discards the result."))
    report = run(store, Models({"discards": f"  {GOOD}\n"}))
    (entry,) = store.saved[0]
    assert entry.text == GOOD
    assert entry.old.claim.text == "`load` discards the result."
    assert entry.verdict is not None
    assert entry.verdict.label == "confirmed"
    (only,) = report.rounds
    assert (only.sent, only.fixed, only.labels) == (1, 1, Counter(confirmed=1))
    assert report.first["contradicted"] == report.before["contradicted"] == 1
    assert report.after["contradicted"] == 0
    assert [(job, r.kind, r.alias) for job, r in store.runs] == [
        ("r" * 32, "rewrite", "writer"),
        ("r" * 32, "verify", "verifier"),
    ]
    assert report.cost_usd == pytest.approx(0.02)


def test_the_verifier_is_not_told_that_a_claim_was_rewritten() -> None:
    models = Models({"discards": GOOD})
    run(Store(bad("7", "`load` discards the result.")), models)
    for word in ("discards", "rewrit", "correct", "Line 22 shows otherwise"):
        assert word not in models.verifier_texts[0].split("</repository_data>")[1]


def test_a_sentence_contradicted_again_goes_back_once_with_the_new_reason() -> None:
    store = Store(bad("7", "`load` discards the result."))
    models = Models({"discards": "`load` is wrong once."}, {"wrong once": "`load` is wrong twice."})
    report = run(store, models)
    assert "found false because: Checked: `load` is wrong once." in models.writer_texts[1]
    assert [r.contradicted for r in report.rounds] == [1, 1]
    assert store.claims["7"].earlier == ("`load` discards the result.", "`load` is wrong once.")
    assert report.after["contradicted"] == 1
    # Two versions replaced: another run of the command doesn't try again.
    models = Models()
    assert run(store, models).rounds == []
    assert models.writer_texts == []


def test_a_second_round_can_fix_what_the_first_did_not() -> None:
    store = Store(bad("7", "`load` discards the result."))
    report = run(store, Models({"discards": "`load` is wrong."}, {"wrong": GOOD}))
    assert [r.fixed for r in report.rounds] == [0, 1]
    assert report.after["contradicted"] == 0


def test_one_round_only() -> None:
    store = Store(bad("7", "`load` discards the result."))
    report = run(store, Models({"discards": "`load` is wrong."}), rounds=1)
    assert len(report.rounds) == 1


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        ("`load` discards the result.", "it repeats a sentence that was already found false"),
        ("`split` returns a list.", "grounding"),
        ("`load` returns it. " + "x" * 300, "length"),
    ],
    ids=["unchanged", "name not in the cited lines", "too long"],
)
def test_a_correction_that_fails_the_checks_is_sent_back_and_not_saved(
    answer: str, why: str
) -> None:
    store = Store(bad("7", "`load` discards the result."))
    models = Models({"discards": answer}, {"discards": GOOD})
    report = run(store, models)
    assert store.saved[0] == []
    assert report.rounds[0].rejected == 1
    assert f"rejected correction: {answer} (" in models.writer_texts[1]
    assert why in models.writer_texts[1]
    assert report.rounds[1].fixed == 1
    assert store.claims["7"].earlier == ("`load` discards the result.",)


def test_dropped_claims_stay_contradicted_and_are_not_sent_again() -> None:
    store = Store(bad("7", "`load` discards the result."), bad("8", "`load` is odd."))
    models = Models({"discards": None, "odd": GOOD})
    report = run(store, models)
    assert len(report.rounds) == 1
    assert (report.rounds[0].dropped, report.rounds[0].fixed) == (1, 1)
    assert store.labels == {"7": "contradicted", "8": "confirmed"}


def test_a_claim_without_an_answer_is_asked_for_again() -> None:
    store = Store(bad("7", "`load` discards the result."), bad("8", "`load` is odd."))
    report = run(store, Models({"odd": GOOD}, {"discards": "`load` returns a result."}))
    assert (report.rounds[0].missing, report.rounds[1].sent) == (1, 1)
    assert report.after["contradicted"] == 0


def test_a_failed_batch_does_not_stop_the_others() -> None:
    store = Store(
        bad("7", "`load` discards the result."), bad("8", "`split` joins the line.", SPLIT)
    )
    models = Models({"discards": GOOD}, {"joins": "`split` splits the line."})
    original = models.fake.reply

    def flaky(number: int, messages: list[dict[str, Any]]) -> str | Exception:
        return RuntimeError("provider down") if number == 1 else original(number, messages)

    models.fake.reply = flaky
    models.script = [{"joins": "`split` splits the line."}, {"discards": GOOD}]
    report = run(store, models)
    assert report.errors == ["RuntimeError: provider down"]
    assert report.rounds[0].missing == 1
    assert report.after["contradicted"] == 0


def test_a_new_sentence_without_a_label_is_reported_as_unverified() -> None:
    store = Store(bad("7", "`load` discards the result."))
    report = run(store, Models({"discards": "`load` stays unlabelled."}))
    assert report.rounds[0].unverified == 1
    assert store.saved[0][0].verdict is None
    assert report.after["unverified"] == 1


def test_unknown_and_repeated_ids_are_ignored() -> None:
    output = RewriterOutput(
        rewritten=[
            RewrittenClaim(id="c9", text="x"),
            RewrittenClaim(id=" c1 ", text="first"),
            RewrittenClaim(id="c1", text="second"),
            RewrittenClaim(id="c2", text="  "),
        ],
        dropped=["c1", "c3", "c8"],
    )
    answers = read_answers({"c1": "7", "c2": "8", "c3": "9"}, output)
    assert answers.texts == {"7": "first"}
    assert answers.dropped == {"9"}


def test_nothing_starts_without_pages_or_with_unverified_claims() -> None:
    models = Models()
    with pytest.raises(RewriteError, match="3 claims without a label: run `warden verify` first"):
        run(Store(bad("7", "`load` discards the result."), unverified=3), models)

    class Empty(Store):
        def page_slugs(self, repo_id: int | None) -> list[str]:
            return []

    with pytest.raises(RewriteError, match="has no pages"):
        run(Empty(), models)
    assert models.fake.calls == []
