"""The API of the live site (spec: docs/specs/m7-ui-deploy.md, scope 4).

The app of `api/app.py` behind the limits of `guard/limits.py`. CloudFront is the only caller it
accepts: it adds a secret header to every request, and tells the visitor's address in a header
that the visitor can't set. Nothing here stores or logs a question, an answer or an address.

Start: `python -m evidence_warden.api.live`.
"""

import hmac
import json
import logging
import os
import threading
import uuid
from collections.abc import Callable, Mapping
from typing import Any

import uvicorn
from fastapi import Request
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import Engine, create_engine
from starlette.concurrency import run_in_threadpool
from starlette.types import ASGIApp, Receive, Scope, Send

from evidence_warden import llm
from evidence_warden.agents.ask import DEFAULT_EFFORT, Asker, AskResult
from evidence_warden.agents.structured import ModelChoice, RunRecord
from evidence_warden.api.app import PreparedAsk, create_app, limit_response
from evidence_warden.config import Settings, get_settings
from evidence_warden.db.session import require_schema, sqlalchemy_url
from evidence_warden.guard.limits import MAX_COST_USD, Caps, DbLimits, LimitError
from evidence_warden.index.embed import CachedEmbedder, MemoryStore
from evidence_warden.index.search import SearchError
from evidence_warden.mcp_server.server import DbToolRegistry, ToolRegistry, build_server

log = logging.getLogger(__name__)

ORIGIN_HEADER = "x-origin-key"
VIEWER_HEADER = "cloudfront-viewer-address"
HEALTH = "/api/health"
PORT = 8080

SECRETS = ("DATABASE_URL", "ANTHROPIC_API_KEY", "VOYAGE_API_KEY", "ORIGIN_KEY")
"""Environment variables whose values are in SSM Parameter Store, under `SSM_PREFIX`."""

ASK_FAILED = "The model couldn't finish this answer. Try again in a moment."

MCP_SECURITY = TransportSecuritySettings(validate_host=False, allowed_origins=[])
"""The function URL decides the Host header, and only CloudFront gets as far as the app. No website
may call /mcp from a visitor's browser, so no Origin is allowed."""

AskerFactory = Callable[..., Asker]


def load_secrets(prefix: str, client: Any | None = None) -> None:
    """Put the secrets of the SSM path into this process's environment."""
    if client is None:
        import boto3

        client = boto3.client("ssm")
    names = {f"{prefix.rstrip('/')}/{variable}": variable for variable in SECRETS}
    reply = client.get_parameters(Names=list(names), WithDecryption=True)
    for parameter in reply["Parameters"]:
        os.environ[names[parameter["Name"]]] = parameter["Value"]
    if reply.get("InvalidParameters"):
        raise RuntimeError(f"missing in SSM: {', '.join(sorted(reply['InvalidParameters']))}")


class LiveAskService:
    """Questions of visitors: each one has money reserved before it starts."""

    def __init__(
        self,
        registry: ToolRegistry,
        limits: DbLimits,
        model_of: Callable[[str], str],
        make_asker: AskerFactory = Asker,
    ) -> None:
        self.registry = registry
        self.limits = limits
        self.model_of = model_of
        self.make_asker = make_asker

    def admit(self, request: Request) -> None:
        self.limits.admit("ask", request.headers.get(VIEWER_HEADER))

    def prepare(self, repo: str) -> PreparedAsk:
        tools = self.registry.tools(repo)
        ask_id = uuid.uuid4().hex
        alias = self.limits.reserve(ask_id, tools.view.name)
        runs: list[RunRecord] = []
        asker = self.make_asker(
            tools,
            ModelChoice(alias, self.model_of(alias), DEFAULT_EFFORT),
            runs.append,
            max_cost_usd=MAX_COST_USD[alias],
        )

        def save(result: AskResult) -> None:
            self.limits.settle(
                ask_id,
                cost_usd=result.cost_usd,
                model=result.model,
                status=result.checked.status,
                seconds=result.seconds,
            )

        def failed(message: str) -> str:
            # Only the kind of error: a provider's message may repeat the question.
            log.error("ask %s failed: %s", ask_id, message.partition(":")[0])
            self.limits.settle(
                ask_id,
                cost_usd=sum(r.cost_usd for r in runs),
                model=runs[-1].model if runs else None,
                status="error",
                seconds=sum(r.seconds for r in runs),
            )
            return ASK_FAILED

        return PreparedAsk(ask_id, asker, save, failed)

    def status(self, repo: str | None = None) -> dict[str, Any]:
        """Whether Ask is open. Also loads `repo`, so that its first question starts sooner."""
        body: dict[str, Any] = {"ask": "open", "model": None, "reason": None}
        body["repos"] = [r.name for r in self.registry.repos()]
        try:
            body["model"] = self.model_of(self.limits.next_alias())
        except LimitError as exc:
            body |= {"ask": "closed", "reason": exc.message}
        if repo is not None:
            try:
                self.registry.tools(repo)
            except SearchError:
                log.info("status asked for a repository that is not indexed")
        return body


