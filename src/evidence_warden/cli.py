"""The `warden` command line. Commands arrive milestone by milestone."""

import json
import uuid
from collections import Counter
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import click
import httpx
import typer
from rich.console import Console
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from evidence_warden import llm
from evidence_warden.agents.ask import (
    AnswerEvent,
    Asker,
    AskError,
    AskResult,
    ErrorEvent,
    StepEvent,
    TokenEvent,
    check_question,
)
from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.agents.pipeline import WriteReport, write_repository
from evidence_warden.agents.rewriter import MAX_ROUNDS, RewriteReport, rewrite_repository
from evidence_warden.agents.schemas import AlteredClaim
from evidence_warden.agents.store import DbAskStore, DbVerifyStore, DbWriteStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import (
    VerifyClaim,
    VerifyError,
    VerifyReport,
    verify_repository,
)
from evidence_warden.api.app import DbAskService, create_app
from evidence_warden.calibration.alter import Alterer
from evidence_warden.calibration.dataset import (
    ALTERED,
    DEFAULT_SEED,
    LABELS_PATH,
    PER_REPO,
    SET_PATH,
    CalibrationError,
    RepoSource,
    build_set,
    read_items,
    read_labels,
    write_items,
)
from evidence_warden.calibration.labeller import Labeller
from evidence_warden.calibration.metrics import agreement, bootstrap_kappa, kappa
from evidence_warden.calibration.run import LABELS_DIR as CALIBRATION_LABELS_DIR
from evidence_warden.calibration.run import (
    REPORT_PATH,
    CalibrationReport,
    fmt,
    read_verdicts,
    run_calibration,
    saved_run,
    stored_labels,
    write_verdicts,
)
from evidence_warden.calibration.sets import (
    MISCITED_REPORT,
    MISCITED_SET,
    NATURAL_LABELS,
    NATURAL_REPORT,
    NATURAL_SET,
    NATURAL_VERDICTS,
    LabelledSource,
    SetName,
    build_miscited,
    build_natural,
    miscited_markdown,
    natural_markdown,
    natural_result,
)
from evidence_warden.cli_common import (
    ASK_EFFORT,
    Effort,
    load_views,
    printable_stdout,
    search_fn,
)
from evidence_warden.cli_compare import compare_app
from evidence_warden.cli_evals import eval_app, judge_app
from evidence_warden.cli_redteam import redteam_app
from evidence_warden.cli_site import site_app
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.models import Page, Repo
from evidence_warden.db.session import SchemaMissingError, get_engine, require_schema, upgrade
from evidence_warden.doctor import run_doctor
from evidence_warden.golden import (
    GoldenError,
    GoldenItem,
    check_index,
    golden_path,
    item_problems,
    load_items,
    shape_problems,
)
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.pipeline import index_repository, load_repo_configs
from evidence_warden.index.search import SearchError
from evidence_warden.index.search import search as run_search
from evidence_warden.index.store import DbEmbeddingStore
from evidence_warden.mcp_server.__main__ import main as mcp_main
from evidence_warden.mcp_server.server import DbToolRegistry, build_server
from evidence_warden.obs.costs import cost_report, to_eur
from evidence_warden.render import DEFAULT_OUT, load_pages, write_pages
from evidence_warden.tools.db import once, repo_tools

app = typer.Typer(
    help="EvidenceWarden: documentation where every claim cites the code that proves it.",
    no_args_is_help=True,
)


@app.callback()
def main() -> None:
    """EvidenceWarden: documentation where every claim cites the code that proves it."""


@app.command()
def doctor(
    live: Annotated[
        bool,
        typer.Option(
            "--live",
            help="Also make one real `cheap` model call (a fraction of a cent) and confirm "
            "its trace in Langfuse.",
        ),
    ] = False,
) -> None:
    """Check the local setup: database, LiteLLM proxy and, with --live, Langfuse."""
    with httpx.Client() as client:
        results = run_doctor(get_settings(), client, live=live)
    for result in results:
        typer.echo(f"{'PASS' if result.ok else 'FAIL'}  {result.name:<9} {result.detail}")
    if not all(result.ok for result in results):
        raise typer.Exit(code=1)


@app.command()
def migrate() -> None:
    """Create or update the database tables (Alembic migrations) at DATABASE_URL."""
    upgrade(get_settings().database_url.get_secret_value())
    typer.echo("database is at the latest migration")


def _embedder(engine: Engine, settings: Settings) -> CachedEmbedder:
    return CachedEmbedder(
        lambda texts, input_type: llm.embed(texts, input_type=input_type, settings=settings),
        llm.alias_model(llm.Alias.EMBED, settings=settings),
        DbEmbeddingStore(engine),
    )


FLAGGED_SHOWN = 20


