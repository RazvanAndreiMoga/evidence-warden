"""What the CLI modules share."""

import io
import sys
from collections.abc import Iterable
from enum import StrEnum

from sqlalchemy import Engine

from evidence_warden.agents.ask import DEFAULT_EFFORT
from evidence_warden.agents.context import RepoView, load_repo_view
from evidence_warden.index.search import SearchError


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


def printable_stdout() -> None:
    """Code and model text may hold characters a Windows code page cannot show: replace them
    rather than crash in the middle of a command."""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")
