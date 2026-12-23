"""`warden judge` and `warden eval` (spec: docs/specs/m5-evals.md)."""

import os
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import click
import typer
from rich.console import Console
from sqlalchemy import Engine

from evidence_warden import llm
from evidence_warden.agents.ask import Asker, ask_prompt_version
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import AlteredAnswer
from evidence_warden.agents.store import DbAskStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.calibration.dataset import CalibrationError
from evidence_warden.cli_common import ASK_EFFORT, Effort, load_views, printable_stdout
from evidence_warden.cli_redteam import load_security
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.evals.asks import (
    AskRow,
    AskRun,
    EvalError,
    asks_path,
    read_asks,
    run_asks,
)
from evidence_warden.evals.comparison import read_comparison
from evidence_warden.evals.comparison import suite as comparison_suite
from evidence_warden.evals.gate import (
    compare,
    gate_database,
    measure,
    outcome_table,
    read_thresholds,
)
from evidence_warden.evals.judge import Grade, Judge, ToGrade
from evidence_warden.evals.judge_labeller import AnswerLabeller
from evidence_warden.evals.judge_set import (
    CANDIDATES,
    GRADES_DIR,
    LABELS_PATH,
    PER_REPO,
    REPORT_PATH,
    SAME_FAMILY,
    SEED,
    SET_PATH,
    AnswerAlterer,
    Candidate,
    Slot,
    build_judge_set,
    judge_markdown,
    read_answer_labels,
    read_set,
    write_set,
)
from evidence_warden.evals.redteam_report import suite as security_suite
from evidence_warden.evals.replay import (
    EMBEDDINGS,
    GATE_DIR,
    RECORDED,
    RESPONSES,
    EmbeddingArchive,
    Tape,
    check_recorded,
    save_recorded,
)
from evidence_warden.evals.results import (
    RESULTS_JSON,
    RESULTS_MD,
    Results,
    SuiteResult,
    merge,
    publish,
    read_results,
    results_markdown,
    save_to_db,
)
from evidence_warden.evals.stats import mean, percentile
from evidence_warden.evals.suites import (
    REFUSED,
    TOP_K,
    ask_metrics,
    calibration,
    citations,
    claims,
    cost,
    judge_warning,
    retrieval,
)
from evidence_warden.golden import GoldenError, GoldenItem, golden_path, load_items, tuning_ids
from evidence_warden.index.clone import GitError
from evidence_warden.index.pipeline import load_repo_configs
from evidence_warden.index.search import Hit, SearchError
from evidence_warden.index.search import search as run_search
from evidence_warden.tools.db import db_embedder, once, repo_tools

# What stops a command with one line instead of a traceback.
STOPPERS = (SearchError, SchemaMissingError, EvalError, GoldenError, CalibrationError)

GATE_EFFORT = "low"
"""The effort of `cheap` as the gate's Ask agent."""

judge_app = typer.Typer(
    help="Choose the model that grades Ask answers (spec: docs/specs/m5-evals.md, scope 4).",
    no_args_is_help=True,
)


def _fail(command: str, error: object) -> typer.Exit:
    typer.echo(f"{command} failed: {error}", err=True)
    return typer.Exit(code=1)


def golden_questions(repos: Sequence[str] | None = None) -> list[GoldenItem]:
    """The golden questions of `repos` (default: all pinned repositories), in file order."""
    names = repos or [c.name for c in load_repo_configs().values()]
    return [item for name in names for item in load_items(golden_path(name))]