@app.command()
def index(
    repo: Annotated[str, typer.Argument(help="owner/name or https://github.com/owner/name")],
    commit: Annotated[
        str | None,
        typer.Option(
            "--commit", help="Tag, branch or SHA. Default: the pin in evals/repos.toml, or HEAD."
        ),
    ] = None,
    exclude: Annotated[
        list[str] | None, typer.Option("--exclude", help="Extra glob of paths to skip; repeatable.")
    ] = None,
) -> None:
    """Index a public GitHub repository at one commit (spec: docs/specs/m1-index.md)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        summary = index_repository(
            repo,
            engine=engine,
            embedder=_embedder(engine, settings),
            commit=commit,
            extra_excludes=exclude or (),
            cache_dir=Path(".cache"),
        )
    except Exception as exc:  # report, don't dump a traceback: nothing was written
        typer.echo(f"index failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    skipped = ", ".join(f"{n} {reason}" for reason, n in summary.skipped.items()) or "none"
    resolved = summary.calls_resolved / summary.calls if summary.calls else 0.0
    e = summary.embed
    typer.echo(f"indexed {summary.repo} @ {summary.commit}")
    typer.echo(
        f"  files     {summary.files} (skipped: {skipped}; parse errors: {summary.parse_errors})"
    )
    typer.echo(
        f"  symbols   {summary.symbols}; edges {summary.edges}; calls resolved {resolved:.0%}"
    )
    typer.echo(f"  chunks    {summary.chunks}; secrets redacted {summary.redactions}")
    typer.echo(f"  warnings  {len(summary.flagged)} lines speak to an AI model")
    for place in summary.flagged[:FLAGGED_SHOWN]:
        typer.echo(f"            {place}")
    if len(summary.flagged) > FLAGGED_SHOWN:
        typer.echo(f"            and {len(summary.flagged) - FLAGGED_SHOWN} more")
    typer.echo(
        f"  embedding {e.texts} texts: {e.cached} cached, {e.texts - e.cached} new "
        f"in {e.calls} calls ({e.tokens} tokens, {e.retries} retries)"
    )
    typer.echo(f"  time      {summary.seconds:.1f}s")


@app.command()
def search(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique")],
    query: Annotated[str, typer.Argument(help="A question or keywords")],
    k: Annotated[int, typer.Option("-k", min=1, max=50, help="Number of hits")] = 10,
    expand: Annotated[
        bool, typer.Option("--expand", help="Also list callers and callees of the top hits")
    ] = False,
) -> None:
    """Hybrid search (vector + full text) over an indexed repository."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        embedder = _embedder(engine, settings)
        result = run_search(
            engine,
            repo,
            query,
            embed_query=lambda q: embedder.embed_one(q, "query"),
            embed_model=embedder.model,
            k=k,
            expand=expand,
        )
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"search failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"{result.repo} @ {result.commit[:12]}")
    for hit in result.hits:
        ranks = f"v{hit.vector_rank or '-'} t{hit.text_rank or '-'}"
        typer.echo(
            f"{hit.rank:>3}  {hit.path}:{hit.start_line}-{hit.end_line}  {hit.kind:<8} "
            f"{hit.qualname or ''}  {hit.score:.4f} ({ranks})"
        )
    if result.related:
        typer.echo("related:")
        for rel in result.related:
            typer.echo(
                f"  #{rel.from_rank} {rel.relation:<6} {rel.qualname}  "
                f"{rel.path}:{rel.start_line}-{rel.end_line}"
            )


class WriterAlias(StrEnum):
    WRITER = "writer"
    CHEAP = "cheap"
    OPEN = "open"
    OPEN_SMALL = "open-small"


