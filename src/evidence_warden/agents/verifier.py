"""Label claims against the code they cite (spec: docs/specs/m3-verify.md, scope 2-5).

The verifier sees only what proves or disproves a claim: the cited lines, `MARGIN` lines around
them, and the headers of the classes and functions they sit in. Claims are batched by the file
of their first citation; batches run in parallel as a LangGraph fan-out.
"""

import operator
import re
import threading
import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from typing import Annotated, Any, Protocol, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from evidence_warden import llm
from evidence_warden.agents.context import (
    LONG_HEADER_LINES,
    Range,
    RepoView,
    clip,
    merge_ranges,
    render_excerpt,
)
from evidence_warden.agents.messages import data_messages
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import Citation, Label, VerifierOutput
from evidence_warden.agents.structured import (
    CompleteFn,
    ModelChoice,
    RunRecord,
    RunSink,
    call_structured,
)

MARGIN = 3
"""Lines shown on each side of a citation."""
BATCH_CLAIMS = 12
BATCH_CHARS = 40_000
VERIFY_MAX_TOKENS = 16_000
MAX_REASON_CHARS = 300
HEADER_KINDS = frozenset({"class", "function", "method"})


@dataclass(frozen=True)
class VerifyClaim:
    key: str
    """Who the label is for: a claim's database id, or a calibration item's id."""
    text: str
    citations: tuple[Citation, ...]
    page: str = ""
    """For reports only; never shown to the verifier."""


@dataclass(frozen=True)
class Verdict:
    key: str
    label: Label
    reason: str


@dataclass(frozen=True)
class Batch:
    claims: tuple[VerifyClaim, ...]
    ranges: dict[str, list[Range]]
    """Lines shown per file: the union of the claims' citation ranges."""


@dataclass(frozen=True)
class BatchResult:
    batch: Batch
    verdicts: tuple[Verdict, ...]
    missing: tuple[str, ...]
    """Keys of claims that got no label."""
    error: str | None = None


@dataclass
class VerifyResult:
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    batches: int = 0
    records: list[RunRecord] = field(default_factory=list)

    @property
    def cost_usd(self) -> float:
        return sum(r.cost_usd for r in self.records)


# -- what the verifier sees ----------------------------------------------------------------------


def citation_ranges(view: RepoView, cite: Citation) -> list[Range]:
    """The cited lines ± `MARGIN`, and the headers of the classes and functions around them."""
    lines = view.files.get(cite.path)
    if not lines:
        return []
    ranges: list[Range] = [(cite.start - MARGIN, cite.end + MARGIN)]
    parsed = view.parsed(cite.path)
    if parsed is not None:
        for symbol in parsed.symbols[1:]:
            if symbol.kind not in HEADER_KINDS:
                continue
            if not (symbol.start_line <= cite.start and cite.end <= symbol.end_line):
                continue
            start, end = symbol.start_line, symbol.header_end_line or symbol.start_line
            if end - start + 1 > LONG_HEADER_LINES:
                ranges += [(start, start + 2), (end, end)]
            else:
                ranges.append((start, end))
    return merge_ranges(clip(ranges, len(lines)))


def claim_ranges(view: RepoView, claim: VerifyClaim) -> dict[str, list[Range]]:
    by_path: dict[str, list[Range]] = {}
    for cite in claim.citations:
        by_path.setdefault(cite.path, []).extend(citation_ranges(view, cite))
    return {path: merge_ranges(ranges) for path, ranges in by_path.items() if ranges}


def _union(a: dict[str, list[Range]], b: dict[str, list[Range]]) -> dict[str, list[Range]]:
    return {path: merge_ranges([*a.get(path, []), *b.get(path, [])]) for path in {*a, *b}}


def batch_excerpt(view: RepoView, ranges: dict[str, list[Range]]) -> str:
    return "\n\n".join(
        render_excerpt(path, view.files[path], ranges[path]) for path in sorted(ranges)
    )