def ask_questions(
    engine: Engine,
    settings: Settings,
    views: Mapping[str, RepoView],
    items: Sequence[GoldenItem],
    alias: str,
    effort: str,
    *,
    concurrency: int = 4,
    budget_usd: float | None = None,
    say: Callable[[str], None] = typer.echo,
) -> tuple[AskRun, Path]:
    """Answer `items` for real, recorded in the database and in the run's file."""
    store = DbAskStore(engine)
    embedder = once(lambda: db_embedder(engine, settings))
    choice = ModelChoice(alias, llm.alias_model(alias, settings=settings), effort)
    path = asks_path(alias, effort, ask_prompt_version())

    def make(item: GoldenItem, ask_id: str) -> Asker:
        view = views[item.repo]
        return Asker(
            repo_tools(engine, view, embedder),
            choice,
            lambda run: store.record_run(ask_id, view.repo_id, run),
        )

    def done(row: AskRow) -> None:
        say(f"  {row.question_id:<12} {row.status:<10} ${row.cost_usd:.4f} {row.seconds:5.1f}s")

    run = run_asks(
        items,
        make,
        path,
        new_id=lambda: uuid.uuid4().hex,
        save=lambda result: store.save_ask(result, "eval"),
        done=done,
        concurrency=concurrency,
        budget_usd=budget_usd,
    )
    for question, reason in sorted(run.failed.items()):
        say(f"  {question:<12} no answer: {reason}")
    return run, path


@judge_app.command("build")
def judge_build(
    seed: Annotated[int, typer.Option("--seed", help="Seed for the draw and the order")] = SEED,
    per_repo: Annotated[
        int, typer.Option("--per-repo", min=1, max=15, help="Answers per repository")
    ] = PER_REPO,
    effort: Annotated[Effort, typer.Option("--effort", help="Effort of `asker`")] = ASK_EFFORT,
) -> None:
    """Answer the golden questions the owner will label (live: about $0.35).

    A third come from `asker`, a third from `cheap` at low effort, and a third are `asker`
    answers with one fact made false.
    """
    if SET_PATH.exists():
        raise _fail(
            "build",
            f"{SET_PATH} exists; the labels refer to its ids, so delete it yourself to build a "
            "new set",
        )
    settings = get_settings()
    engine = get_engine(settings)
    job_id = uuid.uuid4().hex
    spent = 0.0
    try:
        require_schema(engine)
        questions = golden_questions()
        views = load_views(engine, ((q.repo, q.commit) for q in questions))
        cheap = ModelChoice("cheap", llm.alias_model("cheap", settings=settings), "medium")

        def answer(slots: Sequence[Slot]) -> dict[str, AskRow]:
            nonlocal spent
            rows: dict[str, AskRow] = {}
            for alias, level, origins in (
                ("asker", effort.value, ("asker", "altered")),
                ("cheap", "low", ("cheap",)),
            ):
                items = [s.question for s in slots if s.origin in origins]
                if items:
                    typer.echo(f"{len(items)} questions to `{alias}` ({level})")
                    run, _ = ask_questions(engine, settings, views, items, alias, level)
                    spent += run.new_cost_usd
                    rows |= run.rows
            return rows

        def alter(question: GoldenItem, row: AskRow) -> AlteredAnswer:
            view = views[question.repo]

            def sink(record: RunRecord) -> None:
                nonlocal spent
                spent += record.cost_usd
                record_run(engine, job_id, view.repo_id, record)

            return AnswerAlterer(cheap, sink)(view, question.question, row)

        items = build_judge_set(questions, answer, alter, seed=seed, per_repo=per_repo)
    except STOPPERS as exc:
        raise _fail("build", exc) from None
    write_set(SET_PATH, items)
    typer.echo(f"{len(items)} answers (seed {seed}) in {SET_PATH}; ${spent:.4f}")


@judge_app.command("label")
def judge_label() -> None:
    """Label the judge set, one answer at a time; resumes where you stopped."""
    engine = get_engine(get_settings())
    try:
        require_schema(engine)
        items = read_set(SET_PATH)
        views = load_views(engine, ((i.repo, i.commit) for i in items))
    except STOPPERS as exc:
        raise _fail("label", exc) from None
    printable_stdout()
    labeller = AnswerLabeller(
        items,
        views,
        LABELS_PATH,
        Console(highlight=False),
        read_key=click.getchar,
        read_line=lambda prompt: str(typer.prompt(prompt, default="", show_default=False)),
    )
    try:
        labeller.run()
    except KeyboardInterrupt:
        typer.echo(f"\nstopped; every label so far is saved in {LABELS_PATH}")


