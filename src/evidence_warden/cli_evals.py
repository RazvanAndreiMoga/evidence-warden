"""`warden judge`: choose the model that grades Ask answers (spec: docs/specs/m5-evals.md)."""

import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated

import click
import typer
from rich.console import Console
from sqlalchemy import Engine

from evidence_warden import llm
from evidence_warden.agents.ask import Asker
from evidence_warden.agents.context import RepoView
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.agents.schemas import AlteredAnswer
from evidence_warden.agents.store import DbAskStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.calibration.dataset import CalibrationError
from evidence_warden.cli_common import ASK_EFFORT, Effort, load_views, printable_stdout
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.evals.asks import AskRow, AskRun, EvalError, asks_path, run_asks
from evidence_warden.evals.judge import Grade, Judge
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
from evidence_warden.golden import GoldenError, GoldenItem, golden_path, load_items
from evidence_warden.index.pipeline import load_repo_configs
from evidence_warden.index.search import SearchError
from evidence_warden.tools.db import db_embedder, once, repo_tools

# What stops a command with one line instead of a traceback.
STOPPERS = (SearchError, SchemaMissingError, EvalError, GoldenError, CalibrationError)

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
    path = asks_path(alias, effort, load_prompt("asker").version)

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
