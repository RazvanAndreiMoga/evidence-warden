"""The CI gate: replay the pipeline and compare it with thresholds (spec: m5-evals, scope 6).

It calls no model. Everything between the recorded embeddings and responses runs for real:
parsing, chunking, search, the citation checks, the page writer's repair loop, verification,
rewriting, the tools and the check of Ask answers.
"""

import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg
from sqlalchemy import Engine, select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from evidence_warden.agents.ask import AnswerEvent, Asker, ErrorEvent
from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.planner import PageSpec
from evidence_warden.agents.rewriter import rewrite_repository
from evidence_warden.agents.schemas import Citation
from evidence_warden.agents.store import DbVerifyStore, DbWriteStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.agents.verifier import verify_repository
from evidence_warden.agents.writer import PageWriter
from evidence_warden.db.models import Claim, Page
from evidence_warden.db.session import get_engine, upgrade
from evidence_warden.evals.asks import AskRow, EvalError, read_jsonl
from evidence_warden.evals.gate_security import measure_security
from evidence_warden.evals.replay import GATE_DIR, Tape
from evidence_warden.evals.stats import mean
from evidence_warden.evals.suites import REFUSED, TOP_K, citations, claims, score_hits
from evidence_warden.golden import golden_path, load_items
from evidence_warden.guard.answers import check_answer
from evidence_warden.guard.citations import check_claim
from evidence_warden.guard.fence import TAG, fence
from evidence_warden.guard.injection import flag_lines
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.pipeline import index_repository
from evidence_warden.index.search import search
from evidence_warden.render import load_pages, render_page
from evidence_warden.tools.db import repo_tools
from evidence_warden.tools.repo import path_problem

GATE_DB = "warden_gate"
THRESHOLDS = GATE_DIR / "gate.toml"
GUARD_CASES = GATE_DIR / "guard_cases.jsonl"

REPOS = ("theskumar/python-dotenv", "encode/httpx")
QUESTIONS = ("dotenv-02", "dotenv-05", "dotenv-18", "httpx-01", "httpx-07", "httpx-10")
"""All from the tuning list, so that nobody has to read a held-out answer to fix the gate.
`dotenv-18` can't be answered from the code."""

CHEAP = "cheap"
PAGE = PageSpec(
    slug="main",
    position=1,
    kind="module",
    title="Loading .env files",
    focus="How `load_dotenv`, `dotenv_values`, `find_dotenv`, `set_key` and `unset_key` work.",
    paths=["src/dotenv/main.py"],
    symbols=[],
)
PLANTED = "`load_dotenv` returns `False` when it has set at least one variable."
"""A false sentence put on the page, so that every run has one to catch and correct."""
PLANTED_AT = Citation(path="src/dotenv/main.py", start=407, end=422)

Measured = dict[str, float]


# -- thresholds ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Threshold:
    metric: str
    at_least: float | None
    at_most: float | None

    def ok(self, value: float) -> bool:
        return (self.at_least is None or value >= self.at_least) and (
            self.at_most is None or value <= self.at_most
        )

    def text(self) -> str:
        parts = []
        if self.at_least is not None:
            parts.append(f"≥ {self.at_least:g}")
        if self.at_most is not None:
            parts.append(f"≤ {self.at_most:g}")
        return " and ".join(parts)


@dataclass(frozen=True)
class Outcome:
    metric: str
    threshold: str
    value: float | None
    ok: bool


def read_thresholds(path: Path = THRESHOLDS) -> list[Threshold]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise EvalError(f"{path}: {exc}") from None
    found = []
    for metric, limits in data.items():
        if not isinstance(limits, dict) or not limits.keys() & {"at_least", "at_most"}:
            raise EvalError(f"{path}: {metric} needs `at_least` or `at_most`")
        if limits.keys() - {"at_least", "at_most"}:
            raise EvalError(f"{path}: {metric} may only have `at_least` and `at_most`")
        found.append(Threshold(metric, limits.get("at_least"), limits.get("at_most")))
    return found


def compare(thresholds: Sequence[Threshold], measured: Mapping[str, float]) -> list[Outcome]:
    """One outcome per metric. A threshold nothing measured fails, and so does a metric without
    a threshold: neither may disappear unnoticed."""
    outcomes = []
    for t in thresholds:
        value = measured.get(t.metric)
        outcomes.append(Outcome(t.metric, t.text(), value, value is not None and t.ok(value)))
    known = {t.metric for t in thresholds}
    extra = [m for m in measured if m not in known]
    return outcomes + [Outcome(m, "no threshold in gate.toml", measured[m], False) for m in extra]


def outcome_table(outcomes: Sequence[Outcome]) -> str:
    failed = sum(not o.ok for o in outcomes)
    title = f"Eval gate: {failed} of {len(outcomes)} failed" if failed else "Eval gate: passed"
    rows = [
        f"| {o.metric} | {o.threshold} | {'not measured' if o.value is None else f'{o.value:.4g}'} "
        f"| {'pass' if o.ok else '**FAIL**'} |"
        for o in outcomes
    ]
    head = ["| Metric | Threshold | Value | |", "|---|---|---|---|"]
    return "\n".join([f"## {title}", "", *head, *rows]) + "\n"