@judge_app.command("compare")
def judge_compare(
    alias: Annotated[
        list[str] | None, typer.Option("--alias", help="Candidate to run (default: all three)")
    ] = None,
    effort: Annotated[Effort, typer.Option("--effort", help="Reasoning effort")] = Effort.MEDIUM,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Answers graded at the same time")
    ] = 4,
) -> None:
    """Grade the judge set with each candidate and compare with the owner's labels (live).

    Grades are saved as they arrive, so a second run only grades what is missing.
    """
    names = [str(a) for a in CANDIDATES]
    unknown = [a for a in alias or [] if a not in names]
    if unknown:
        raise _fail("compare", f"unknown candidate {', '.join(unknown)}; use {', '.join(names)}")
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        items = read_set(SET_PATH)
        labels = read_answer_labels(LABELS_PATH)
        views = load_views(engine, ((i.repo, i.commit) for i in items))
    except STOPPERS as exc:
        raise _fail("compare", exc) from None
    unlabelled = sum(i.id not in labels for i in items)
    if unlabelled:
        typer.echo(f"warning: {unlabelled} of {len(items)} answers have no label yet", err=True)
    job_id = uuid.uuid4().hex

    def sink(repo: str, record: RunRecord) -> None:
        record_run(engine, job_id, views[repo].repo_id, record)

    candidates: list[Candidate] = []
    failed: dict[str, str] = {}
    for name in alias or names:
        choice = ModelChoice(name, llm.alias_model(name, settings=settings), effort.value)
        judge = Judge(views, choice, sink)
        path = grades_path(name, effort.value, judge.prompt_version)
        run = judge.run([i.to_grade() for i in items], path, concurrency=concurrency)
        spent = sum(r.cost_usd for r in run.records)
        typer.echo(f"{name}: {len(run.grades)} of {len(items)} graded, ${spent:.4f} now, {path}")
        failed |= {f"{name} {key}": reason for key, reason in run.failed.items()}
        grades: dict[str, Grade] = run.grades
        candidates.append(Candidate(name, choice.model, choice.effort, name in SAME_FAMILY, grades))
    for key, reason in failed.items():
        typer.echo(f"  {key} not graded: {reason}", err=True)
    if labels:
        text = judge_markdown(candidates, items, labels)
        REPORT_PATH.write_bytes(text.encode("utf-8"))
        printable_stdout()
        typer.echo(f"{text}\nreport: {REPORT_PATH}")
    if failed:
        raise typer.Exit(code=1)


def grades_path(alias: str, effort: str, prompt_version: str, directory: Path = GRADES_DIR) -> Path:
    return directory / f"{alias}-{effort}-{prompt_version}.jsonl"


# -- warden eval ---------------------------------------------------------------------------------

eval_app = typer.Typer(
    help="Measure every part and publish the numbers (spec: docs/specs/m5-evals.md).",
    no_args_is_help=True,
)


class Suite(StrEnum):
    CITATIONS = "citations"
    CLAIMS = "claims"
    CALIBRATION = "calibration"
    RETRIEVAL = "retrieval"
    ASK = "ask"
    COMPARISON = "comparison"
    SECURITY = "security"
    COST = "cost"


FREE_SUITES = tuple(s for s in Suite if s is not Suite.ASK)


class Split(StrEnum):
    ALL = "all"
    TUNE = "tune"
    HELD_OUT = "held-out"


@dataclass(frozen=True)
class Graded:
    """Ask answers with the judge's grades, for one setting of the agent."""

    items: list[GoldenItem]
    rows: dict[str, AskRow]
    grades: dict[str, Grade]
    choice: ModelChoice
    judge: ModelChoice
    grades_path: Path
    prompt_version: str
    new_cost_usd: float
    failed: dict[str, str]


