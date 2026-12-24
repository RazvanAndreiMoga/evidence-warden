"""The same pages by different writers, checked by one verifier (spec: m6-comparison-security).

Only the writer changes: the page plan, context pack, prompt, effort, citation checks and repair
rounds are those of `warden write`. Results are files, one line per page and one per label, so an
interrupted run continues where it stopped and the published pages are never touched.
"""

import threading
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from evidence_warden import llm
from evidence_warden.agents.context import RepoView, SearchFn
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.schemas import LABELS, Citation
from evidence_warden.agents.structured import (
    CompleteFn,
    ModelChoice,
    RunRecord,
    RunSink,
    StructuredOutputError,
)
from evidence_warden.agents.verifier import Verifier, VerifyClaim, VerifyResult
from evidence_warden.agents.writer import PageWriter
from evidence_warden.evals.asks import EvalError, append_jsonl, read_jsonl
from evidence_warden.evals.results import Metric, SuiteResult
from evidence_warden.evals.stats import bootstrap, percentile, sign_test
from evidence_warden.llm import Alias
from evidence_warden.obs.costs import to_eur

COMPARISON_DIR = Path("evals/reports/comparison")
REPORT_PATH = Path("evals/reports/model_comparison.md")
BASELINE = Alias.WRITER
WRITERS = {
    Alias.WRITER: "frontier",
    Alias.OPEN: "large open-weight",
    Alias.OPEN_SMALL: "small open-weight",
}
EFFORT = "high"
"""The effort of `warden write`, for every writer."""
VERIFIER_EFFORT = "medium"
"""As calibrated in M3."""
EXAMPLES = 3


@dataclass(frozen=True)
class PageRow:
    """One page by one writer. A page whose output never fitted the schema has an `error`."""

    repo: str
    commit: str
    slug: str
    title: str
    claims: list[dict[str, Any]]
    """The claims that would be published: {key, section, text, kind, citations}."""
    stats: dict[str, Any]
    alias: str
    model: str
    hosts: list[str]
    """Who served the calls, when the provider says so (OpenRouter does)."""
    effort: str | None
    prompt_version: str
    calls: int
    failed_calls: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    seconds: float
    error: str | None = None

    @property
    def page(self) -> tuple[str, str]:
        return self.repo, self.slug


@dataclass(frozen=True)
class LabelRow:
    key: str
    """`<slug>/<claim id>`, unique within a repository."""
    label: str
    reason: str
    model: str
    effort: str | None
    prompt_version: str


def pages_path(alias: str, repo: str, directory: Path = COMPARISON_DIR) -> Path:
    return directory / alias / f"{repo.rsplit('/', 1)[-1]}.jsonl"


def labels_path(alias: str, repo: str, directory: Path = COMPARISON_DIR) -> Path:
    pages = pages_path(alias, repo, directory)
    return pages.with_name(f"{pages.stem}-labels.jsonl")


def _rows[T](path: Path, kind: type[T]) -> list[T]:
    try:
        return [kind(**data) for data in read_jsonl(path)]
    except TypeError as exc:
        raise EvalError(f"{path}: {exc}") from None


def read_pages(path: Path) -> list[PageRow]:
    return _rows(path, PageRow)


def read_page_labels(path: Path) -> dict[str, LabelRow]:
    return {row.key: row for row in _rows(path, LabelRow)}


# -- writing --------------------------------------------------------------------------------------


@dataclass
class WriteRun:
    rows: list[PageRow] = field(default_factory=list)
    """Every page of the file, earlier runs included."""
    failed: dict[str, str] = field(default_factory=dict)
    """Pages that have no row yet, and why. A second run tries them again."""
    new_cost_usd: float = 0.0