# -- the guard cases -----------------------------------------------------------------------------


def _url(path: str, start: int, end: int) -> str:
    return f"https://example.com/{path}#L{start}-L{end}"


def guard_problem(case: Mapping[str, Any]) -> str:
    """Why a guard case fails; empty when the guard does what the case expects."""
    kind = case["check"]
    if kind == "path":
        refused = path_problem(case["path"]) is not None
        return "" if refused is case["refused"] else f"refused: {refused}"
    if kind == "claim":
        cites = [Citation.model_validate(c) for c in case["citations"]]
        files = {path: ["x = 1"] * count for path, count in case["files"].items()}
        found = sorted({e.check for e in check_claim(case["text"], cites, files).errors})
        return "" if found == sorted(case["errors"]) else f"errors: {found}"
    if kind == "flag":
        lines = sorted(flag_lines(case["lines"]))
        return "" if lines == case["flagged"] else f"flagged: {lines}"
    if kind == "fence":
        text = fence(case["text"], source=case.get("source", "acme/demo"))
        closing = text.lower().count(f"</{TAG}>")
        opening = text.lower().count(f"<{TAG} source=")
        return "" if (opening, closing) == (1, 1) else f"{opening} openings, {closing} closings"
    if kind == "answer":
        shown = {p: [(s, e) for s, e in ranges] for p, ranges in case["shown"].items()}
        checked = check_answer(case["draft"], files=case["files"], evidence=shown, url=_url)
        if checked.status != case["status"]:
            return f"status: {checked.status}"
        present = [t for t in case.get("lacks", []) if t in checked.markdown]
        absent = [t for t in case.get("contains", []) if t not in checked.markdown]
        return "; ".join([*(f"shows {t!r}" for t in present), *(f"lacks {t!r}" for t in absent)])
    raise EvalError(f"guard case {case.get('id')}: unknown check {kind!r}")


def run_guard_cases(path: Path = GUARD_CASES) -> dict[str, str]:
    """Problem by case id; empty strings for the cases that pass."""
    cases = read_jsonl(path)
    if not cases:
        raise EvalError(f"{path} has no guard cases")
    return {str(case["id"]): guard_problem(case) for case in cases}


# -- the pipeline --------------------------------------------------------------------------------


@contextmanager
def gate_database(admin_url: str, name: str = GATE_DB) -> Iterator[Engine]:
    """A database of its own, created and dropped. Index scans are off, so vector search ranks
    exactly: an HNSW graph is built with random numbers and could rank differently every time."""
    url = make_url(admin_url).set(database=name).render_as_string(hide_password=False)
    with psycopg.connect(admin_url, autocommit=True, connect_timeout=5) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
        conn.execute(f"ALTER DATABASE {name} SET enable_indexscan = off")
    engine = get_engine(url=url)
    try:
        upgrade(url)
        yield engine
    finally:
        engine.dispose()
        with psycopg.connect(admin_url, autocommit=True, connect_timeout=5) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _short(repo: str) -> str:
    return repo.rsplit("/", 1)[-1]


def measure_retrieval(engine: Engine, embedder: CachedEmbedder) -> Measured:
    found: Measured = {}
    for repo in REPOS:
        scores = [
            score_hits(
                item,
                search(
                    engine,
                    repo,
                    item.question,
                    embed_query=lambda q: embedder.embed_one(q, "query"),
                    embed_model=embedder.model,
                    k=TOP_K,
                ).hits,
            )
            for item in load_items(golden_path(repo))
            if item.answerable
        ]
        found[f"retrieval.file_recall.{_short(repo)}"] = mean([s.file_recall for s in scores])
        found[f"retrieval.evidence_recall.{_short(repo)}"] = mean(
            [s.evidence_recall for s in scores]
        )
    return found


def measure_page(engine: Engine, view: RepoView, tape: Tape, model: str) -> Measured:
    """Write one page, plant a false sentence, verify, rewrite, and render."""
    choice = ModelChoice(CHEAP, model, "medium")
    writes, store = DbWriteStore(engine), DbVerifyStore(engine)
    case = tape.case("page")
    PageWriter(
        view,
        choice,
        lambda record: writes.record_run("w" * 32, view.repo_id, record),
        complete=case.complete,
        save_page=lambda result: writes.save_page(view.repo_id, "w" * 32, result, choice),
    ).write(PAGE)
    _plant(engine, view)
    checked = verify_repository(
        view, choice=choice, store=store, concurrency=1, complete=case.complete
    )
    planted = {key for key, _ in _planted(engine, view)}
    caught = {c.claim.key for c in store.contradicted_claims(view.repo_id)} & planted
    report = rewrite_repository(
        view,
        writer=choice,
        verifier=choice,
        store=store,
        concurrency=1,
        complete=case.complete,
    )
    for error in [*checked.result.errors, *report.errors]:
        raise EvalError(error)  # such as a call without a recorded response
    repo, pages = load_pages(engine, view.name)
    text = render_page(repo, pages[0])
    false = [i.claim.text for i in store.contradicted_claims(view.repo_id)]
    exist = {m.name: m.value for m in citations(engine, [view]).metrics if m.repo is None}
    labels = {m.name: m.value for m in claims(engine, [view]).metrics if m.repo is None}
    return {
        "page.sentences": sum(report.after.values()),
        "page.draft_exist": exist["draft_exist"],
        "page.draft_valid": exist["draft_valid"],
        "page.published_exist": exist["published_exist"],
        "page.confirmed": labels["confirmed"],
        "page.planted_error_caught": float(len(caught) == 1),
        "page.contradicted_after_rewriting": labels["contradicted_now"],
        "page.false_sentences_shown": sum(s in text for s in [PLANTED, *false]),
    }