def split_questions(items: Sequence[GoldenItem], split: Split) -> list[GoldenItem]:
    tune = tuning_ids()
    if split is Split.ALL:
        return list(items)
    return [i for i in items if (i.id in tune) is (split is Split.TUNE)]


def ask_and_grade(
    engine: Engine,
    settings: Settings,
    views: Mapping[str, RepoView],
    items: Sequence[GoldenItem],
    effort: str,
    concurrency: int,
) -> Graded:
    """Answer and grade what isn't saved yet. Refusals need no judge."""
    typer.echo(f"{len(items)} questions to `asker` ({effort}); saved answers are kept")
    run, path = ask_questions(
        engine, settings, views, items, "asker", effort, concurrency=concurrency
    )
    job_id = uuid.uuid4().hex
    judge_choice = ModelChoice("judge", llm.alias_model("judge", settings=settings), "medium")

    def sink(repo: str, record: RunRecord) -> None:
        record_run(engine, job_id, views[repo].repo_id, record)

    judge = Judge(views, judge_choice, sink)
    to_grade = [
        ToGrade(i.id, i.repo, i.question, i.reference_answer, row.text(), row.cites())
        for i in items
        if i.answerable and (row := run.rows.get(i.id)) and row.status not in REFUSED
    ]
    graded_path = path.with_name(f"{path.stem}-graded-{judge.prompt_version}.jsonl")
    graded = judge.run(to_grade, graded_path, concurrency=concurrency)
    for key, reason in sorted(graded.failed.items()):
        typer.echo(f"  {key} not graded: {reason}", err=True)
    return Graded(
        list(items),
        run.rows,
        graded.grades,
        ModelChoice("asker", llm.alias_model("asker", settings=settings), effort),
        judge_choice,
        graded_path,
        ask_prompt_version(),
        run.new_cost_usd + sum(r.cost_usd for r in graded.records),
        {**run.failed, **graded.failed},
    )


def _load(engine: Engine) -> tuple[list[GoldenItem], dict[str, RepoView]]:
    require_schema(engine)
    items = golden_questions()
    return items, load_views(engine, ((i.repo, i.commit) for i in items))


Concurrency = Annotated[
    int, typer.Option("--concurrency", min=1, max=8, help="Questions asked at the same time")
]


@eval_app.command("ask")
def eval_ask(
    effort: Annotated[Effort, typer.Option("--effort", help="Effort of `asker`")] = ASK_EFFORT,
    split: Annotated[
        Split, typer.Option("--split", help="The tuning questions, the held-out ones, or all")
    ] = Split.TUNE,
    concurrency: Concurrency = 4,
) -> None:
    """Try a setting of the Ask agent: answer, grade, and print the scores (live).

    It doesn't touch the published results. About $0.02 per question.
    """
    settings = get_settings()
    engine = get_engine(settings)
    try:
        items, views = _load(engine)
        chosen = split_questions(items, split)
        graded = ask_and_grade(engine, settings, views, chosen, effort.value, concurrency)
        metrics = ask_metrics(graded.items, graded.rows, graded.grades)
    except STOPPERS as exc:
        raise _fail("eval ask", exc) from None
    typer.echo(
        f"{split.value}, effort {effort.value}, prompt {graded.prompt_version}, "
        f"judge {graded.judge.model}: ${graded.new_cost_usd:.4f} now"
    )
    for metric in metrics:
        if metric.repo is None:
            typer.echo(f"  {metric.name:<22} {metric.value:6.1%}  ({metric.n})")
    costs = [graded.rows[i.id].cost_usd for i in graded.items]
    seconds = [graded.rows[i.id].seconds for i in graded.items]
    statuses = Counter(graded.rows[i.id].status for i in graded.items)
    typer.echo(f"  cost per question      ${mean(costs):.4f}")
    typer.echo(f"  seconds, median        {percentile(seconds, 0.5):.1f}")
    typer.echo("  statuses               " + ", ".join(f"{v} {k}" for k, v in statuses.items()))
    for item in graded.items:
        grade = graded.grades.get(item.id)
        labels = f"{grade.correctness}, {grade.groundedness}" if grade else "-"
        typer.echo(f"  {item.id:<12} {graded.rows[item.id].status:<10} {labels}")


