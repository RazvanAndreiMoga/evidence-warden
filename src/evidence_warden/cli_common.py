"""What the CLI modules share."""

import io
import sys
from collections.abc import Iterable
from enum import StrEnum

from sqlalchemy import Engine

from evidence_warden.agents.ask import DEFAULT_EFFORT
from evidence_warden.agents.context import RepoView, SearchFn, SearchHit, load_repo_view
from evidence_warden.index.embed import CachedEmbedder
from evidence_warden.index.search import SearchError
from evidence_warden.index.search import search as run_search


class Effort(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


ASK_EFFORT = Effort(DEFAULT_EFFORT)


def load_views(engine: Engine, pins: Iterable[tuple[str, str]]) -> dict[str, RepoView]:
    """The indexed repositories by name; SearchError unless each is indexed at its commit."""
    views: dict[str, RepoView] = {}
    for repo, commit in dict.fromkeys(pins):
        view = views.get(repo) or load_repo_view(engine, repo)
        if view.commit != commit:
            raise SearchError(
                f"{repo} is indexed at {view.commit[:12]}, but this needs {commit[:12]}: "
                f"run `warden index {repo}`"
            )
        views[repo] = view
    return views


def search_fn(engine: Engine, repo: str, embedder: CachedEmbedder) -> SearchFn:
    """The hybrid search as the context packs use it."""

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


def printable_stdout() -> None:
    """Code and model text may hold characters a Windows code page cannot show: replace them
    rather than crash in the middle of a command."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
