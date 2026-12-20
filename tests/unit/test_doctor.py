"""Spec A6: `warden doctor` reports each check's state correctly (HTTP and model mocked)."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from evidence_warden.config import Settings
from evidence_warden.doctor import (
    check_database,
    check_langfuse_trace,
    check_proxy,
    run_doctor,
)
from evidence_warden.llm import Alias

Handler = Callable[[httpx.Request], httpx.Response]


def client_for(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def models_response(aliases: list[str]) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"id": alias} for alias in aliases]})


# --------------------------------------------------------------------------------- proxy


def test_proxy_passes_when_every_alias_is_served(settings: Settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return models_response(list(Alias))

    result = check_proxy(settings, client_for(handler))
    assert result.ok, result.detail
    assert str(seen[0].url) == "http://proxy.test:4000/v1/models"
    assert seen[0].headers["Authorization"] == "Bearer sk-test-master"


def test_proxy_names_missing_aliases(settings: Settings) -> None:
    result = check_proxy(settings, client_for(lambda _: models_response(["writer", "cheap"])))
    assert not result.ok
    assert "asker" in result.detail
    assert "embed" in result.detail


def test_proxy_explains_a_wrong_master_key(settings: Settings) -> None:
    result = check_proxy(settings, client_for(lambda _: httpx.Response(401)))
    assert not result.ok
    assert "LITELLM_MASTER_KEY" in result.detail


def test_proxy_down_is_a_failed_check_not_a_crash(settings: Settings) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    result = check_proxy(settings, client_for(refuse))
    assert not result.ok
    assert "cannot reach" in result.detail


# ------------------------------------------------------------------------------ langfuse


class FakeModel:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def __call__(self, alias: Alias, messages: Any, **kwargs: Any) -> Any:
        self.calls.append({"alias": alias, **kwargs})
        if self.error:
            raise self.error
        return type("Response", (), {"model": "fake-cheap"})()


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


NOON = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def observations(*rows: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"data": list(rows), "meta": {}})


def test_langfuse_passes_once_the_trace_appears(settings: Settings) -> None:
    model, clock, requests = FakeModel(), FakeClock(), []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) < 3:  # not ingested yet; another trace in the window must not count
            return observations({"traceId": "0" * 32, "totalCost": 1.0})
        trace_id = request.url.params["traceId"]
        return observations(
            {"traceId": trace_id, "type": "GENERATION", "totalCost": 0.0000038},
            {"traceId": trace_id, "type": "SPAN", "totalCost": None},
        )

    result = check_langfuse_trace(
        settings,
        client_for(handler),
        complete_fn=model,
        sleep=clock.sleep,
        clock=clock,
        now=lambda: NOON,
    )
    assert result.ok, result.detail
    (call,) = model.calls
    assert call["alias"] is Alias.CHEAP
    trace_id = call["trace_id"]
    first = requests[0]
    assert first.url.path == "/api/public/v2/observations"
    assert first.url.params["traceId"] == trace_id
    assert "usage" in first.url.params["fields"].split(",")
    assert first.url.params["fromStartTime"] == "2026-12-20T11:55:00+00:00"
    assert first.url.params["toStartTime"] == "2026-12-20T12:05:00+00:00"
    assert first.headers["Authorization"].startswith("Basic ")
    assert len(requests) == 3
    assert "2 observation(s)" in result.detail
    assert "$0.0000038" in result.detail


def test_langfuse_times_out_with_a_hint(settings: Settings) -> None:
    clock = FakeClock()
    result = check_langfuse_trace(
        settings,
        client_for(lambda _: observations()),
        complete_fn=FakeModel(),
        timeout_s=10,
        poll_s=3,
        sleep=clock.sleep,
        clock=clock,
    )
    assert not result.ok
    assert "LANGFUSE_HOST" in result.detail
    assert 10 <= clock.now <= 13


def test_langfuse_rejected_keys_fail_fast(settings: Settings) -> None:
    clock = FakeClock()
    result = check_langfuse_trace(
        settings,
        client_for(lambda _: httpx.Response(401)),
        complete_fn=FakeModel(),
        sleep=clock.sleep,
        clock=clock,
    )
    assert not result.ok
    assert "rejected the keys" in result.detail
    assert clock.now == 0


def test_langfuse_unexpected_status_fails_fast_with_the_reason(settings: Settings) -> None:
    """A retired endpoint answers 410; waiting can't fix that, so say so at once."""
    clock = FakeClock()
    gone = httpx.Response(410, text="This endpoint was removed.\n  Use v2 instead. " + "x" * 500)
    result = check_langfuse_trace(
        settings,
        client_for(lambda _: gone),
        complete_fn=FakeModel(),
        sleep=clock.sleep,
        clock=clock,
    )
    assert not result.ok
    assert "HTTP 410" in result.detail
    assert "This endpoint was removed. Use v2 instead." in result.detail
    assert len(result.detail) < 300
    assert clock.now == 0


def test_langfuse_without_keys_makes_no_paid_call(settings: Settings) -> None:
    model = FakeModel()
    no_keys = settings.model_copy(update={"langfuse_public_key": ""})
    result = check_langfuse_trace(no_keys, client_for(lambda _: observations()), complete_fn=model)
    assert not result.ok
    assert not model.calls


def test_langfuse_reports_a_failed_model_call(settings: Settings) -> None:
    result = check_langfuse_trace(
        settings,
        client_for(lambda _: observations()),
        complete_fn=FakeModel(error=RuntimeError("proxy said no")),
    )
    assert not result.ok
    assert "proxy said no" in result.detail


# ------------------------------------------------------------------------------ database


def test_database_unreachable_is_reported_without_the_password(clean_env: None) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql://warden:hunter2@127.0.0.1:1/warden",  # pragma: allowlist secret
    )
    result = check_database(settings)
    assert not result.ok
    assert "cannot connect" in result.detail
    assert "hunter2" not in result.detail


# ------------------------------------------------------------------------------ together


def test_live_mode_adds_the_langfuse_check(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import evidence_warden.doctor as doctor

    monkeypatch.setattr(
        doctor, "check_database", lambda _: doctor.CheckResult("database", True, "")
    )
    monkeypatch.setattr(
        doctor, "check_langfuse_trace", lambda *_: doctor.CheckResult("langfuse", True, "")
    )
    client = client_for(lambda _: models_response(list(Alias)))
    assert [r.name for r in run_doctor(settings, client, live=False)] == ["database", "proxy"]
    assert [r.name for r in run_doctor(settings, client, live=True)] == [
        "database",
        "proxy",
        "langfuse",
    ]
