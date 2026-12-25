"""The HTTP API (spec: docs/specs/m4-ask-mcp.md, scope 7).

- `GET /api/health`
- `GET /api/ask?repo=…&q=…`: the Ask agent's events as server-sent events (`step`, `token`,
  `answer`, `error`). A `GET`, so a browser `EventSource` can call it (ADR-0002).
- `/mcp`: the MCP server over streamable HTTP, stateless with JSON responses.

The repository and the question are checked in dependencies, which FastAPI resolves before the
stream starts, so a bad request gets a plain 404 or 422 and costs nothing. The agent runs as a
lazy generator: when the client goes away, the stream is no longer read and the agent makes no
further model call. The live site adds its limits, its own origin check and `/api/status`
(api/live.py); `warden serve` runs without them, on 127.0.0.1.
"""

import logging
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Protocol

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.exc import SQLAlchemyError

from evidence_warden import __version__
from evidence_warden.agents.ask import (
    EVENT_NAMES,
    MAX_QUESTION_CHARS,
    AnswerEvent,
    Asker,
    AskError,
    AskResult,
    ErrorEvent,
    check_question,
)
from evidence_warden.agents.store import DbAskStore
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.guard.limits import LimitError
from evidence_warden.index.search import SearchError
from evidence_warden.mcp_server.server import DbToolRegistry

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedAsk:
    ask_id: str
    asker: Asker
    save: Callable[[AskResult], None]
    failed: Callable[[str], str] = lambda message: message
    """Called when the agent stops with an error; returns the message for the client."""


class AskService(Protocol):
    def prepare(self, repo: str) -> PreparedAsk:
        """An agent for `repo` whose runs are recorded; raises SearchError if not indexed, and
        LimitError when no money is left for a question."""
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


def limit_response(exc: LimitError) -> JSONResponse:
    return JSONResponse(
        {"detail": exc.message, "reason": exc.reason},
        status_code=429,
        headers={"Retry-After": str(exc.retry_after)},
    )


def create_app(
    service: AskService,
    mcp: MCPServer | None = None,
    *,
    host: str = "127.0.0.1",
    mcp_security: TransportSecuritySettings | None = None,
    admit: Callable[[Request], None] = lambda _: None,
    status: Callable[[str | None], dict[str, Any]] | None = None,
) -> FastAPI:
    """`admit` may refuse a visitor's question with LimitError; `status` serves /api/status."""
    mcp_app = (
        mcp.streamable_http_app(
            stateless_http=True, json_response=True, host=host, transport_security=mcp_security
        )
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

    @app.exception_handler(LimitError)
    def limited(_: Request, exc: LimitError) -> JSONResponse:
        return limit_response(exc)

    @app.exception_handler(SQLAlchemyError)
    def no_database(_: Request, exc: SQLAlchemyError) -> JSONResponse:
        log.error("database: %s", type(exc).__name__)
        return JSONResponse(
            {"detail": "The database can't be reached right now. Try again in a minute."},
            status_code=503,
            headers={"Retry-After": "60"},
        )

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

    def visitor(request: Request) -> None:
        admit(request)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    if status is not None:

        @app.get("/api/status")
        def site_status(
            repo: Annotated[str | None, Query(max_length=200)] = None,
        ) -> dict[str, Any]:
            return status(repo)

    # Checked in this order: the question, the visitor, then the repository and the money.
    @app.get("/api/ask", response_class=EventSourceResponse)
    def ask(
        text: Annotated[str, Depends(question)],
        _: Annotated[None, Depends(visitor)],
        job: Annotated[PreparedAsk, Depends(prepared)],
    ) -> Iterator[ServerSentEvent]:
        for event in job.asker.run(text, ask_id=job.ask_id):
            if isinstance(event, AnswerEvent):
                job.save(event.result)
            elif isinstance(event, ErrorEvent):
                event = ErrorEvent(job.failed(event.message))
            yield ServerSentEvent(event=EVENT_NAMES[type(event)], data=event.data())

    if mcp_app is not None:
        # Last, so the API routes match first; the MCP app serves /mcp.
        app.mount("/", mcp_app)
    return app