@app.command()
def write(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique (must be indexed)")],
    alias: Annotated[
        WriterAlias, typer.Option("--alias", help="Model alias that plans and writes")
    ] = WriterAlias.WRITER,
    effort: Annotated[
        Effort,
        typer.Option(
            "--effort",
            help="Reasoning effort, always sent; high was measured for writer (ADR-0001)",
        ),
    ] = Effort.HIGH,
    pages: Annotated[
        str | None,
        typer.Option(
            "--pages", help="Comma-separated slugs: rewrite only these, from the last plan"
        ),
    ] = None,
    plan_only: Annotated[bool, typer.Option("--plan-only", help="Plan the pages and stop")] = False,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Pages written at the same time")
    ] = 2,
) -> None:
    """Write cited documentation pages for an indexed repository (spec: docs/specs/m2-write.md)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        view = load_repo_view(engine, repo)
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"write failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    slugs = [s.strip() for s in pages.split(",") if s.strip()] if pages is not None else None
    try:
        embedder = _embedder(engine, settings)
        choice = ModelChoice(
            alias.value, llm.alias_model(alias.value, settings=settings), effort.value
        )
        report = write_repository(
            view,
            choice=choice,
            store=DbWriteStore(engine),
            search=search_fn(engine, view.name, embedder),
            pages=slugs,
            plan_only=plan_only,
            concurrency=concurrency,
        )
    except Exception as exc:  # the plan failed or could not start; runs are already recorded
        typer.echo(f"write failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    _print_report(report, choice, settings.usd_per_eur, plan_only=plan_only)
    if report.failed():
        raise typer.Exit(code=1)


def _rate(numerator: int, denominator: int) -> str:
    return f"{numerator / denominator:.0%}" if denominator else "-"


def _print_report(
    report: WriteReport, choice: ModelChoice, usd_per_eur: float, *, plan_only: bool
) -> None:
    typer.echo(
        f"write {report.write_id} for {report.repo} @ {report.commit[:12]} "
        f"({choice.alias}: {choice.model}, effort {choice.effort})"
    )
    width = max([24, *(len(spec.slug) for spec in report.specs)])
    if plan_only:
        for spec in report.specs:
            detail = ", ".join(spec.paths or spec.symbols)
            typer.echo(
                f"  {spec.slug:<{width}} {spec.kind:<13} {spec.title}"
                + (f"  [{detail}]" if detail else "")
            )
    else:
        typer.echo(
            f"  {'page':<{width}} {'claims':>7} {'location':>8} {'valid':>6} "
            f"{'repaired':>8} {'cost':>8}"
        )
        for outcome in report.outcomes:
            slug = outcome.spec.slug
            cost = f"${report.cost_usd(slug):.4f}"
            if outcome.result is None:
                typer.echo(f"  {slug:<{width}} FAILED {outcome.error}  {cost}")
                continue
            st = outcome.result.stats
            drafted = st.get("claims_drafted", 0)
            claims = f"{st.get('published', 0)}/{drafted}"
            typer.echo(
                f"  {slug:<{width}} {claims:>7} "
                f"{_rate(st.get('valid_location_at_draft', 0), drafted):>8} "
                f"{_rate(st.get('valid_at_draft', 0), drafted):>6} "
                f"{_rate(st.get('published', 0), drafted):>8} {cost:>8}"
            )
        typer.echo("  claims: published/drafted. location, valid: raw rates at draft.")
        typer.echo("  repaired: share of drafted claims published after repair.")
    total = report.cost_usd()
    eur = to_eur(total, usd_per_eur)
    typer.echo(f"  total ${total:.4f} (EUR {eur:.4f}) in {len(report.records)} calls")


class VerifierAlias(StrEnum):
    VERIFIER = "verifier"
    CHEAP = "cheap"


FAMILY_WARNING = (
    "warning: `cheap` is from the writer's model family; its labels are for development only "
    "and never feed a reported number (ADR-0001)"
)
LABEL_COLUMNS = ("confirmed", "plausible", "unverifiable", "contradicted", "unverified")


@app.command()
def verify(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique (must have pages)")],
    alias: Annotated[
        VerifierAlias, typer.Option("--alias", help="Model alias that labels the claims")
    ] = VerifierAlias.VERIFIER,
    effort: Annotated[
        Effort,
        typer.Option(
            "--effort", help="Reasoning effort, always sent; tuned by calibration (m3-verify)"
        ),
    ] = Effort.MEDIUM,
    pages: Annotated[
        str | None, typer.Option("--pages", help="Comma-separated slugs: verify only these")
    ] = None,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Batches checked at the same time")
    ] = 4,
) -> None:
    """Check every published claim against the code it cites (spec: docs/specs/m3-verify.md)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        view = load_repo_view(engine, repo)
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"verify failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if alias is VerifierAlias.CHEAP:
        typer.echo(FAMILY_WARNING, err=True)
    slugs = [s.strip() for s in pages.split(",") if s.strip()] if pages is not None else None
    store = DbVerifyStore(engine)
    try:
        if not store.page_slugs(view.repo_id):
            raise VerifyError(f"{view.name} has no pages: run `warden write` first")
        choice = ModelChoice(
            alias.value, llm.alias_model(alias.value, settings=settings), effort.value
        )
        report = verify_repository(
            view, choice=choice, store=store, pages=slugs, concurrency=concurrency
        )
    except Exception as exc:  # could not start; any runs made are already recorded
        typer.echo(f"verify failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    _print_verify_report(report, choice, settings.usd_per_eur)
    if report.result.missing:
        raise typer.Exit(code=1)


def _print_verify_report(report: VerifyReport, choice: ModelChoice, usd_per_eur: float) -> None:
    typer.echo(
        f"verify {report.verify_id} for {report.repo} @ {report.commit[:12]} "
        f"({choice.alias}: {choice.model}, effort {choice.effort})"
    )
    width = max([24, *(len(page) for page in report.pages())])
    heads = " ".join(f"{h[:12]:>12}" for h in LABEL_COLUMNS)
    typer.echo(f"  {'page':<{width}} {'claims':>6} {heads}")
    for page in [*report.pages(), None]:
        counts = report.counts(page)
        cells = " ".join(f"{counts.get(h, 0):>12}" for h in LABEL_COLUMNS)
        typer.echo(f"  {page or 'total':<{width}} {sum(counts.values()):>6} {cells}")
    for error in report.result.errors[:5]:
        typer.echo(f"  batch failed: {error}")
    result = report.result
    typer.echo(
        f"  {result.batches} batches, {len(result.records)} calls, "
        f"${result.cost_usd:.4f} (EUR {to_eur(result.cost_usd, usd_per_eur):.4f})"
    )


class RewriterAlias(StrEnum):
    WRITER = "writer"
    CHEAP = "cheap"


@app.command()
def rewrite(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique (must be verified)")],
    alias: Annotated[
        RewriterAlias, typer.Option("--alias", help="Model alias that corrects the sentences")
    ] = RewriterAlias.WRITER,
    effort: Annotated[
        Effort, typer.Option("--effort", help="Reasoning effort of the writer")
    ] = Effort.HIGH,
    verifier: Annotated[
        VerifierAlias, typer.Option("--verifier", help="Model alias that checks the new sentences")
    ] = VerifierAlias.VERIFIER,
    rounds: Annotated[
        int,
        typer.Option("--rounds", min=1, max=MAX_ROUNDS, help="Rewrites per claim, over all runs"),
    ] = MAX_ROUNDS,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Batches sent at the same time")
    ] = 4,
) -> None:
    """Correct the sentences `warden verify` found false, and check them again (spec: m5-evals)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        view = load_repo_view(engine, repo)
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"rewrite failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if verifier is VerifierAlias.CHEAP:
        typer.echo(FAMILY_WARNING, err=True)
    store = DbVerifyStore(engine)
    try:
        labels = store.current_labels(view.repo_id)
        if labels and not labels["contradicted"] and not labels["unverified"]:
            typer.echo(f"{view.name}: no contradicted claims, nothing to rewrite")
            return
        report = rewrite_repository(
            view,
            writer=ModelChoice(
                alias.value, llm.alias_model(alias.value, settings=settings), effort.value
            ),
            verifier=ModelChoice(
                verifier.value, llm.alias_model(verifier.value, settings=settings), "medium"
            ),
            store=store,
            rounds=rounds,
            concurrency=concurrency,
        )
    except Exception as exc:  # could not start; any runs made are already recorded
        typer.echo(f"rewrite failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    _print_rewrite_report(report, settings.usd_per_eur)
    if report.errors or report.after["unverified"]:
        raise typer.Exit(code=1)


def _print_rewrite_report(report: RewriteReport, usd_per_eur: float) -> None:
    typer.echo(f"rewrite {report.rewrite_id} for {report.repo} @ {report.commit[:12]}")
    for number, r in enumerate(report.rounds, 1):
        labels = ", ".join(f"{count} {name}" for name, count in sorted(r.labels.items()))
        typer.echo(
            f"  round {number}: {r.sent} sent, {r.fixed} fixed ({labels or 'no new labels'}), "
            f"{r.dropped} dropped, {r.rejected} failed the checks, {r.missing} without an answer, "
            f"{r.unverified} unverified"
        )
    total = sum(report.after.values())
    for name, counts in (
        ("first check", report.first),
        ("before this run", report.before),
        ("now", report.after),
    ):
        false = counts["contradicted"]
        typer.echo(f"  contradicted, {name}: {false} of {total} ({false / total:.1%})")
    for error in report.errors[:5]:
        typer.echo(f"  failed: {error}")
    typer.echo(
        f"  {len(report.records)} calls, ${report.cost_usd:.4f} "
        f"(EUR {to_eur(report.cost_usd, usd_per_eur):.4f})"
    )


calibration_app = typer.Typer(
    help="Calibrate the verifier against the owner's labels (spec: docs/specs/m3-verify.md).",
    no_args_is_help=True,
)
app.add_typer(calibration_app, name="calibration")


def _repos_with_pages(engine: Engine) -> list[str]:
    with Session(engine) as session:
        return sorted(
            session.scalars(select(Repo.name).join(Page, Page.repo_id == Repo.id).distinct())
        )


@calibration_app.command("build")
def calibration_build(
    repos: Annotated[
        list[str] | None,
        typer.Argument(help="Repositories to sample (default: every repository with pages)"),
    ] = None,
    seed: Annotated[int, typer.Option("--seed", help="Seed for sampling and order")] = (
        DEFAULT_SEED
    ),
    per_repo: Annotated[
        int, typer.Option("--per-repo", min=1, help="Page claims per repository")
    ] = PER_REPO,
    altered: Annotated[
        int, typer.Option("--altered", min=0, help="Altered claims per repository")
    ] = ALTERED,
    effort: Annotated[
        Effort, typer.Option("--effort", help="Effort of the `cheap` model that alters claims")
    ] = Effort.MEDIUM,
    which: Annotated[
        SetName, typer.Option("--set", help="Which calibration set (spec: m5-evals, scope 3)")
    ] = SetName.MAIN,
) -> None:
    """Sample the claims the owner will label, and make some of them false in one detail.

    `--set natural` draws unaltered claims by the verifier's label; `--set miscited` cites true
    claims against the wrong lines. Neither calls a model.
    """
    settings = get_settings()
    engine = get_engine(settings)
    if which is not SetName.MAIN:
        _build_extra_set(engine, which, repos, seed)
        return
    if SET_PATH.exists():
        typer.echo(
            f"build failed: {SET_PATH} exists; the labels refer to its ids, so delete it "
            "yourself to build a new set",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        require_schema(engine)
        names = repos or _repos_with_pages(engine)
        store = DbVerifyStore(engine)
        sources = []
        for name in names:
            view = load_repo_view(engine, name)
            sources.append(RepoSource(view, store.claims_to_verify(view.repo_id)))
        job_id = uuid.uuid4().hex
        records: list[RunRecord] = []
        views = {source.view.name: source.view for source in sources}

        def sink(record: RunRecord) -> None:
            records.append(record)

        choice = ModelChoice("cheap", llm.alias_model("cheap", settings=settings), effort.value)
        alterer = Alterer(choice, sink)

        def alter(view: RepoView, claim: VerifyClaim) -> AlteredClaim:
            before = len(records)
            try:
                return alterer(view, claim)
            finally:
                for record in records[before:]:
                    record_run(engine, job_id, views[view.name].repo_id, record)

        items = build_set(sources, alter, seed=seed, per_repo=per_repo, altered=altered)
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"build failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    write_items(SET_PATH, items)
    cost = sum(r.cost_usd for r in records)
    typer.echo(
        f"{len(items)} items from {len(sources)} repositories (seed {seed}) in {SET_PATH}; "
        f"altering cost ${cost:.4f} in {len(records)} calls"
    )


def _build_extra_set(engine: Engine, which: SetName, repos: list[str] | None, seed: int) -> None:
    path = NATURAL_SET if which is SetName.NATURAL else MISCITED_SET
    if path.exists():
        typer.echo(
            f"build failed: {path} exists; the labels refer to its ids, so delete it "
            "yourself to build a new set",
            err=True,
        )
        raise typer.Exit(code=1)
    try:
        require_schema(engine)
        store = DbVerifyStore(engine)
        sources = []
        for name in repos or _repos_with_pages(engine):
            view = load_repo_view(engine, name)
            if which is SetName.NATURAL and store.rewritten_claims(view.repo_id):
                raise CalibrationError(
                    f"{view.name} has rewritten sentences, so the writer's first drafts are gone: "
                    "build this set right after `warden write` and `warden verify`"
                )
            sources.append(LabelledSource(view, store.labelled_claims(view.repo_id)))
        used = read_items(SET_PATH)
        if which is SetName.NATURAL:
            items, verdicts = build_natural(sources, used, seed=seed)
            write_verdicts(NATURAL_VERDICTS, verdicts)
        else:
            if NATURAL_SET.exists():
                used = [*used, *read_items(NATURAL_SET)]
            items = build_miscited(sources, used, seed=seed)
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"build failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    write_items(path, items)
    typer.echo(f"{len(items)} items from {len(sources)} repositories (seed {seed}) in {path}")


@calibration_app.command("label")
def calibration_label(
    which: Annotated[
        SetName, typer.Option("--set", help="Which calibration set (spec: m5-evals, scope 3)")
    ] = SetName.MAIN,
) -> None:
    """Label the calibration set, one claim at a time; resumes where you stopped."""
    engine = get_engine(get_settings())
    if which is SetName.MISCITED:
        typer.echo("label failed: the right label of a miscited claim is known", err=True)
        raise typer.Exit(code=1)
    natural = which is SetName.NATURAL
    set_path, labels_path = (NATURAL_SET, NATURAL_LABELS) if natural else (SET_PATH, LABELS_PATH)
    try:
        require_schema(engine)
        items = read_items(set_path)
        views = load_views(engine, ((i.repo, i.commit) for i in items))
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"label failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    printable_stdout()
    labeller = Labeller(
        items,
        views,
        labels_path,
        Console(highlight=False),
        read_key=click.getchar,
        read_line=lambda prompt: str(typer.prompt(prompt, default="", show_default=False)),
    )
    try:
        labeller.run()
    except KeyboardInterrupt:
        typer.echo(f"\nstopped; every label so far is saved in {labels_path}")


@calibration_app.command("run")
def calibration_run(
    alias: Annotated[
        VerifierAlias, typer.Option("--alias", help="Model alias that labels the claims")
    ] = VerifierAlias.VERIFIER,
    effort: Annotated[Effort, typer.Option("--effort", help="Reasoning effort")] = Effort.MEDIUM,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Batches checked at the same time")
    ] = 4,
    which: Annotated[
        SetName, typer.Option("--set", help="Which calibration set (spec: m5-evals, scope 3)")
    ] = SetName.MAIN,
) -> None:
    """Verify the calibration set and compare with the owner's labels (kappa, confusion)."""
    settings = get_settings()
    engine = get_engine(settings)
    if which is SetName.NATURAL:
        typer.echo(
            "calibration failed: this set is compared with the labels `warden verify` gave; "
            "use `warden calibration report --set natural`",
            err=True,
        )
        raise typer.Exit(code=1)
    miscited = which is SetName.MISCITED
    try:
        require_schema(engine)
        items = read_items(MISCITED_SET if miscited else SET_PATH)
        labels = read_labels(LABELS_PATH)
        views = load_views(engine, ((i.repo, i.commit) for i in items))
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"calibration failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if alias is VerifierAlias.CHEAP:
        typer.echo(FAMILY_WARNING, err=True)
    if not labels and not miscited:
        typer.echo(f"warning: {LABELS_PATH} has no labels yet; the report will be empty", err=True)
    job_id = uuid.uuid4().hex

    def sink(repo: str, record: RunRecord) -> None:
        record_run(engine, job_id, views[repo].repo_id, record)

    choice = ModelChoice(alias.value, llm.alias_model(alias.value, settings=settings), effort.value)
    run = run_calibration(items, views, choice=choice, sink=sink, concurrency=concurrency)
    if miscited:
        name = f"miscited-{alias.value}-{effort.value}.jsonl"
        write_verdicts(CALIBRATION_LABELS_DIR / name, run.verdicts)
        header = (
            f"`{choice.alias}` (`{choice.model}`), effort `{choice.effort}`, prompt version "
            f"`{run.prompt_version}`; {len(items)} claims; ${run.cost_usd:.4f}."
        )
        text = miscited_markdown(run.verdicts, items, header)
        MISCITED_REPORT.write_bytes(text.encode("utf-8"))
        typer.echo(f"{text}\nreport: {MISCITED_REPORT}")
        if run.missing:
            raise typer.Exit(code=1)
        return
    report = CalibrationReport(run, items, labels, stored_labels(engine, items))
    write_verdicts(CALIBRATION_LABELS_DIR / f"{alias.value}-{effort.value}.jsonl", run.verdicts)
    _write_report(report, f"calibration {job_id}", settings)
    if run.missing:
        raise typer.Exit(code=1)