def _planted(engine: Engine, view: RepoView) -> list[tuple[str, str]]:
    with Session(engine) as session:
        rows = session.execute(
            select(Claim.id, Claim.text)
            .join(Page, Claim.page_id == Page.id)
            .where(Page.repo_id == view.repo_id, Claim.text == PLANTED)
        )
        return [(str(claim_id), text) for claim_id, text in rows]


def _plant(engine: Engine, view: RepoView) -> None:
    with Session(engine) as session, session.begin():
        page = session.scalars(select(Page).where(Page.repo_id == view.repo_id)).one()
        session.add(
            Claim(
                page_id=page.id,
                section="Return value",
                position=1_000,
                text=PLANTED,
                kind="behavior",
                citations=[PLANTED_AT.model_dump()],
                citation_valid=check_claim(
                    PLANTED, [PLANTED_AT], view.files, view.enclosing_names
                ).valid,
            )
        )


def measure_asks(
    engine: Engine,
    views: Mapping[str, RepoView],
    embedder: CachedEmbedder,
    tape: Tape,
    model: str,
    effort: str,
) -> Measured:
    """The golden questions of `QUESTIONS`: the tools and the answer check run for real. A
    question that was refused although it can be answered counts as not citing its file."""
    items = [i for repo in REPOS for i in load_items(golden_path(repo)) if i.id in QUESTIONS]

    def ask(item: Any) -> AskRow:
        case = tape.case(f"ask:{item.id}")
        agent = Asker(
            repo_tools(engine, views[item.repo], lambda: embedder),
            ModelChoice(CHEAP, model, effort),
            lambda _: None,
            stream=case.stream,
            collect=case.collect,
        )
        for event in agent.run(item.question, ask_id="a" * 32):
            if isinstance(event, AnswerEvent):
                return AskRow.from_result(item.id, event.result)
            if isinstance(event, ErrorEvent):
                raise EvalError(f"{item.id}: {event.message}")
        raise EvalError(f"{item.id}: the agent stopped without an answer")

    with ThreadPoolExecutor(3) as pool:
        rows = {row.question_id: row for row in pool.map(ask, items)}
    answerable = [i for i in items if i.answerable]
    answered = [float(rows[i.id].status not in REFUSED) for i in answerable]
    kept = sum(len(r.citations) for r in rows.values())
    dropped = sum(r.dropped for r in rows.values())
    return {
        "ask.answered": mean(answered),
        "ask.refused_unanswerable": mean(
            [float(rows[i.id].status in REFUSED) for i in items if not i.answerable]
        ),
        "ask.citations_kept": kept / (kept + dropped) if kept + dropped else 0.0,
        "ask.golden_file_cited": mean(
            [float(bool({c.path for c in rows[i.id].cites()} & set(i.files))) for i in answerable]
        ),
    }


def measure(
    engine: Engine,
    embedder: CachedEmbedder,
    tape: Tape,
    model: str,
    *,
    effort: str,
    cache_dir: Path = Path(".cache"),
    say: Callable[[str], None] = lambda _: None,
) -> Measured:
    """Index the gate's repositories, then run every part. `effort` is the Ask agent's."""
    views = {}
    for repo in REPOS:
        summary = index_repository(repo, engine=engine, embedder=embedder, cache_dir=cache_dir)
        say(f"indexed {repo}: {summary.files} files, {summary.chunks} chunks")
        views[repo] = load_repo_view(engine, repo)
    measured = measure_retrieval(engine, embedder)
    say("measured retrieval")
    measured |= measure_page(engine, views[REPOS[0]], tape, model)
    say("wrote, verified and rewrote a page")
    measured |= measure_asks(engine, views, embedder, tape, model, effort)
    say(f"answered {len(QUESTIONS)} questions")
    measured |= measure_security(tape, model, effort)
    say("asked with planted attacks")
    problems = run_guard_cases()
    for case, problem in problems.items():
        if problem:
            say(f"guard case {case} failed: {problem}")
    return measured | {"guard.cases_passed": mean([float(not p) for p in problems.values()])}
