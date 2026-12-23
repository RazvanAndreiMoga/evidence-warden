"""The read-only MCP server (spec: docs/specs/m4-ask-mcp.md, scope 8).

It serves the shared tools of scope 1, plus `list_repos`, over the official MCP Python SDK. Every
tool takes `repo` and is annotated read-only. There is no `ask` tool: the client's own model does
the reasoning, so MCP never spends this project's model budget.
"""

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Annotated, Literal, Protocol

from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from evidence_warden import __version__
from evidence_warden.agents.context import load_repo_view
from evidence_warden.agents.prompts import load_prompt
from evidence_warden.db.models import Page, Repo
from evidence_warden.guard.fence import fence
from evidence_warden.index.search import SearchError, find_repo
from evidence_warden.tools.db import EmbedderFn, repo_tools
from evidence_warden.tools.repo import (
    CLAIMS_LIMIT,
    CLAIMS_MAX,
    SEARCH_K,
    SEARCH_MAX_K,
    RepoTools,
    ToolOutput,
)

NAME = "evidence-warden"
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)
TOOL_NAMES = (
    "list_repos",
    "search_code",
    "get_symbol",
    "callers",
    "callees",
    "read_lines",
    "get_claims",
    "list_pages",
)


@dataclass(frozen=True)
class RepoSummary:
    name: str
    commit: str
    indexed_at: str
    pages: int


class ToolRegistry(Protocol):
    def repos(self) -> Sequence[RepoSummary]: ...

    def tools(self, spec: str) -> RepoTools:
        """The tools for `spec`; raises SearchError when it is not indexed."""
        ...


class DbToolRegistry:
    """Repositories from the database; each one's view is loaded once, on first use."""

    def __init__(self, engine: Engine, embedder: EmbedderFn) -> None:
        self.engine = engine
        self.embedder = embedder
        self._tools: dict[tuple[str, str], RepoTools] = {}
        self._lock = threading.Lock()

    def repos(self) -> list[RepoSummary]:
        with Session(self.engine) as session:
            rows = session.execute(
                select(Repo.name, Repo.commit_sha, Repo.indexed_at, func.count(Page.id))
                .outerjoin(Page, Page.repo_id == Repo.id)
                .group_by(Repo.id)
                .order_by(Repo.name, Repo.indexed_at.desc())
            ).all()
        latest: dict[str, RepoSummary] = {}
        for name, commit, indexed_at, pages in rows:
            latest.setdefault(name, RepoSummary(name, commit, f"{indexed_at:%Y-%m-%d}", pages))
        return list(latest.values())

    def tools(self, spec: str) -> RepoTools:
        with Session(self.engine) as session:
            repo = find_repo(session, spec)
            key = (repo.name, repo.commit_sha)
        with self._lock:
            if key not in self._tools:
                view = load_repo_view(self.engine, key[0])
                self._tools[key] = repo_tools(self.engine, view, self.embedder)
            return self._tools[key]


def _result(output: ToolOutput) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=output.text)], is_error=output.error
    )


def build_server(registry: ToolRegistry) -> MCPServer:
    descriptions = load_prompt("tools")
    server = MCPServer(
        NAME,
        title="EvidenceWarden",
        instructions=descriptions.section("mcp_instructions"),
        version=__version__,
        log_level="WARNING",
    )

    def on(repo: str, use: Callable[[RepoTools], ToolOutput]) -> CallToolResult:
        try:
            tools = registry.tools(repo)
        except SearchError as exc:
            return _result(ToolOutput(f"error: {exc}; list_repos gives the names", error=True))
        return _result(use(tools))

    def list_repos() -> CallToolResult:
        repos = registry.repos()
        if not repos:
            return _result(ToolOutput("no repositories are indexed yet"))
        lines = [f"{len(repos)} indexed repositories:"]
        lines += [
            f"- {r.name} @ {r.commit[:12]} (indexed {r.indexed_at}; {r.pages} documentation pages)"
            for r in repos
        ]
        return _result(ToolOutput(fence("\n".join(lines), source="list_repos")))

    def search_code(
        repo: str, query: str, k: Annotated[int, Field(ge=1, le=SEARCH_MAX_K)] = SEARCH_K
    ) -> CallToolResult:
        return on(repo, lambda t: t.search_code(query, k))

    def get_symbol(repo: str, qualname: str) -> CallToolResult:
        return on(repo, lambda t: t.get_symbol(qualname))

    def callers(repo: str, qualname: str) -> CallToolResult:
        return on(repo, lambda t: t.callers(qualname))

    def callees(repo: str, qualname: str) -> CallToolResult:
        return on(repo, lambda t: t.callees(qualname))

    def read_lines(repo: str, path: str, start: int, end: int) -> CallToolResult:
        return on(repo, lambda t: t.read_lines(path, start, end))

    def get_claims(
        repo: str,
        path: str | None = None,
        symbol: str | None = None,
        status: Literal["confirmed", "plausible", "unverifiable", "unverified"] | None = None,
        page: str | None = None,
        limit: Annotated[int, Field(ge=1, le=CLAIMS_MAX)] = CLAIMS_LIMIT,
    ) -> CallToolResult:
        return on(repo, lambda t: t.get_claims(path, symbol, status, page, limit))

    def list_pages(repo: str) -> CallToolResult:
        return on(repo, lambda t: t.list_pages())

    for tool in (
        list_repos,
        search_code,
        get_symbol,
        callers,
        callees,
        read_lines,
        get_claims,
        list_pages,
    ):
        server.add_tool(
            tool,
            description=descriptions.section(tool.__name__),
            annotations=READ_ONLY,
            structured_output=False,
        )
    return server