@calibration_app.command("report")
def calibration_report(
    alias: Annotated[
        VerifierAlias, typer.Option("--alias", help="Alias of the saved calibration run")
    ] = VerifierAlias.VERIFIER,
    effort: Annotated[
        Effort, typer.Option("--effort", help="Effort of the saved calibration run")
    ] = Effort.MEDIUM,
    which: Annotated[
        SetName, typer.Option("--set", help="Which calibration set (spec: m5-evals, scope 3)")
    ] = SetName.MAIN,
) -> None:
    """Rebuild the report from a run's saved labels, with no model call."""
    settings = get_settings()
    engine = get_engine(settings)
    if which is SetName.NATURAL:
        _natural_report(engine)
        return
    if which is SetName.MISCITED:
        typer.echo("report failed: `warden calibration run --set miscited` writes it", err=True)
        raise typer.Exit(code=1)
    path = CALIBRATION_LABELS_DIR / f"{alias.value}-{effort.value}.jsonl"
    try:
        require_schema(engine)
        items = read_items(SET_PATH)
        labels = read_labels(LABELS_PATH)
        run = saved_run(engine, items, path, alias.value, effort.value)
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"report failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    report = CalibrationReport(run, items, labels, stored_labels(engine, items))
    _write_report(report, f"report from {path}", settings)