def make_batches(
    view: RepoView,
    claims: Iterable[VerifyClaim],
    *,
    max_claims: int = BATCH_CLAIMS,
    max_chars: int = BATCH_CHARS,
) -> list[Batch]:
    """Claims grouped by the file of their first citation and sorted by line, then cut into
    batches of at most `max_claims` claims and about `max_chars` characters of excerpts."""

    def first(claim: VerifyClaim) -> tuple[str, int, int, str]:
        cite = claim.citations[0]
        return cite.path, cite.start, cite.end, claim.key

    batches: list[Batch] = []
    for _, group in groupby(sorted(claims, key=first), key=lambda c: c.citations[0].path):
        current: list[VerifyClaim] = []
        ranges: dict[str, list[Range]] = {}
        for claim in group:
            joined = _union(ranges, claim_ranges(view, claim))
            too_big = len(current) >= max_claims or len(batch_excerpt(view, joined)) > max_chars
            if current and too_big:
                batches.append(Batch(tuple(current), ranges))
                current, joined = [], claim_ranges(view, claim)
            current.append(claim)
            ranges = joined
        if current:
            batches.append(Batch(tuple(current), ranges))
    return batches


def one_line(text: str) -> str:
    """The text with every run of whitespace as one space."""
    return re.sub(r"\s+", " ", text).strip()


def show_cite(cite: Citation) -> str:
    """`path:start-end`, as the prompts show a citation."""
    return (
        f"{cite.path}:{cite.start}"
        if cite.start == cite.end
        else (f"{cite.path}:{cite.start}-{cite.end}")
    )


def batch_task(batch: Batch) -> tuple[str, dict[str, str]]:
    """The claims as the verifier sees them, and the map from local id (`c1`…) to key."""
    ids: dict[str, str] = {}
    lines: list[str] = []
    for number, claim in enumerate(batch.claims, 1):
        local = f"c{number}"
        ids[local] = claim.key
        cites = ", ".join(show_cite(c) for c in claim.citations)
        lines.append(f"- {local}: {one_line(claim.text)}\n  cites: {cites}")
    return "\n".join(lines), ids


def apply_labels(
    ids: dict[str, str], output: VerifierOutput
) -> tuple[dict[str, Verdict], list[str]]:
    """Verdicts by key, and the keys left without one. Unknown ids are ignored; for a repeated
    id the first label counts."""
    verdicts: dict[str, Verdict] = {}
    for item in output.labels:
        key = ids.get(item.id.strip())
        if key is None or key in verdicts:
            continue
        reason = one_line(item.reason)
        if len(reason) > MAX_REASON_CHARS:
            reason = reason[: MAX_REASON_CHARS - 1].rstrip() + "…"
        verdicts[key] = Verdict(key, item.label, reason)
    return verdicts, [key for key in ids.values() if key not in verdicts]


# -- the model call ------------------------------------------------------------------------------


class _VerifyState(TypedDict, total=False):
    batch: Batch
    """The input of one `label` node, sent by the fan-out."""
    results: Annotated[list[BatchResult], operator.add]


@dataclass
class Verifier:
    view: RepoView
    choice: ModelChoice
    sink: RunSink
    complete: CompleteFn = llm.complete
    max_claims: int = BATCH_CLAIMS
    max_chars: int = BATCH_CHARS
    kind: str = "verify"
    """The `runs.kind` of its calls: `verify`, or `calibrate` for calibration runs."""

    def __post_init__(self) -> None:
        self.prompt = load_prompt("verifier")
        self.prompt_version = self.prompt.version
        self.system = self.prompt.render("system", labels=self.prompt.section("labels").strip())

    def messages(self, batch: Batch) -> tuple[list[dict[str, Any]], dict[str, str]]:
        claims, ids = batch_task(batch)
        task = self.prompt.render("task", count=len(batch.claims), claims=claims)
        messages = data_messages(
            self.system,
            batch_excerpt(self.view, batch.ranges),
            source=f"{self.view.name}@{self.view.commit[:12]}",
            task=task,
            cache=False,
        )
        return messages, ids

    def _call(self, batch: Batch, sink: RunSink) -> tuple[dict[str, Verdict], list[str]]:
        messages, ids = self.messages(batch)
        output = call_structured(
            VerifierOutput,
            messages,
            choice=self.choice,
            kind=self.kind,
            prompt_version=self.prompt_version,
            page_slug=None,
            sink=sink,
            max_tokens=VERIFY_MAX_TOKENS,
            complete=self.complete,
        )
        return apply_labels(ids, output)

    def label_batch(self, batch: Batch, sink: RunSink | None = None) -> BatchResult:
        """One call; claims it leaves without a label get one more call of their own."""
        sink = sink or self.sink
        try:
            verdicts, missing = self._call(batch, sink)
            if missing:
                left = tuple(c for c in batch.claims if c.key in set(missing))
                ranges: dict[str, list[Range]] = {}
                for claim in left:
                    ranges = _union(ranges, claim_ranges(self.view, claim))
                more, missing = self._call(Batch(left, ranges), sink)
                verdicts |= more
        except Exception as exc:  # one batch failing must not stop the others (spec, scope 5)
            keys = tuple(c.key for c in batch.claims)
            return BatchResult(batch, (), keys, f"{type(exc).__name__}: {exc}")
        ordered = tuple(verdicts[c.key] for c in batch.claims if c.key in verdicts)
        return BatchResult(batch, ordered, tuple(missing))

    def run(self, claims: Sequence[VerifyClaim], *, concurrency: int = 4) -> VerifyResult:
        batches = make_batches(
            self.view, claims, max_claims=self.max_claims, max_chars=self.max_chars
        )
        result = VerifyResult(batches=len(batches))
        if not batches:
            return result
        sink = recording_sink(self.sink, result.records)

        def fan_out(state: _VerifyState) -> Any:
            return [Send("label", {"batch": batch}) for batch in batches]

        def label(state: _VerifyState) -> _VerifyState:
            return {"results": [self.label_batch(state["batch"], sink)]}

        graph = StateGraph(_VerifyState)
        graph.add_node("label", label)
        graph.add_conditional_edges(START, fan_out, ["label"])
        graph.add_edge("label", END)
        state = graph.compile().invoke({}, config={"max_concurrency": max(1, concurrency)})
        for batch_result in state.get("results", []):
            result.verdicts.update({v.key: v for v in batch_result.verdicts})
            result.missing.extend(batch_result.missing)
            if batch_result.error:
                result.errors.append(batch_result.error)
        return result