@eval_app.command("run")
def eval_run(
    suite: Annotated[
        list[Suite] | None,
        typer.Option("--suite", help="Suite to run (default: all but `ask`, which costs money)"),
    ] = None,
    concurrency: Concurrency = 4,
) -> None:
    """Run eval suites and update results.json, results.md and the README table.

    `ask` answers and grades every golden question that has no saved answer for the current
    prompt and effort (live, at most about $1.70). A suite that doesn't run keeps its numbers.
    """
    wanted = suite or list(FREE_SUITES)
    settings = get_settings()
    engine = get_engine(settings)
    run_id = uuid.uuid4().hex
    new: Results = {}
    failed: dict[str, str] = {}
    try:
        old = read_results()
        items, views = _load(engine)
        ordered = list(views.values())
        asks = asks_path("asker", ASK_EFFORT.value, ask_prompt_version())
        if Suite.CITATIONS in wanted:
            new["citations"] = citations(engine, ordered)
        if Suite.CLAIMS in wanted:
            new["claims"] = claims(engine, ordered)
        if Suite.CALIBRATION in wanted:
            version = load_prompt("judge").version
            model = llm.alias_model("judge", settings=settings)
            new["calibration"] = calibration(grades_path("judge", "medium", version), model)
        if Suite.RETRIEVAL in wanted:
            new["retrieval"] = _retrieval(engine, settings, items, concurrency)
        if Suite.ASK in wanted:
            graded = ask_and_grade(engine, settings, views, items, ASK_EFFORT.value, concurrency)
            failed = graded.failed
            new |= _ask_suites(graded, new.get("calibration") or old.get("calibration"))
        if Suite.COMPARISON in wanted:
            written = read_comparison([v.name for v in ordered])
            new["comparison"] = comparison_suite(written, settings.usd_per_eur)
        if Suite.SECURITY in wanted:
            scored, _, detected = load_security(engine, settings)
            new["security"] = security_suite(scored, detected)
        if Suite.COST in wanted:
            new["cost"] = cost(
                engine, ordered, list(read_asks(asks).values()), settings.usd_per_eur
            )
        results = merge(old, new, run_id)
        save_to_db(engine, run_id, new)
        publish(results)
    except STOPPERS as exc:
        raise _fail("eval run", exc) from None
    printable_stdout()
    typer.echo(results_markdown({s: results[s] for s in new}))
    typer.echo(f"run {run_id}: {', '.join(new)}; {RESULTS_MD} and the README are up to date")
    if failed:
        raise typer.Exit(code=1)


def _retrieval(
    engine: Engine, settings: Settings, items: Sequence[GoldenItem], concurrency: int
) -> SuiteResult:
    embedder = db_embedder(engine, settings)

    def find(item: GoldenItem) -> Sequence[Hit]:
        return run_search(
            engine,
            item.repo,
            item.question,
            embed_query=lambda q: embedder.embed_one(q, "query"),
            embed_model=embedder.model,
            k=TOP_K,
        ).hits

    answerable = [i for i in items if i.answerable]
    with ThreadPoolExecutor(concurrency) as pool:
        hits = dict(zip((i.id for i in answerable), pool.map(find, answerable), strict=True))
    return retrieval(answerable, lambda item: hits[item.id])


def _ask_suites(graded: Graded, calibrated: SuiteResult | None) -> Results:
    notes = {
        "agent": f"`{graded.choice.alias}` (`{graded.choice.model}`), effort "
        f"`{graded.choice.effort}`, prompt version `{graded.prompt_version}`",
        "judge": f"`{graded.judge.model}`, effort `{graded.judge.effort}`",
    }
    warning = judge_warning(calibrated)
    held = split_questions(graded.items, Split.HELD_OUT)
    tune = split_questions(graded.items, Split.TUNE)
    return {
        "ask": SuiteResult(
            ask_metrics(held, graded.rows, graded.grades),
            notes | ({"warning": warning} if warning else {}),
        ),
        "ask-tuning": SuiteResult(
            ask_metrics(tune, graded.rows, graded.grades, "ask-tuning"), notes
        ),
    }