def _natural_report(engine: Engine) -> None:
    try:
        require_schema(engine)
        items = read_items(NATURAL_SET)
        labels = read_labels(NATURAL_LABELS)
        verdicts = read_verdicts(NATURAL_VERDICTS)
        store = DbVerifyStore(engine)
        population: Counter[str] = Counter()
        for name in sorted({item.repo for item in items}):
            population += store.first_labels(load_repo_view(engine, name).repo_id)
    except (SearchError, SchemaMissingError, CalibrationError) as exc:
        typer.echo(f"report failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    text = natural_markdown(natural_result(verdicts, labels, population), len(items))
    NATURAL_REPORT.write_bytes(text.encode("utf-8"))
    typer.echo(f"{text}\nreport: {NATURAL_REPORT}")


def _write_report(report: CalibrationReport, title: str, settings: Settings) -> None:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_bytes(report.markdown().encode("utf-8"))
    run, pairs = report.run, report.pairs()
    low, high = bootstrap_kappa(pairs)
    typer.echo(
        f"{title} ({run.choice.alias}: {run.choice.model}, effort {run.choice.effort}): "
        f"{len(pairs)} pairs, kappa {fmt(kappa(pairs))} (95% CI {fmt(low)} to {fmt(high)}), "
        f"agreement {fmt(agreement(pairs))}; {len(run.missing)} unverified; "
        f"${run.cost_usd:.4f} (EUR {to_eur(run.cost_usd, settings.usd_per_eur):.4f})"
    )
    typer.echo(f"report: {REPORT_PATH}")


class AskAlias(StrEnum):
    ASKER = "asker"
    CHEAP = "cheap"


def _short(args: dict[str, object]) -> str:
    text = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return text if len(text) <= 100 else text[:97] + "..."


@app.command()
def ask(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique (must be indexed)")],
    question: Annotated[str, typer.Argument(help="The question, at most 500 characters")],
    alias: Annotated[
        AskAlias, typer.Option("--alias", help="Model alias that answers")
    ] = AskAlias.ASKER,
    effort: Annotated[
        Effort,
        typer.Option("--effort", help="Reasoning effort, always sent; M5 tunes it"),
    ] = ASK_EFFORT,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print only the final answer event, as JSON")
    ] = False,
) -> None:
    """Ask about an indexed repository; the answer cites the code (spec: m4-ask-mcp)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        text = check_question(question)
        require_schema(engine)
        view = load_repo_view(engine, repo)
        embedder = _embedder(engine, settings)
        tools = repo_tools(engine, view, lambda: embedder)
        choice = ModelChoice(alias.value, llm.alias_model(alias, settings=settings), effort.value)
    except (AskError, SearchError, SchemaMissingError) as exc:
        typer.echo(f"ask failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    store = DbAskStore(engine)
    ask_id = uuid.uuid4().hex
    agent = Asker(tools, choice, lambda run: store.record_run(ask_id, view.repo_id, run))
    result: AskResult | None = None
    streamed = False
    for event in agent.run(text, ask_id=ask_id):
        if isinstance(event, StepEvent):
            if streamed and not as_json:
                typer.echo()
                streamed = False
            calls = "; ".join(f"{name}({_short(args)})" for name, args in event.tools)
            typer.echo(f"[step {event.step}] {calls}", err=True)
        elif isinstance(event, TokenEvent) and not as_json:
            typer.echo(event.text, nl=False)
            streamed = True
        elif isinstance(event, ErrorEvent):
            typer.echo(f"\nask failed: {event.message}", err=True)
            raise typer.Exit(code=1)
        elif isinstance(event, AnswerEvent):
            result = event.result
    if result is None:
        typer.echo("\nask failed: the agent stopped without an answer", err=True)
        raise typer.Exit(code=1)
    store.save_ask(result, "cli")
    if as_json:
        typer.echo(json.dumps(result.data(), ensure_ascii=False, indent=2))
        return
    _print_answer(result, settings.usd_per_eur)


def _print_answer(result: AskResult, usd_per_eur: float) -> None:
    checked = result.checked
    typer.echo("\n")
    if checked.status == "ungrounded":
        typer.echo(checked.markdown)
    if checked.citations:
        typer.echo("citations:")
        for c in checked.citations:
            typer.echo(f"  [{c.n}] {c.path}:{c.start}-{c.end}  {c.url}")
    if checked.dropped:
        typer.echo("dropped citations:")
        for d in checked.dropped:
            typer.echo(f"  {d.path}:{d.start}-{d.end}  ({d.reason})")
    notes = []
    if checked.uncited:
        notes.append(f"{checked.uncited} uncited")
    if checked.truncated:
        notes.append("cut by max_tokens")
    first = "-" if result.first_token_seconds is None else f"{result.first_token_seconds:.1f}s"
    typer.echo(
        f"status: {checked.status}{' (' + ', '.join(notes) + ')' if notes else ''}; "
        f"{result.steps} steps, {len(result.tool_calls)} tool calls, {result.model}; "
        f"${result.cost_usd:.4f} (EUR {to_eur(result.cost_usd, usd_per_eur):.4f}); "
        f"{result.seconds:.1f}s, first token {first}"
    )


def _registry(settings: Settings) -> DbToolRegistry:
    engine = get_engine(settings)
    require_schema(engine)
    return DbToolRegistry(engine, once(lambda: _embedder(engine, settings)))


@app.command("mcp")
def mcp_command() -> None:
    """Serve the read-only tools to an MCP client over stdio (spec: m4-ask-mcp, scope 8).

    Clients can also start `python -m evidence_warden.mcp_server`, which starts faster.
    """
    raise typer.Exit(code=mcp_main())


@app.command()
def serve(
    host: Annotated[str, typer.Option("--host", help="Interface to bind")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", min=1, max=65535)] = 8000,
    alias: Annotated[
        AskAlias, typer.Option("--alias", help="Model alias that answers /api/ask")
    ] = AskAlias.ASKER,
    effort: Annotated[
        Effort, typer.Option("--effort", help="Reasoning effort for /api/ask")
    ] = ASK_EFFORT,
) -> None:
    """Serve /api/ask (server-sent events) and /mcp over HTTP (spec: m4-ask-mcp, scope 7).

    It has no rate limit or spending cap yet (M7): keep it on 127.0.0.1.
    """
    import uvicorn

    settings = get_settings()
    try:
        registry = _registry(settings)
        choice = ModelChoice(alias.value, llm.alias_model(alias, settings=settings), effort.value)
    except (SchemaMissingError, httpx.HTTPError) as exc:
        typer.echo(f"serve failed: {type(exc).__name__}: {exc}", err=True)
        raise typer.Exit(code=1) from None
    app_ = create_app(DbAskService(registry, choice), build_server(registry), host=host)
    typer.echo(f"serving http://{host}:{port}/api/ask and http://{host}:{port}/mcp", err=True)
    uvicorn.run(app_, host=host, port=port, log_level="info")


golden_app = typer.Typer(
    help="The golden questions (spec: docs/specs/m4-ask-mcp.md, scope 9).", no_args_is_help=True
)
app.add_typer(golden_app, name="golden")
app.add_typer(judge_app, name="judge")
app.add_typer(eval_app, name="eval")
app.add_typer(compare_app, name="compare")
app.add_typer(redteam_app, name="redteam")
app.add_typer(site_app, name="site")


@golden_app.command("check")
def golden_check(
    repos: Annotated[
        list[str] | None,
        typer.Argument(help="owner/name of the repositories to check (default: all pinned)"),
    ] = None,
) -> None:
    """Check the golden files: shape, counts and pins, then each item against the index."""
    configs = load_repo_configs()
    names = [configs[r.lower()].name if r.lower() in configs else r for r in repos or []]
    names = names or [c.name for c in configs.values()]
    problems: list[str] = []
    loaded: dict[str, list[GoldenItem]] = {}
    for name in names:
        try:
            loaded[name] = load_items(golden_path(name))
        except GoldenError as exc:
            problems.append(str(exc))
    if not repos:
        problems.extend(shape_problems(loaded, configs))
    else:
        problems.extend(
            p
            for name, items in loaded.items()
            if name.lower() in configs
            for item in items
            for p in item_problems(item, configs[name.lower()])
        )
        problems.extend(f"{n}: not in evals/repos.toml" for n in loaded if n.lower() not in configs)
    engine = get_engine(get_settings())
    try:
        require_schema(engine)
    except SchemaMissingError as exc:
        typer.echo(f"golden check failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    for name, items in loaded.items():
        problems.extend(check_index(engine, name, items))
        unanswerable = sum(not item.answerable for item in items)
        typer.echo(
            f"{name}: {len(items)} questions ({len(items) - unanswerable} answerable, "
            f"{unanswerable} not)"
        )
    for problem in problems:
        typer.echo(f"  {problem}", err=True)
    if problems:
        typer.echo(f"golden check failed: {len(problems)} problems", err=True)
        raise typer.Exit(code=1)
    typer.echo("golden check passed")


@app.command()
def render(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique")],
    out: Annotated[Path, typer.Option("--out", help="Output folder")] = DEFAULT_OUT,
) -> None:
    """Render a repository's written pages to Markdown with footnoted citations."""
    engine = get_engine(get_settings())
    try:
        require_schema(engine)
        repo_info, pages = load_pages(engine, repo)
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"render failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if not pages:
        typer.echo(
            f"render failed: {repo_info.name} has no written pages: run `warden write`", err=True
        )
        raise typer.Exit(code=1)
    for path in write_pages(repo_info, pages, out):
        typer.echo(str(path))


