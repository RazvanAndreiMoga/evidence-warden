"""`warden compare` (spec: docs/specs/m6-comparison-security.md, scope 1)."""

import uuid
from typing import Annotated

import typer

from evidence_warden import llm
from evidence_warden.agents.context import load_repo_view
from evidence_warden.agents.store import DbWriteStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.cli_common import printable_stdout, search_fn
from evidence_warden.config import get_settings
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema
from evidence_warden.evals.asks import EvalError
from evidence_warden.evals.comparison import (
    EFFORT,
    REPORT_PATH,
    VERIFIER_EFFORT,
    WRITERS,
    PageRow,
    comparison_markdown,
    labels_path,
    pages_path,
    read_comparison,
    read_pages,
    verify_pages,
    write_pages,
)
from evidence_warden.index.pipeline import load_repo_configs
from evidence_warden.index.search import SearchError
from evidence_warden.llm import Alias
from evidence_warden.tools.db import db_embedder

STOPPERS = (SearchError, SchemaMissingError, EvalError)

compare_app = typer.Typer(
    help="The same pages by a frontier and by open-weight writers "
    "(spec: docs/specs/m6-comparison-security.md).",
    no_args_is_help=True,
)

Writer = Annotated[
    list[Alias] | None, typer.Option("--writer", help="Writer to run (default: all three)")
]
RepoOption = Annotated[
    list[str] | None, typer.Option("--repo", help="owner/name (default: the pinned repositories)")
]
Concurrency = Annotated[
    int, typer.Option("--concurrency", min=1, max=8, help="Calls running at the same time")
]


def pinned_repos() -> list[str]:
    return [config.name for config in load_repo_configs().values()]


def _writers(chosen: list[Alias] | None) -> list[Alias]:
    unknown = [a.value for a in chosen or [] if a not in WRITERS]
    if unknown:
        raise EvalError(f"{', '.join(unknown)} is not a writer; use {', '.join(WRITERS)}")
    return chosen or list(WRITERS)


def _fail(command: str, error: object) -> typer.Exit:
    typer.echo(f"compare {command} failed: {error}", err=True)
    return typer.Exit(code=1)


@compare_app.command("write")
def compare_write(
    writer: Writer = None,
    repo: RepoOption = None,
    concurrency: Concurrency = 4,
    budget_usd: Annotated[
        float, typer.Option("--budget-usd", min=0.01, help="Start no more pages past this cost")
    ] = 5.0,
) -> None:
    """Write the planned pages with each writer (live, about $6 for everything).

    Pages are saved as they arrive, in evals/reports/comparison/, so a second run writes only
    what is missing. The published pages are not touched.
    """
    settings = get_settings()
    engine = get_engine(settings)
    spent = 0.0
    failed = 0
    try:
        writers = _writers(writer)
        require_schema(engine)
        embedder = db_embedder(engine, settings)
        for alias in writers:
            choice = ModelChoice(alias, llm.alias_model(alias, settings=settings), EFFORT)
            for name in repo or pinned_repos():
                view = load_repo_view(engine, name)
                plan = DbWriteStore(engine).latest_plan(view.repo_id)
                if plan is None:
                    raise EvalError(f"{view.name} has no stored plan: run `warden write` first")
                job_id = uuid.uuid4().hex

                def sink(
                    record: RunRecord, job_id: str = job_id, repo_id: int | None = view.repo_id
                ) -> None:
                    record_run(engine, job_id, repo_id, record)

                typer.echo(f"{alias} ({choice.model}): {view.name}, {len(plan)} pages")
                run = write_pages(
                    view,
                    plan,
                    choice,
                    pages_path(alias, view.name),
                    sink=sink,
                    search=search_fn(engine, view.name, embedder),
                    concurrency=concurrency,
                    budget_usd=max(0.0, budget_usd - spent),
                    done=_say_page,
                )
                spent += run.new_cost_usd
                failed += len(run.failed)
                for slug, reason in run.failed.items():
                    typer.echo(f"  {slug:<44} not written: {reason}", err=True)
    except STOPPERS as exc:
        raise _fail("write", exc) from None
    typer.echo(f"${spent:.4f} spent")
    if failed:
        typer.echo(f"{failed} pages are still missing: run the same command again", err=True)
        raise typer.Exit(code=1)


def _say_page(row: PageRow) -> None:
    if row.error:
        typer.echo(f"  {row.slug:<44} FAILED {row.error}")
        return
    typer.echo(
        f"  {row.slug:<44} {len(row.claims):>2}/{row.stats['claims_drafted']:<2} "
        f"${row.cost_usd:.4f} {row.seconds:5.1f}s {', '.join(row.hosts)}"
    )


@compare_app.command("verify")
def compare_verify(
    writer: Writer = None, repo: RepoOption = None, concurrency: Concurrency = 4
) -> None:
    """Check the sentences that have no label yet, with the calibrated verifier (live, about
    $1.10 per writer)."""
    settings = get_settings()
    engine = get_engine(settings)
    missing = 0
    try:
        writers = _writers(writer)
        require_schema(engine)
        choice = ModelChoice(
            Alias.VERIFIER, llm.alias_model(Alias.VERIFIER, settings=settings), VERIFIER_EFFORT
        )
        for alias in writers:
            for name in repo or pinned_repos():
                view = load_repo_view(engine, name)
                rows = read_pages(pages_path(alias, view.name))
                if any(row.commit != view.commit for row in rows):
                    raise EvalError(f"{view.name} is indexed at another commit than its pages")
                job_id = uuid.uuid4().hex

                def sink(
                    record: RunRecord, job_id: str = job_id, repo_id: int | None = view.repo_id
                ) -> None:
                    record_run(engine, job_id, repo_id, record)

                result = verify_pages(
                    view,
                    rows,
                    choice,
                    labels_path(alias, view.name),
                    sink=sink,
                    concurrency=concurrency,
                )
                missing += len(result.missing)
                typer.echo(
                    f"{alias}: {view.name}, {len(result.verdicts)} labels, "
                    f"{len(result.missing)} without one, ${result.cost_usd:.4f}"
                )
                for error in result.errors:
                    typer.echo(f"  {error}", err=True)
    except STOPPERS as exc:
        raise _fail("verify", exc) from None
    if missing:
        typer.echo(f"{missing} sentences have no label: run the same command again", err=True)
        raise typer.Exit(code=1)


@compare_app.command("report")
def compare_report() -> None:
    """Write model_comparison.md from the saved pages and labels (free)."""
    try:
        text = comparison_markdown(read_comparison(pinned_repos()), get_settings().usd_per_eur)
    except STOPPERS as exc:
        raise _fail("report", exc) from None
    REPORT_PATH.write_bytes(text.encode("utf-8"))
    printable_stdout()
    typer.echo(f"{text}\nreport: {REPORT_PATH}")