@eval_app.command("report")
def eval_report() -> None:
    """Regenerate results.md and the README table from results.json, without running anything."""
    try:
        results = read_results()
        if not results:
            raise EvalError(f"{RESULTS_JSON} does not exist: run `warden eval run` first")
        publish(results)
    except STOPPERS as exc:
        raise _fail("eval report", exc) from None
    typer.echo(f"{RESULTS_MD} and the README table are up to date")


# -- the CI gate ---------------------------------------------------------------------------------


@eval_app.command("gate")
def eval_gate() -> None:
    """Replay the recorded pipeline and fail if a metric is worse than its threshold (free).

    Needs Postgres and GitHub, but no API key: no model is called. CI runs it on every pull
    request.
    """
    settings = get_settings()
    try:
        thresholds = read_thresholds()
        recorded = check_recorded(GATE_DIR / RECORDED)
        archive = EmbeddingArchive.load(GATE_DIR / EMBEDDINGS)
        tape = Tape.load(GATE_DIR / RESPONSES)
        with gate_database(settings.database_url.get_secret_value()) as engine:
            measured = measure(
                engine,
                archive.embedder(),
                tape,
                recorded["cheap"],
                effort=GATE_EFFORT,
                say=lambda line: typer.echo(line, err=True),
            )
    except (*STOPPERS, GitError) as exc:
        _summary(f"## Eval gate: could not run\n\n{exc}\n")
        raise _fail("eval gate", exc) from None
    outcomes = compare(thresholds, measured)
    text = outcome_table(outcomes)
    printable_stdout()
    typer.echo(text)
    _summary(text)
    if not all(o.ok for o in outcomes):
        raise typer.Exit(code=1)


def _summary(text: str) -> None:
    """Also show `text` on the GitHub page of the run."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with Path(path).open("a", encoding="utf-8") as out:
            out.write(text)


@eval_app.command("record")
def eval_record(
    missing: Annotated[
        bool,
        typer.Option("--missing", help="Keep the recorded cases and add the new ones only"),
    ] = False,
) -> None:
    """Record the gate's embeddings and responses again (live, `cheap` only: about $0.02)."""
    settings = get_settings()
    dev = get_engine(settings)
    try:
        require_schema(dev)
        source = db_embedder(dev, settings)
        model = llm.alias_model("cheap", settings=settings)
        if missing:
            check_recorded(GATE_DIR / RECORDED)
            archive = replace(EmbeddingArchive.load(GATE_DIR / EMBEDDINGS), strict=False)
            old = Tape.load(GATE_DIR / RESPONSES).responses
            tape = Tape(dict(old), live=True, kept=frozenset(case for case, *_ in old))
        else:
            archive, tape = EmbeddingArchive(source.model), Tape(live=True)
        with gate_database(settings.database_url.get_secret_value()) as engine:
            measured = measure(
                engine, archive.embedder(source), tape, model, effort=GATE_EFFORT, say=typer.echo
            )
    except Exception as exc:  # report, don't dump a traceback: nothing was saved
        raise _fail("eval record", f"{type(exc).__name__}: {exc}") from None
    archive.save(GATE_DIR / EMBEDDINGS)
    tape.save(GATE_DIR / RESPONSES)
    today = datetime.now(UTC).date().isoformat()
    save_recorded(GATE_DIR / RECORDED, today, {"cheap": model, "embed": source.model})
    spent = sum(r.cost_usd for r in tape.responses.values() if r.case not in tape.kept)
    typer.echo(f"{len(archive.vectors)} embeddings, {len(tape.responses)} responses, ${spent:.4f}")
    typer.echo("measured now (thresholds in evals/gate/gate.toml):")
    for metric, value in measured.items():
        typer.echo(f"  {metric:<44} {value:.4g}")