def write_pages(
    view: RepoView,
    specs: Sequence[PageSpec],
    choice: ModelChoice,
    path: Path,
    *,
    sink: RunSink,
    search: SearchFn | None = None,
    complete: CompleteFn = llm.complete,
    concurrency: int = 4,
    budget_usd: float | None = None,
    done: Callable[[PageRow], None] = lambda _: None,
) -> WriteRun:
    """Write each page of `specs` that `path` doesn't have.

    A model that can't produce the output format has failed the page, which counts against it. Any
    other error (the network, a provider that is down) says nothing about the writer, so the page
    stays open for the next run.
    """
    run = WriteRun(rows=read_pages(path))
    version = PageWriter(view, choice, sink).prompt_version
    for row in run.rows:
        if (row.commit, row.prompt_version, row.model) != (view.commit, version, choice.model):
            raise EvalError(
                f"{path} has pages of another commit, prompt or model: move it away to start again"
            )
    lock = threading.Lock()

    def one(spec: PageSpec) -> None:
        with lock:
            if budget_usd is not None and run.new_cost_usd >= budget_usd:
                run.failed[spec.slug] = f"not written: the budget of ${budget_usd:.2f} is spent"
                return
        records: list[RunRecord] = []
        hosts: set[str] = set()

        def record(entry: RunRecord) -> None:
            records.append(entry)
            with lock:
                run.new_cost_usd += entry.cost_usd
            sink(entry)

        def call(*args: Any, **kwargs: Any) -> Any:
            response = complete(*args, **kwargs)
            host = getattr(response, "provider", None)
            if host:
                hosts.add(str(host))
            return response

        title, claims, stats, error = spec.title, [], {}, None
        try:
            result = PageWriter(view, choice, record, search=search, complete=call).write(spec)
        except StructuredOutputError as exc:
            error = str(exc)
        except Exception as exc:  # not the writer's fault: report it and leave the page open
            with lock:
                run.failed[spec.slug] = f"{type(exc).__name__}: {exc}"
            return
        else:
            title, stats = result.title, result.stats
            claims = [
                {
                    "key": f"{spec.slug}/{claim.id}",
                    "section": claim.section,
                    "text": claim.text,
                    "kind": claim.kind,
                    "citations": [c.model_dump() for c in claim.citations],
                }
                for claim in result.published()
            ]
        row = PageRow(
            repo=view.name,
            commit=view.commit,
            slug=spec.slug,
            title=title,
            claims=claims,
            stats=stats,
            alias=choice.alias,
            model=choice.model,
            hosts=sorted(hosts),
            effort=choice.effort,
            prompt_version=version,
            calls=len(records),
            failed_calls=sum(not r.ok for r in records),
            tokens_in=sum(r.tokens_in for r in records),
            tokens_out=sum(r.tokens_out for r in records),
            cost_usd=round(sum(r.cost_usd for r in records), 6),
            seconds=round(sum(r.seconds for r in records), 3),
            error=error,
        )
        with lock:
            append_jsonl(path, asdict(row))
            run.rows.append(row)
            done(row)

    written = {row.slug for row in run.rows}
    with ThreadPoolExecutor(max(1, concurrency)) as pool:
        for future in [pool.submit(one, spec) for spec in specs if spec.slug not in written]:
            future.result()
    return run


# -- verifying ------------------------------------------------------------------------------------


def verify_pages(
    view: RepoView,
    rows: Sequence[PageRow],
    choice: ModelChoice,
    path: Path,
    *,
    sink: RunSink,
    complete: CompleteFn = llm.complete,
    concurrency: int = 4,
) -> VerifyResult:
    """Label every claim that has no label yet. The verifier is not told who wrote it."""
    labelled = read_page_labels(path)
    claims = [
        VerifyClaim(
            key=claim["key"],
            text=claim["text"],
            citations=tuple(Citation.model_validate(c) for c in claim["citations"]),
            page=row.slug,
        )
        for row in rows
        for claim in row.claims
        if claim["key"] not in labelled
    ]
    verifier = Verifier(view, choice, sink, complete=complete)
    result = verifier.run(claims, concurrency=concurrency)
    for claim in claims:
        verdict = result.verdicts.get(claim.key)
        if verdict:
            row = LabelRow(
                claim.key,
                verdict.label,
                verdict.reason,
                choice.model,
                choice.effort,
                verifier.prompt_version,
            )
            append_jsonl(path, asdict(row))
    return result