async def _reply(send: Send, status: int, body: Mapping[str, str]) -> None:
    data = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(data))]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


class LiveGate:
    """Refuses whoever isn't CloudFront, and counts MCP requests, before the app sees them."""

    def __init__(self, app: ASGIApp, origin_key: str, limits: DbLimits) -> None:
        if not origin_key:
            raise ValueError("ORIGIN_KEY is empty: the API would accept anybody")
        self.app = app
        self.origin_key = origin_key.encode()
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == HEALTH:
            await self.app(scope, receive, send)
            return
        headers = {name.decode("latin-1").lower(): value for name, value in scope["headers"]}
        if not hmac.compare_digest(headers.get(ORIGIN_HEADER, b""), self.origin_key):
            await _reply(send, 403, {"detail": "Use the public address of the site."})
            return
        if scope["path"].startswith("/mcp"):
            viewer = headers.get(VIEWER_HEADER, b"").decode("latin-1")
            try:
                await run_in_threadpool(self.limits.admit, "mcp", viewer)
            except LimitError as exc:
                await limit_response(exc)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def live_engine(settings: Settings) -> Engine:
    """Few connections, checked before use: Lambda freezes the process between requests, and
    Neon's pooler doesn't keep prepared statements for a client. Errors never show parameters,
    which may be a visitor's words."""
    return create_engine(
        sqlalchemy_url(settings.database_url.get_secret_value()),
        pool_pre_ping=True,
        pool_size=4,
        max_overflow=4,
        hide_parameters=True,
        connect_args={"prepare_threshold": None, "connect_timeout": 15},
    )


def build(settings: Settings, engine: Engine) -> ASGIApp:
    """The whole live API. Builds the model gateway too, so that start-up takes that time."""
    if settings.model_mode != "sdk":
        raise RuntimeError("the live site runs LiteLLM in-process: set MODEL_MODE=sdk")
    key = settings.origin_key.get_secret_value()
    limits = DbLimits(engine, Caps(settings.day_cap_usd, settings.month_cap_usd), key.encode())
    llm.warm_up(settings)

    def model_of(alias: str) -> str:
        return llm.alias_model(alias, settings=settings)

    embedder = CachedEmbedder(
        lambda texts, input_type: llm.embed(texts, input_type=input_type, settings=settings),
        model_of(llm.Alias.EMBED),
        MemoryStore(),
    )
    registry = DbToolRegistry(engine, lambda: embedder)
    service = LiveAskService(registry, limits, model_of)
    app = create_app(
        service,
        build_server(registry),
        mcp_security=MCP_SECURITY,
        admit=service.admit,
        status=service.status,
    )
    threading.Thread(target=_wake_database, args=(engine,), daemon=True).start()
    return LiveGate(app, key, limits)


def _wake_database(engine: Engine) -> None:
    """During start-up. A database that is down shows up again on the first request."""
    try:
        require_schema(engine)
    except Exception as exc:
        log.error("database check: %s: %s", type(exc).__name__, str(exc).partition("\n")[0])


def main() -> None:
    import litellm

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    for name in ("LiteLLM", "LiteLLM Router"):
        # Its messages may repeat a request. Failures are logged here, by their kind.
        logging.getLogger(name).setLevel(logging.CRITICAL)
    litellm.suppress_debug_info = True
    prefix = os.environ.get("SSM_PREFIX", "")
    if prefix:
        load_secrets(prefix)
    settings = get_settings()
    app = build(settings, live_engine(settings))
    # In Lambda only the web adapter, in the same container, talks to this port. No access log: it
    # would hold every question, which is in the URL.
    host = os.environ.get("HOST", "127.0.0.1")
    uvicorn.run(app, host=host, port=PORT, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
