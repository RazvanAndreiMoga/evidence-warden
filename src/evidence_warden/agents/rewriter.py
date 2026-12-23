"""Rewrite the sentences the verifier found false (spec: docs/specs/m5-evals.md, scope 1).

The writer gets each contradicted claim with the verifier's reason and the code the verifier
saw, and returns a corrected sentence for the same citations. The new sentence must pass the
citation checks and is then verified like any other claim. Every replaced version is kept.
"""

import threading
import uuid
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from evidence_warden import llm
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import RewriterOutput
from evidence_warden.agents.structured import (
    CompleteFn,
    ModelChoice,
    RunRecord,
    RunSink,
    call_structured,
)
from evidence_warden.agents.verifier import (
    Batch,
    Verdict,
    Verifier,
    VerifyClaim,
    batch_excerpt,
    make_batches,
    one_line,
    show_cite,
)
from evidence_warden.guard.citations import check_claim

REWRITE_MAX_TOKENS = 16_000
MAX_ROUNDS = 2
"""How often one claim may be rewritten, over all runs of the command."""


class RewriteError(RuntimeError):
    """The rewrite cannot start (no pages, or claims that were never verified)."""


@dataclass(frozen=True)
class Contradicted:
    """A claim to correct."""

    claim: VerifyClaim
    reason: str
    earlier: tuple[str, ...] = ()
    """The versions already replaced, oldest first."""
    rejected: str = ""
    """What was wrong with the last correction, when it failed the checks."""


@dataclass(frozen=True)
class Rewritten:
    """A new version of a claim, to be saved with the one it replaces."""

    old: Contradicted
    text: str
    verdict: Verdict | None
    """None when the verifier left it without a label."""


@dataclass
class Round:
    sent: int = 0
    fixed: int = 0
    """New sentences the verifier no longer contradicts."""
    contradicted: int = 0
    dropped: int = 0
    rejected: int = 0
    """Corrections that failed the citation checks or repeated an earlier version."""
    missing: int = 0
    """Claims the writer returned nothing for, or whose call failed."""
    unverified: int = 0
    labels: Counter[str] = field(default_factory=Counter)
    """The labels of the new sentences."""


@dataclass
class RewriteReport:
    rewrite_id: str
    repo: str
    commit: str
    first: Counter[str]
    """Labels at the first check, before any rewrite."""
    before: Counter[str]
    """Labels when this run started."""
    after: Counter[str] = field(default_factory=Counter)
    rounds: list[Round] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    records: list[RunRecord] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.records)


class RewriteStore(Protocol):
    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None: ...

    def page_slugs(self, repo_id: int | None) -> list[str]: ...

    def current_labels(self, repo_id: int | None) -> Counter[str]:
        """Published claims by label; those without one count as `unverified`."""
        ...

    def first_labels(self, repo_id: int | None) -> Counter[str]: ...

    def contradicted_claims(self, repo_id: int | None) -> list[Contradicted]: ...

    def save_rewrites(
        self,
        rewrite_id: str,
        rewritten: Sequence[Rewritten],
        verifier: ModelChoice,
        prompt_version: str,
    ) -> None: ...


def rewrite_task(batch: Batch, items: dict[str, Contradicted]) -> tuple[str, dict[str, str]]:
    """The claims as the writer sees them, and the map from local id (`c1`…) to key."""
    ids: dict[str, str] = {}
    lines: list[str] = []
    for number, claim in enumerate(batch.claims, 1):
        local = f"c{number}"
        ids[local] = claim.key
        item = items[claim.key]
        cites = ", ".join(show_cite(c) for c in claim.citations)
        lines.append(f"- {local}: {one_line(claim.text)}\n  cites: {cites}")
        lines.append(f"  found false because: {one_line(item.reason)}")
        if item.rejected:
            lines.append(f"  rejected correction: {one_line(item.rejected)}")
    return "\n".join(lines), ids


@dataclass(frozen=True)
class Answers:
    texts: dict[str, str]
    dropped: set[str]


def read_answers(ids: dict[str, str], output: RewriterOutput) -> Answers:
    """New sentences and dropped claims by key. Unknown ids are ignored; the first sentence for
    an id counts, and a claim that is both rewritten and dropped counts as rewritten."""
    texts: dict[str, str] = {}
    for item in output.rewritten:
        key = ids.get(item.id.strip())
        text = one_line(item.text)
        if key is not None and key not in texts and text:
            texts[key] = text
    dropped = {ids[i.strip()] for i in output.dropped if i.strip() in ids}
    return Answers(texts, dropped - texts.keys())