# -- numbers --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PageScore:
    """One page with its labels counted."""

    row: PageRow
    labels: Counter[str]

    @property
    def labelled(self) -> int:
        return sum(self.labels[label] for label in LABELS)

    def rate(self, label: str) -> float:
        return self.labels[label] / self.labelled


@dataclass(frozen=True)
class WriterScore:
    alias: str
    pages: list[PageScore]
    labels: dict[tuple[str, str], LabelRow]
    """(repository, claim key) → label."""

    def of(self, repo: str | None) -> list[PageScore]:
        return [p for p in self.pages if repo is None or p.row.repo == repo]

    @property
    def model(self) -> str:
        return ", ".join(sorted({p.row.model for p in self.pages}))

    @property
    def hosts(self) -> str:
        return ", ".join(sorted({h for p in self.pages for h in p.row.hosts}))


def read_writer(alias: str, repos: Sequence[str], directory: Path = COMPARISON_DIR) -> WriterScore:
    pages: list[PageScore] = []
    labels: dict[tuple[str, str], LabelRow] = {}
    for repo in repos:
        found = read_page_labels(labels_path(alias, repo, directory))
        labels |= {(repo, key): row for key, row in found.items()}
        for row in read_pages(pages_path(alias, repo, directory)):
            counts = Counter(
                found[c["key"]].label if c["key"] in found else "unverified" for c in row.claims
            )
            pages.append(PageScore(row, counts))
    return WriterScore(alias, pages, labels)


def read_comparison(repos: Sequence[str], directory: Path = COMPARISON_DIR) -> list[WriterScore]:
    """The writers that have pages. They must have been given the same task."""
    writers = [w for a in WRITERS if (w := read_writer(a, repos, directory)).pages]
    if BASELINE not in [w.alias for w in writers] or len(writers) < 2:
        raise EvalError(f"{directory} has fewer than two writers: run `warden compare write` first")
    tasks = {
        w.alias: {(p.row.page, p.row.commit, p.row.prompt_version, p.row.effort) for p in w.pages}
        for w in writers
    }
    judges = {(x.model, x.effort, x.prompt_version) for w in writers for x in w.labels.values()}
    for alias, task in tasks.items():
        if task != tasks[BASELINE]:
            raise EvalError(f"`{alias}` and `{BASELINE}` have different pages, commits or prompts")
    if len(judges) > 1:
        raise EvalError("the labels come from more than one verifier setting")
    return writers


def pooled_rate(pages: Sequence[PageScore], label: str) -> float:
    """The share of all labelled claims, so a long page counts more than a short one."""
    return sum(p.labels[label] for p in pages) / sum(p.labelled for p in pages)


@dataclass(frozen=True)
class Difference:
    """`other` minus the baseline on the pages both have, for one label."""

    value: float
    low: float
    high: float
    higher: int
    """Pages on which `other` has the higher rate."""
    lower: int
    pages: int
    p_value: float

    @property
    def differs(self) -> bool:
        """The rule fixed before the run: the interval excludes 0."""
        return self.low > 0 or self.high < 0