def recording_sink(sink: RunSink, records: list[RunRecord]) -> RunSink:
    """A sink that also keeps every record, safely across the parallel batches."""
    lock = threading.Lock()

    def record(run: RunRecord) -> None:
        with lock:
            records.append(run)
        sink(run)

    return record


# -- a repository ---------------------------------------------------------------------------------


class VerifyError(RuntimeError):
    """The verification cannot start (no pages, unknown page slugs)."""


class VerifyStore(Protocol):
    def record_run(self, job_id: str, repo_id: int | None, record: RunRecord) -> None: ...

    def page_slugs(self, repo_id: int | None) -> list[str]: ...

    def claims_to_verify(
        self, repo_id: int | None, pages: Sequence[str] | None = None
    ) -> list[VerifyClaim]: ...

    def save_verdicts(
        self,
        verify_id: str,
        verdicts: Iterable[Verdict],
        unverified: Iterable[str],
        choice: ModelChoice,
        prompt_version: str,
    ) -> None: ...


@dataclass
class VerifyReport:
    verify_id: str
    repo: str
    commit: str
    claims: list[VerifyClaim]
    result: VerifyResult

    def pages(self) -> list[str]:
        return list(dict.fromkeys(c.page for c in self.claims))

    def counts(self, page: str | None = None) -> Counter[str]:
        """Labels per status, with `unverified` for claims that got none."""
        counts: Counter[str] = Counter()
        for claim in self.claims:
            if page is not None and claim.page != page:
                continue
            verdict = self.result.verdicts.get(claim.key)
            counts[verdict.label if verdict else "unverified"] += 1
        return counts


def verify_repository(
    view: RepoView,
    *,
    choice: ModelChoice,
    store: VerifyStore,
    pages: Sequence[str] | None = None,
    concurrency: int = 4,
    complete: CompleteFn = llm.complete,
    verify_id: str | None = None,
) -> VerifyReport:
    """Verify the published claims of the repository's pages (or of `pages`) and save labels."""
    known = store.page_slugs(view.repo_id)
    if not known:
        raise VerifyError(f"{view.name} has no pages: run `warden write` first")
    if pages is not None:
        unknown = [slug for slug in pages if slug not in known]
        if unknown:
            raise VerifyError(
                f"unknown page slug(s) {', '.join(unknown)}; the pages are {', '.join(known)}"
            )
    claims = store.claims_to_verify(view.repo_id, pages)
    if not claims:
        raise VerifyError(f"{view.name} has no published claims to verify")
    verify_id = verify_id or uuid.uuid4().hex

    def sink(record: RunRecord) -> None:
        store.record_run(verify_id, view.repo_id, record)

    verifier = Verifier(view, choice, sink, complete=complete)
    result = verifier.run(claims, concurrency=concurrency)
    store.save_verdicts(
        verify_id, result.verdicts.values(), result.missing, choice, verifier.prompt_version
    )
    return VerifyReport(verify_id, view.name, view.commit, claims, result)
