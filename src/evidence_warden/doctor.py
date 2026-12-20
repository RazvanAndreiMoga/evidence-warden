"""`warden doctor`: checks that the local setup works (spec: docs/specs/m0-setup.md).

Each check returns a `CheckResult` instead of raising, so one broken service never hides the
state of the others.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import psycopg

from evidence_warden.config import Settings
from evidence_warden.llm import Alias, complete, new_trace_id

CompleteFn = Callable[..., Any]

_PING = [{"role": "user", "content": "Reply with the single word: pong"}]


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check."""

    name: str
    ok: bool
    detail: str


def check_database(settings: Settings) -> CheckResult:
    """Postgres is reachable at DATABASE_URL and offers the `vector` extension."""
    try:
        with psycopg.connect(settings.database_url.get_secret_value(), connect_timeout=5) as conn:
            server = conn.execute("SHOW server_version").fetchone()
            vector = conn.execute(
                "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
            ).fetchone()
    except psycopg.Error as exc:
        # psycopg error messages name the host and port, never the password.
        reason = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        return CheckResult("database", False, f"cannot connect: {reason}")
    if vector is None:
        return CheckResult("database", False, "connected, but the pgvector extension is missing")
    version = server[0] if server else "?"
    return CheckResult("database", True, f"Postgres {version}, pgvector {vector[0]} available")


def check_proxy(settings: Settings, client: httpx.Client) -> CheckResult:
    """The LiteLLM proxy answers and serves every model alias."""
    url = f"{settings.litellm_proxy_url.rstrip('/')}/v1/models"
    headers = {"Authorization": f"Bearer {settings.litellm_master_key.get_secret_value()}"}
    try:
        response = client.get(url, headers=headers, timeout=10)
    except httpx.HTTPError as exc:
        return CheckResult("proxy", False, f"cannot reach {url}: {type(exc).__name__}")
    if response.status_code in (401, 403):
        return CheckResult(
            "proxy", False, f"HTTP {response.status_code}: check LITELLM_MASTER_KEY in .env"
        )
    if response.status_code != 200:
        return CheckResult("proxy", False, f"HTTP {response.status_code} from {url}")
    served = {model["id"] for model in response.json().get("data", [])}
    missing = sorted(set(Alias) - served)
    if missing:
        return CheckResult("proxy", False, f"aliases missing from the proxy: {', '.join(missing)}")
    return CheckResult("proxy", True, f"all {len(Alias)} aliases served at {url}")


def check_langfuse_trace(
    settings: Settings,
    client: httpx.Client,
    *,
    complete_fn: CompleteFn = complete,
    timeout_s: float = 60.0,
    poll_s: float = 3.0,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> CheckResult:
    """One real `cheap` call through the proxy, then wait for its trace to appear in Langfuse."""
    secret = settings.langfuse_secret_key.get_secret_value()
    if not settings.langfuse_public_key or not secret:
        return CheckResult("langfuse", False, "LANGFUSE_PUBLIC_KEY/LANGFUSE_SECRET_KEY not set")

    trace_id = new_trace_id()
    try:
        response = complete_fn(
            Alias.CHEAP, _PING, trace_id=trace_id, settings=settings, max_tokens=256
        )
    except Exception as exc:  # any proxy or provider failure becomes a failed check
        return CheckResult("langfuse", False, f"model call failed: {type(exc).__name__}: {exc}")
    answered_by = getattr(response, "model", "?")

    url = f"{settings.langfuse_host.rstrip('/')}/api/public/traces/{trace_id}"
    deadline = clock() + timeout_s
    while True:
        try:
            status = client.get(url, auth=(settings.langfuse_public_key, secret), timeout=10)
        except httpx.HTTPError as exc:
            return CheckResult("langfuse", False, f"cannot reach Langfuse: {type(exc).__name__}")
        if status.status_code == 200:
            return CheckResult(
                "langfuse", True, f"`cheap` ({answered_by}) answered; trace {trace_id} in Langfuse"
            )
        if status.status_code in (401, 403):
            return CheckResult(
                "langfuse", False, "Langfuse rejected the keys: check LANGFUSE_* and LANGFUSE_HOST"
            )
        if clock() >= deadline:
            return CheckResult(
                "langfuse",
                False,
                f"trace {trace_id} not in Langfuse after {timeout_s:.0f}s: check the proxy logs "
                "(`docker compose logs litellm`) and that LANGFUSE_HOST matches your region",
            )
        sleep(poll_s)


def run_doctor(settings: Settings, client: httpx.Client, *, live: bool) -> list[CheckResult]:
    """All checks; the Langfuse check (a real, paid model call) only when `live`."""
    results = [check_database(settings), check_proxy(settings, client)]
    if live:
        results.append(check_langfuse_trace(settings, client))
    return results