def compare_writers(base: WriterScore, other: WriterScore, label: str) -> Difference:
    """Pages are the unit: the claims of one page share a context, so they are not independent."""
    mine = {p.row.page: p for p in base.pages if p.labelled}
    pairs = [(mine[p.row.page], p) for p in other.pages if p.labelled and p.row.page in mine]
    if len(pairs) < 2:
        raise EvalError(f"`{other.alias}` shares fewer than two checked pages with `{base.alias}`")

    def difference(some: Sequence[tuple[PageScore, PageScore]]) -> float:
        return pooled_rate([b for _, b in some], label) - pooled_rate([a for a, _ in some], label)

    low, high = bootstrap(pairs, difference) or (0.0, 0.0)
    higher = sum(b.rate(label) > a.rate(label) for a, b in pairs)
    lower = sum(b.rate(label) < a.rate(label) for a, b in pairs)
    return Difference(
        difference(pairs), low, high, higher, lower, len(pairs), sign_test(higher, lower)
    )


def writer_metrics(writer: WriterScore, repo: str | None, usd_per_eur: float) -> dict[str, Metric]:
    """Everything the report shows about one writer, for one repository or all of them."""
    pages = writer.of(repo)
    checked = [p for p in pages if p.labelled]
    ok = [p for p in pages if p.row.error is None]
    out: dict[str, Metric] = {}

    def add(name: str, value: float, n: int, interval: tuple[float, float] | None = None) -> None:
        low, high = interval or (None, None)
        out[name] = Metric("comparison", f"{name}_{writer.alias}", repo, value, n, low, high)

    for label in ("confirmed", "contradicted"):
        if checked:
            claims = sum(p.labelled for p in checked)

            def rate(some: Sequence[PageScore], label: str = label) -> float:
                return pooled_rate(some, label)

            add(label, rate(checked), claims, bootstrap(checked, rate))
    drafted = sum(int(p.row.stats["claims_drafted"]) for p in ok)
    if drafted:
        for name, key in (
            ("location_at_draft", "valid_location_at_draft"),
            ("valid_at_draft", "valid_at_draft"),
        ):
            add(name, sum(int(p.row.stats[key]) for p in ok) / drafted, drafted)
    published = sum(len(p.row.claims) for p in pages)
    confirmed = sum(p.labels["confirmed"] for p in pages)
    calls = sum(p.row.calls for p in pages)
    eur = to_eur(sum(p.row.cost_usd for p in pages), usd_per_eur)
    add("published", published, len(pages))
    add("per_page", published / len(pages), len(pages))
    add("failed_pages", len(pages) - len(ok), len(pages))
    add("failed_calls", sum(p.row.failed_calls for p in pages), calls)
    add("eur", eur, len(pages))
    if confirmed:
        add("eur_per_1000", 1000 * eur / confirmed, confirmed)
    seconds = [p.row.seconds for p in pages]
    add("seconds", percentile(seconds, 0.5), len(pages))
    return out


def suite(writers: Sequence[WriterScore], usd_per_eur: float) -> SuiteResult:
    """The rows for `results.json`."""
    metrics = []
    for name in ("confirmed", "contradicted", "eur_per_1000"):
        for writer in writers:
            for repo in [None, *_repos(writers)]:
                found = writer_metrics(writer, repo, usd_per_eur).get(name)
                if found:
                    metrics.append(found)
    notes = {f"{WRITERS[Alias(w.alias)]} writer": _described(w) for w in writers}
    notes["checked by"] = _verifier(writers)
    notes["details"] = f"[{REPORT_PATH.name}]({REPORT_PATH.name})"
    return SuiteResult(metrics, notes)


def _repos(writers: Sequence[WriterScore]) -> list[str]:
    return sorted({p.row.repo for w in writers for p in w.pages})


def _described(writer: WriterScore) -> str:
    row = writer.pages[0].row
    served = f", served by {writer.hosts}" if writer.hosts else ""
    return f"`{writer.model}`, effort `{row.effort}`{served}"


def _verifier(writers: Sequence[WriterScore]) -> str:
    rows = [r for w in writers for r in w.labels.values()]
    if not rows:
        raise EvalError("no page is checked yet: run `warden compare verify` first")
    row = rows[0]
    return f"`{row.model}`, effort `{row.effort}`, prompt version `{row.prompt_version}`"