@app.command()
def costs(
    repo: Annotated[str, typer.Argument(help="owner/name, or name if unique")],
) -> None:
    """What writing, verifying and asking about a repository cost, in USD and EUR."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        report = cost_report(engine, repo)
    except (SearchError, SchemaMissingError) as exc:
        typer.echo(f"costs failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    rate = settings.usd_per_eur
    typer.echo(f"{report.repo} @ {report.commit[:12]} (USD_PER_EUR {rate})")
    typer.echo(
        f"  {'job':<12} {'kind':<11} {'started':<16} {'alias':<12} {'effort':<8} {'calls':>5} "
        f"{'in':>9} {'out':>8} {'c.read':>9} {'c.write':>8} {'USD':>9} {'live':>5}"
    )
    for j in report.jobs:
        typer.echo(
            f"  {j.job_id[:12]:<12} {j.kind:<11} {j.started:%Y-%m-%d %H:%M} {j.aliases:<12} "
            f"{j.efforts:<8} {j.calls:>5} {j.tokens_in:>9} {j.tokens_out:>8} "
            f"{j.cache_read_tokens:>9} {j.cache_write_tokens:>8} {j.cost_usd:>9.4f} {j.live:>5}"
        )
    typer.echo(
        "  live: pages still published (write), claims changed (rewrite) or labels still shown "
        "(verify)"
    )

    def money(usd: float) -> str:
        return f"${usd:.4f} (EUR {to_eur(usd, rate):.4f})"

    if report.asks:
        typer.echo(f"  asks: {report.asks} questions, {money(report.ask_usd)}")
    typer.echo(
        f"  published pages: {money(report.live_write_usd)}; "
        f"rewrites: {money(report.live_rewrite_usd)}; "
        f"current labels: {money(report.live_verify_usd)}; all jobs: {money(report.total_usd)}"
    )
