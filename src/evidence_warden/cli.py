"""The `warden` command line. Commands arrive milestone by milestone."""

from pathlib import Path
from typing import Annotated

import httpx
import typer
from sqlalchemy import Engine

from evidence_warden import llm
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.session import get_engine, require_schema, upgrade
from evidence_warden.doctor import run_doctor
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.pipeline import index_repository
from evidence_warden.index.search import SearchError
from evidence_warden.index.search import search as run_search
from evidence_warden.index.store import DbEmbeddingStore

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