# -- the report -----------------------------------------------------------------------------------

_LINES: tuple[tuple[str, str], ...] = (
    ("confirmed", "Sentences the verifier confirms"),
    ("contradicted", "Sentences the verifier contradicts"),
    ("location_at_draft", "First-draft sentences whose cited lines exist"),
    ("valid_at_draft", "First-draft sentences that pass every citation check"),
    ("published", "Sentences left after the repair rounds"),
    ("per_page", "Sentences per page"),
    ("failed_pages", "Pages without a result"),
    ("failed_calls", "Calls whose output didn't fit the format"),
    ("eur", "Cost of writing all pages"),
    ("eur_per_1000", "Cost per 1,000 confirmed sentences"),
    ("seconds", "Model time per page, median"),
)


def _percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _points(value: float) -> str:
    return f"{value * 100:+.1f}"


def _show(name: str, metric: Metric | None) -> str:
    if metric is None:
        return "-"
    if name in ("confirmed", "contradicted", "location_at_draft", "valid_at_draft"):
        text = _percent(metric.value)
        if metric.low is not None and metric.high is not None:
            text += f" ({_percent(metric.low)} to {_percent(metric.high)})"
        return text
    if name in ("failed_pages", "failed_calls"):
        return f"{metric.value:.0f} of {metric.n}"
    if name in ("eur", "eur_per_1000"):
        return f"€{metric.value:.2f}"
    if name == "seconds":
        return f"{metric.value:.0f} s"
    return f"{metric.value:,.0f}" if name == "published" else f"{metric.value:.1f}"


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    return [
        f"| {' | '.join(head)} |",
        "|" + "---|" * len(head),
        *(f"| {' | '.join(row)} |" for row in rows),
    ]


def _conclusion(other: WriterScore, confirmed: Difference) -> str:
    name = f"The {WRITERS[Alias(other.alias)]} writer (`{other.model}`)"
    span = f"{_points(confirmed.low)} to {_points(confirmed.high)}"
    if not confirmed.differs:
        return (
            f"{name}: this comparison found no difference in quality. Its confirmed rate is "
            f"{_points(confirmed.value)} points from the frontier writer's, with an interval of "
            f"{span} that includes 0. That is not proof that there is none."
        )
    better, higher = ("better", "higher") if confirmed.value > 0 else ("worse", "lower")
    return (
        f"{name}: **{better}** than the frontier writer. Its confirmed rate is "
        f"{abs(confirmed.value) * 100:.1f} points {higher} (95% interval of the difference: "
        f"{span})."
    )


