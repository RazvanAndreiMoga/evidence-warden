"""The HTTP API (spec: docs/specs/m4-ask-mcp.md, scope 7).

- `GET /api/health`
- `GET /api/ask?repo=…&q=…`: the Ask agent's events as server-sent events (`step`, `token`,
  `answer`, `error`). A `GET`, so a browser `EventSource` can call it (ADR-0002).
- `/mcp`: the MCP server over streamable HTTP, stateless with JSON responses.

The repository and the question are checked in dependencies, which FastAPI resolves before the
stream starts, so a bad request gets a plain 404 or 422 and costs nothing. The agent runs as a
lazy generator: when the client goes away, the stream is no longer read and the agent makes no
further model call. Rate limits and the spending cap are M7.
"""

import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Protocol

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.sse import EventSourceResponse, ServerSentEvent
from mcp.server.mcpserver import MCPServer

from evidence_warden import __version__
from evidence_warden.agents.ask import (
    EVENT_NAMES,
    MAX_QUESTION_CHARS,
    AnswerEvent,
    Asker,
    AskError,
    AskResult,
    check_question,
)
from evidence_warden.agents.store import DbAskStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.index.search import SearchError
from evidence_warden.mcp_server.server import DbToolRegistry


@dataclass(frozen=True)
class PreparedAsk:
    ask_id: str
    asker: Asker
    save: Callable[[AskResult], None]


class AskService(Protocol):
    def prepare(self, repo: str) -> PreparedAsk:
        """An agent for `repo` whose runs are recorded; raises SearchError if not indexed."""
        ...


class DbAskService:
    def __init__(self, registry: DbToolRegistry, choice: ModelChoice) -> None:
        self.registry = registry
        self.choice = choice
        self.store = DbAskStore(registry.engine)

    def prepare(self, repo: str) -> PreparedAsk:
        tools = self.registry.tools(repo)
        ask_id = uuid.uuid4().hex
        repo_id = tools.view.repo_id
        asker = Asker(tools, self.choice, lambda run: self.store.record_run(ask_id, repo_id, run))
        return PreparedAsk(ask_id, asker, lambda result: self.store.save_ask(result, "api"))


def create_app(
    service: AskService, mcp: MCPServer | None = None, *, host: str = "127.0.0.1"
) -> FastAPI:
    mcp_app = (
        mcp.streamable_http_app(stateless_http=True, json_response=True, host=host)
        if mcp is not None
        else None
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if mcp is None:
            yield
            return
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="EvidenceWarden", version=__version__, lifespan=lifespan)

    def prepared(repo: Annotated[str, Query(min_length=1, max_length=200)]) -> PreparedAsk:
        try:
            return service.prepare(repo)
        except SearchError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None

    def question(
        q: Annotated[str, Query(min_length=1, max_length=MAX_QUESTION_CHARS)],
    ) -> str:
        try:
            return check_question(q)
        except AskError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/ask", response_class=EventSourceResponse)
    def ask(
        text: Annotated[str, Depends(question)],
        job: Annotated[PreparedAsk, Depends(prepared)],
    ) -> Iterator[ServerSentEvent]:
        for event in job.asker.run(text, ask_id=job.ask_id):
            if isinstance(event, AnswerEvent):
                job.save(event.result)
            yield ServerSentEvent(event=EVENT_NAMES[type(event)], data=event.data())

    if mcp_app is not None:
        # Last, so the API routes match first; the MCP app serves /mcp.
        app.mount("/", mcp_app)
    return app
