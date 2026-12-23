"""The shared tools wired to the database (spec: docs/specs/m4-ask-mcp.md, scope 1).

The repository view (files, symbols, graph) is loaded once; pages and claims are read again on
every call, so a new `warden verify` shows up without a restart. The embedder is only needed by
`search_code`, so it is made on first use: the other tools work without the LiteLLM proxy, and
the MCP server starts without importing LiteLLM.
"""

import threading
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from sqlalchemy import Engine

from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.config import Settings
from evidence_warden.index.search import Hit
from evidence_warden.index.search import search as run_search
from evidence_warden.render import RenderPage, load_pages
from evidence_warden.tools.repo import RepoTools

if TYPE_CHECKING:
    from evidence_warden.index.embed import CachedEmbedder

EmbedderFn = Callable[[], "CachedEmbedder"]


def db_embedder(engine: Engine, settings: Settings) -> "CachedEmbedder":
    """The `embed` alias through the proxy, cached in the database (imports LiteLLM)."""
    import litellm

    from evidence_warden import llm
    from evidence_warden.index.embed import CachedEmbedder
    from evidence_warden.index.store import DbEmbeddingStore

    litellm.suppress_debug_info = True
    return CachedEmbedder(
        lambda texts, input_type: llm.embed(texts, input_type=input_type, settings=settings),
        llm.alias_model(llm.Alias.EMBED, settings=settings),
        DbEmbeddingStore(engine),
    )


def once[T](factory: Callable[[], T]) -> Callable[[], T]:
    """`factory`, called on first use only (thread-safe)."""
    lock = threading.Lock()
    made: list[T] = []

    def get() -> T:
        with lock:
            if not made:
                made.append(factory())
            return made[0]

    return get


def load_repo_tools(engine: Engine, spec: str, embedder: EmbedderFn) -> RepoTools:
    """The tools for the most recently indexed commit of `spec` (SearchError if not indexed)."""
    return repo_tools(engine, load_repo_view(engine, spec), embedder)


def repo_tools(engine: Engine, view: RepoView, embedder: EmbedderFn) -> RepoTools:
    """The tools for a loaded repository view."""

    def search(query: str, k: int) -> Sequence[Hit]:
        cached = embedder()
        return run_search(
            engine,
            view.name,
            query,
            embed_query=lambda q: cached.embed_one(q, "query"),
            embed_model=cached.model,
            k=k,
        ).hits

    def pages() -> Sequence[RenderPage]:
        return load_pages(engine, view.name)[1]

    return RepoTools(view, search=search, pages=pages)