def comparison_markdown(writers: Sequence[WriterScore], usd_per_eur: float) -> str:
    base = next(w for w in writers if w.alias == BASELINE)
    others = [w for w in writers if w.alias != BASELINE]
    found = {
        (w.alias, label): compare_writers(base, w, label)
        for w in others
        for label in ("confirmed", "contradicted")
    }
    heads = [WRITERS[Alias(w.alias)].capitalize() for w in writers]
    overall = {w.alias: writer_metrics(w, None, usd_per_eur) for w in writers}
    shared = " and ".join(str(found[w.alias, "confirmed"].pages) for w in others)
    unverified = sum(p.labels["unverified"] for w in writers for p in w.pages)
    out = [
        "# Model comparison: who writes the pages",
        "",
        "Generated by `warden compare report` from the saved runs in `comparison/` "
        "(spec: docs/specs/m6-comparison-security.md). Don't edit by hand.",
        "",
        f"The same {len(base.pages)} pages of three repositories, written by {len(writers)} "
        "models from the same excerpts with the same prompt, effort, citation checks and repair "
        "rounds. One verifier, from another model family than every writer, checks each sentence "
        "and is not told who wrote it. First drafts are compared: contradicted sentences are not "
        "rewritten.",
        "",
        "## Result",
        "",
        *(f"- {_conclusion(w, found[w.alias, 'confirmed'])}" for w in others),
        "",
        "The rule was fixed before the run: two writers differ in quality only if the 95% interval "
        "of the difference in confirmed rate excludes 0.",
        "",
        "## All three repositories",
        "",
        *_table(
            ["", *heads],
            [
                [title, *(_show(name, overall[w.alias].get(name)) for w in writers)]
                for name, title in _LINES
            ],
        ),
        "",
        "## Compared page by page with the frontier writer",
        "",
        *_table(
            [
                "Writer",
                "Rate",
                "Difference in points (95% interval)",
                "Pages higher / lower / tied",
                "Sign test",
            ],
            [
                [
                    WRITERS[Alias(w.alias)].capitalize(),
                    label,
                    f"{_points(d.value)} ({_points(d.low)} to {_points(d.high)})",
                    f"{d.higher} / {d.lower} / {d.pages - d.higher - d.lower}",
                    "p < 0.001" if d.p_value < 0.001 else f"p = {d.p_value:.3f}",
                ]
                for w in others
                for label in ("confirmed", "contradicted")
                for d in [found[w.alias, label]]
            ],
        ),
        "",
        "Pages are the unit, because the sentences of one page share a context: the intervals "
        "resample pages (2,000 times), and the two-sided sign test counts pages and drops ties. "
        f"Pages compared: {shared} of {len(base.pages)}.",
        "",
        "## By repository",
        "",
        *_table(
            ["Repository", "Rate", *heads],
            [
                [
                    repo.rsplit("/", 1)[-1],
                    label,
                    *(
                        _show(label, writer_metrics(w, repo, usd_per_eur).get(label))
                        for w in writers
                    ),
                ]
                for repo in _repos(writers)
                for label in ("confirmed", "contradicted")
            ],
        ),
        "",
        "## What the verifier contradicted",
        "",
        f"The first {EXAMPLES} of each writer, in page order. All of them are in `comparison/`.",
    ]
    for writer in writers:
        out += ["", f"**{WRITERS[Alias(writer.alias)].capitalize()}**", ""]
        out += _examples(writer) or ["- none"]
    out += [
        "",
        "## How it was measured",
        "",
        *(f"- **{WRITERS[Alias(w.alias)].capitalize()} writer:** {_described(w)}" for w in writers),
        f"- **Verifier:** {_verifier(writers)}",
        f"- **Writer prompt version:** `{base.pages[0].row.prompt_version}`",
        "- **Cost** is the writer's calls, repair rounds included, without the verifier's. Cost "
        "and time belong to the host as much as to the model.",
        "- **What favours the frontier writer:** the prompt was written and tuned on models of its "
        "family. Each page was written once.",
        "- **The verifier is strict:** on the published pages, the owner found most of the "
        "sentences it had rejected to be true ([results.md](results.md), calibration). The "
        "contradicted rates are therefore upper bounds, measured the same way for every writer.",
        f"- **Sentences without a label:** {unverified}"
        f"{', left out of the rates' if unverified else ''}.",
    ]
    return "\n".join(out) + "\n"


def _examples(writer: WriterScore) -> list[str]:
    lines: list[str] = []
    for page in writer.pages:
        for claim in page.row.claims:
            label = writer.labels.get((page.row.repo, claim["key"]))
            if label and label.label == "contradicted" and len(lines) < EXAMPLES:
                cites = ", ".join(
                    f"`{c['path']}:{c['start']}-{c['end']}`" for c in claim["citations"]
                )
                lines.append(
                    f"- {_plain(claim['text'])} ({page.row.repo.rsplit('/', 1)[-1]}, {cites}). "
                    f"*Verifier:* {_plain(label.reason)}"
                )
    return lines


def _plain(text: str) -> str:
    """Model text as one line that can't start a block or a tag in the report."""
    return " ".join(text.split()).replace("<", "&lt;")
