"""The `warden` command line. Commands arrive milestone by milestone."""

import io
import sys
import uuid
from collections.abc import Sequence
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
from evidence_warden.agents.context import RepoView, SearchFn, SearchHit, load_repo_view
from evidence_warden.agents.pipeline import WriteReport, write_repository
from evidence_warden.agents.schemas import AlteredClaim
from evidence_warden.agents.store import DbVerifyStore, DbWriteStore, record_run
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.agents.verifier import (
    VerifyClaim,
    VerifyError,
    VerifyReport,
    verify_repository,
)
from evidence_warden.calibration.alter import Alterer
from evidence_warden.calibration.dataset import (
    ALTERED,
    DEFAULT_SEED,
    LABELS_PATH,
    PER_REPO,
    SET_PATH,
    CalibrationError,
    Item,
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
    run_calibration,
    saved_run,
    stored_labels,
    write_verdicts,
)
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.models import Page, Repo
from evidence_warden.db.session import get_engine, require_schema, upgrade
from evidence_warden.doctor import run_doctor
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.pipeline import index_repository
from evidence_warden.index.search import SearchError
from evidence_warden.index.search import search as run_search
from evidence_warden.index.store import DbEmbeddingStore
from evidence_warden.obs.costs import cost_report, to_eur
from evidence_warden.render import DEFAULT_OUT, load_pages, write_pages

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
    except SearchError as exc:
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


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def _search_fn(engine: Engine, repo: str, embedder: CachedEmbedder) -> SearchFn:
    def run(query: str, k: int) -> list[SearchHit]:
        result = run_search(
            engine,
            repo,
            query,
            embed_query=lambda q: embedder.embed_one(q, "query"),
            embed_model=embedder.model,
            k=k,
        )
        return [SearchHit(h.path, h.start_line, h.end_line, h.kind) for h in result.hits]

    return run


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
    except SearchError as exc:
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
            search=_search_fn(engine, view.name, embedder),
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
    except SearchError as exc:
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


calibration_app = typer.Typer(
    help="Calibrate the verifier against the owner's labels (spec: docs/specs/m3-verify.md).",
    no_args_is_help=True,
)
app.add_typer(calibration_app, name="calibration")


def _views_for(engine: Engine, items: Sequence[Item]) -> dict[str, RepoView]:
    views: dict[str, RepoView] = {}
    for item in items:
        if item.repo not in views:
            views[item.repo] = load_repo_view(engine, item.repo)
        if views[item.repo].commit != item.commit:
            raise CalibrationError(
                f"{item.id} is from {item.repo} @ {item.commit[:12]}, but the index has "
                f"{views[item.repo].commit[:12]}"
            )
    return views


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
) -> None:
    """Sample the claims the owner will label, and make some of them false in one detail."""
    settings = get_settings()
    engine = get_engine(settings)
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
    except (SearchError, CalibrationError) as exc:
        typer.echo(f"build failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    write_items(SET_PATH, items)
    cost = sum(r.cost_usd for r in records)
    typer.echo(
        f"{len(items)} items from {len(sources)} repositories (seed {seed}) in {SET_PATH}; "
        f"altering cost ${cost:.4f} in {len(records)} calls"
    )


@calibration_app.command("label")
def calibration_label() -> None:
    """Label the calibration set, one claim at a time; resumes where you stopped."""
    engine = get_engine(get_settings())
    try:
        require_schema(engine)
        items = read_items(SET_PATH)
        views = _views_for(engine, items)
    except (SearchError, CalibrationError) as exc:
        typer.echo(f"label failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if isinstance(sys.stdout, io.TextIOWrapper):
        # Code and claims may hold characters a Windows code page cannot show: replace them
        # rather than crash in the middle of a labelling session.
        sys.stdout.reconfigure(errors="replace")
    labeller = Labeller(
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


@calibration_app.command("run")
def calibration_run(
    alias: Annotated[
        VerifierAlias, typer.Option("--alias", help="Model alias that labels the claims")
    ] = VerifierAlias.VERIFIER,
    effort: Annotated[Effort, typer.Option("--effort", help="Reasoning effort")] = Effort.MEDIUM,
    concurrency: Annotated[
        int, typer.Option("--concurrency", min=1, max=8, help="Batches checked at the same time")
    ] = 4,
) -> None:
    """Verify the calibration set and compare with the owner's labels (kappa, confusion)."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        items = read_items(SET_PATH)
        labels = read_labels(LABELS_PATH)
        views = _views_for(engine, items)
    except (SearchError, CalibrationError) as exc:
        typer.echo(f"calibration failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if alias is VerifierAlias.CHEAP:
        typer.echo(FAMILY_WARNING, err=True)
    if not labels:
        typer.echo(f"warning: {LABELS_PATH} has no labels yet; the report will be empty", err=True)
    job_id = uuid.uuid4().hex

    def sink(repo: str, record: RunRecord) -> None:
        record_run(engine, job_id, views[repo].repo_id, record)

    choice = ModelChoice(alias.value, llm.alias_model(alias.value, settings=settings), effort.value)
    run = run_calibration(items, views, choice=choice, sink=sink, concurrency=concurrency)
    report = CalibrationReport(run, items, labels, stored_labels(engine, items))
    write_verdicts(CALIBRATION_LABELS_DIR / f"{alias.value}-{effort.value}.jsonl", run)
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
) -> None:
    """Rebuild the report from a run's saved labels, with no model call."""
    settings = get_settings()
    engine = get_engine(settings)
    path = CALIBRATION_LABELS_DIR / f"{alias.value}-{effort.value}.jsonl"
    try:
        require_schema(engine)
        items = read_items(SET_PATH)
        labels = read_labels(LABELS_PATH)
        run = saved_run(engine, items, path, alias.value, effort.value)
    except (SearchError, CalibrationError) as exc:
        typer.echo(f"report failed: {exc}", err=True)
        raise typer.Exit(code=1) from None
    report = CalibrationReport(run, items, labels, stored_labels(engine, items))
    _write_report(report, f"report from {path}", settings)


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
    except SearchError as exc:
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
    """What writing and verifying a repository cost, per job, in USD and EUR."""
    settings = get_settings()
    engine = get_engine(settings)
    try:
        require_schema(engine)
        report = cost_report(engine, repo)
    except SearchError as exc:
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
    typer.echo("  live: pages still published (write) or labels still shown (verify)")

    def money(usd: float) -> str:
        return f"${usd:.4f} (EUR {to_eur(usd, rate):.4f})"

    typer.echo(
        f"  published pages: {money(report.live_write_usd)}; "
        f"current labels: {money(report.live_verify_usd)}; all jobs: {money(report.total_usd)}"
    )