@dataclass
class Rewriter:
    view: RepoView
    choice: ModelChoice
    sink: RunSink
    complete: CompleteFn = llm.complete

    def __post_init__(self) -> None:
        self.prompt = load_prompt("rewriter")
        self.prompt_version = self.prompt.version

    def messages(
        self, batch: Batch, items: dict[str, Contradicted]
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        claims, ids = rewrite_task(batch, items)
        messages = data_messages(
            self.prompt.section("system"),
            batch_excerpt(self.view, batch.ranges),
            source=f"{self.view.name}@{self.view.commit[:12]}",
            task=self.prompt.render("task", count=len(batch.claims), claims=claims),
            cache=False,
        )
        return messages, ids

    def rewrite(self, batch: Batch, items: dict[str, Contradicted]) -> Answers:
        messages, ids = self.messages(batch, items)
        output = call_structured(
            RewriterOutput,
            messages,
            choice=self.choice,
            kind="rewrite",
            prompt_version=self.prompt_version,
            page_slug=None,
            sink=self.sink,
            max_tokens=REWRITE_MAX_TOKENS,
            complete=self.complete,
        )
        return read_answers(ids, output)

    def run(
        self, items: Sequence[Contradicted], *, concurrency: int = 4
    ) -> tuple[Answers, list[str]]:
        """One call per batch; a failed batch leaves its claims without an answer."""
        by_key = {item.claim.key: item for item in items}
        batches = make_batches(self.view, [item.claim for item in items])
        found = Answers({}, set())
        errors: list[str] = []

        def one(batch: Batch) -> Answers | str:
            try:
                return self.rewrite(batch, by_key)
            except Exception as exc:  # one batch failing must not stop the others
                return f"{type(exc).__name__}: {exc}"

        with ThreadPoolExecutor(max(1, concurrency)) as pool:
            for answer in pool.map(one, batches):
                if isinstance(answer, str):
                    errors.append(answer)
                else:
                    found.texts.update(answer.texts)
                    found.dropped.update(answer.dropped)
        return found, errors


def problem(view: RepoView, item: Contradicted, text: str) -> str:
    """Why `text` can't replace the claim's sentence; empty when it can."""
    if text in {one_line(t) for t in (item.claim.text, *item.earlier)}:
        return "it repeats a sentence that was already found false"
    checked = check_claim(
        text, item.claim.citations, view.files, view.enclosing_names, view.flagged
    )
    return "; ".join(checked.reasons())


def rewrite_repository(
    view: RepoView,
    *,
    writer: ModelChoice,
    verifier: ModelChoice,
    store: RewriteStore,
    rounds: int = MAX_ROUNDS,
    concurrency: int = 4,
    complete: CompleteFn = llm.complete,
    rewrite_id: str | None = None,
) -> RewriteReport:
    """Correct the contradicted claims of the repository's pages, and verify them again."""
    if not store.page_slugs(view.repo_id):
        raise RewriteError(f"{view.name} has no pages: run `warden write` first")
    before = store.current_labels(view.repo_id)
    if before["unverified"]:
        raise RewriteError(
            f"{view.name} has {before['unverified']} claims without a label: run `warden verify` "
            "first"
        )
    rewrite_id = rewrite_id or uuid.uuid4().hex
    report = RewriteReport(
        rewrite_id, view.name, view.commit, store.first_labels(view.repo_id), before
    )
    lock = threading.Lock()

    def sink(record: RunRecord) -> None:
        with lock:
            report.records.append(record)
        store.record_run(rewrite_id, view.repo_id, record)

    author = Rewriter(view, writer, sink, complete)
    checker = Verifier(view, verifier, sink, complete)
    todo = [i for i in store.contradicted_claims(view.repo_id) if len(i.earlier) < rounds]
    for _ in range(rounds):
        if not todo:
            break
        result = Round(sent=len(todo))
        report.rounds.append(result)
        answers, errors = author.run(todo, concurrency=concurrency)
        report.errors += errors
        again: list[Contradicted] = []
        new: list[tuple[Contradicted, str]] = []
        for item in todo:
            text = answers.texts.get(item.claim.key)
            if item.claim.key in answers.dropped:
                result.dropped += 1
            elif text is None:
                result.missing += 1
                again.append(item)
            elif why := problem(view, item, text):
                result.rejected += 1
                again.append(replace(item, rejected=f"{text} ({why})"))
            else:
                new.append((item, text))
        checked = checker.run(
            [replace(item.claim, text=text) for item, text in new], concurrency=concurrency
        )
        report.errors += checked.errors
        saved = [Rewritten(item, text, checked.verdicts.get(item.claim.key)) for item, text in new]
        store.save_rewrites(rewrite_id, saved, verifier, checker.prompt_version)
        for entry in saved:
            if entry.verdict is None:
                result.unverified += 1
                continue
            result.labels[entry.verdict.label] += 1
            if entry.verdict.label != "contradicted":
                result.fixed += 1
                continue
            result.contradicted += 1
            old = entry.old
            again.append(
                Contradicted(
                    replace(old.claim, text=entry.text),
                    entry.verdict.reason,
                    (*old.earlier, old.claim.text),
                )
            )
        todo = [item for item in again if len(item.earlier) < rounds]
    report.after = store.current_labels(view.repo_id)
    return report
