"""Spec m7-ui-deploy G5: the live API with a fake model and limits that need no database."""

import logging
import os
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from starlette.types import ASGIApp
from test_api import events
from test_ask import ANSWER, READ
from test_mcp_server import TOOLS, MemoryRegistry

from evidence_warden.agents.ask import Asker
from evidence_warden.agents.structured import ModelChoice
from evidence_warden.api import live
from evidence_warden.api.app import create_app
from evidence_warden.guard.limits import MAX_COST_USD, LimitError
from evidence_warden.mcp_server.server import TOOL_NAMES, build_server
from support.fake_ask import Clock, FakeModel, Step

KEY = "test-origin-key"  # pragma: allowlist secret
BASE = "https://abc123.lambda-url.eu-central-1.on.aws"
ADDRESS = "203.0.113.7:46532"
HEADERS = {"X-Origin-Key": KEY, "CloudFront-Viewer-Address": ADDRESS}
QUESTION = {"repo": "acme/demo", "q": "What does load do, asks somebody?"}
LIST_TOOLS = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


class FakeLimits:
    def __init__(self, alias: str = "asker") -> None:
        self.alias = alias
        self.refuse: dict[str, Exception] = {}
        self.admitted: list[tuple[str, str | None]] = []
        self.reserved: list[str] = []
        self.settled: list[dict[str, Any]] = []

    def _check(self, name: str) -> None:
        if name in self.refuse:
            raise self.refuse[name]

    def admit(self, scope: str, viewer: str | None) -> None:
        self._check(scope)
        self.admitted.append((scope, viewer))

    def next_alias(self) -> str:
        self._check("money")
        return self.alias

    def reserve(self, ask_id: str, repo: str) -> str:
        self._check("money")
        self.reserved.append(repo)
        return self.alias

    def settle(self, ask_id: str, **values: Any) -> None:
        self.settled.append(values)


class Site:
    def __init__(self, model: FakeModel, limits: FakeLimits) -> None:
        self.model, self.limits = model, limits
        self.askers: list[Asker] = []
        registry = MemoryRegistry(TOOLS)

        def make(tools: Any, choice: ModelChoice, sink: Any, *, max_cost_usd: float) -> Asker:
            asker = Asker(
                tools,
                choice,
                sink,
                stream=model.stream,
                collect=model.collect,
                clock=Clock(),
                max_cost_usd=max_cost_usd,
            )
            self.askers.append(asker)
            return asker

        service = live.LiveAskService(
            registry,
            limits,  # type: ignore[arg-type]
            lambda alias: f"provider/{alias}",
            make,
        )
        app = create_app(
            service,
            build_server(registry),
            mcp_security=live.MCP_SECURITY,
            admit=service.admit,
            status=service.status,
        )
        self.app: ASGIApp = live.LiveGate(app, KEY, limits)  # type: ignore[arg-type]

    def client(self, headers: dict[str, str] | None = None) -> TestClient:
        return TestClient(self.app, base_url=BASE, headers=HEADERS if headers is None else headers)


@pytest.fixture
def site() -> Site:
    return Site(FakeModel([Step(calls=[READ]), ANSWER]), FakeLimits())


TOO_MANY = LimitError("rate", "Try again in a minute.", 30)
NO_MONEY = LimitError("day", "Come back tomorrow.", 3600)


def test_an_answer_is_settled_with_its_cost_and_nothing_of_the_question(site: Site) -> None:
    with site.client() as client:
        stream = events(client.get("/api/ask", params=QUESTION).text)
    assert [name for name, _ in stream] == ["step", "token", "token", "answer"]
    assert site.limits.admitted == [("ask", ADDRESS)]
    assert site.limits.reserved == ["acme/demo"]
    [settled] = site.limits.settled
    assert settled["cost_usd"] == pytest.approx(0.02)
    assert (settled["status"], settled["model"]) == ("grounded", "provider/answering-model")
    assert set(settled) == {"cost_usd", "model", "status", "seconds"}
    assert "load" not in str(site.limits.__dict__)


def test_the_model_and_its_cost_stop_follow_the_budget() -> None:
    site = Site(FakeModel([ANSWER]), FakeLimits(alias="cheap"))
    with site.client() as client:
        client.get("/api/ask", params=QUESTION)
    assert site.model.calls[0]["alias"] == "cheap"
    assert site.askers[0].max_cost_usd == MAX_COST_USD["cheap"]
    assert site.askers[0].choice.effort == "low"


@pytest.mark.parametrize(("limit", "error"), [("ask", TOO_MANY), ("money", NO_MONEY)])
def test_a_reached_limit_is_a_429_before_any_model_call(
    site: Site, limit: str, error: LimitError
) -> None:
    site.limits.refuse[limit] = error
    with site.client() as client:
        response = client.get("/api/ask", params=QUESTION)
    assert response.status_code == 429
    assert response.headers["retry-after"] == str(error.retry_after)
    assert response.json() == {"detail": error.message, "reason": error.reason}
    assert site.model.calls == []


def test_bad_questions_and_unknown_repositories_hold_no_money(site: Site) -> None:
    with site.client() as client:
        assert client.get("/api/ask", params={**QUESTION, "q": " "}).status_code == 422
        assert client.get("/api/ask", params={**QUESTION, "repo": "no/such"}).status_code == 404
    assert site.limits.reserved == []


def test_a_failure_is_settled_and_its_details_stay_inside(
    caplog: pytest.LogCaptureFixture,
) -> None:
    site = Site(FakeModel([Step(calls=[READ]), ANSWER], fail_at=1), FakeLimits())
    with caplog.at_level(logging.DEBUG), site.client() as client:
        stream = events(client.get("/api/ask", params=QUESTION).text)
    assert stream[-1] == ("error", {"message": live.ASK_FAILED})
    [settled] = site.limits.settled
    assert (settled["status"], settled["cost_usd"]) == ("error", pytest.approx(0.01))
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("evidence"))
    assert "RuntimeError" in logged
    assert "provider down" not in logged
    assert "asks somebody" not in logged


def test_without_a_database_ask_is_closed(site: Site) -> None:
    site.limits.refuse["ask"] = OperationalError("SELECT", {}, Exception("no route"))
    with site.client() as client:
        response = client.get("/api/ask", params=QUESTION)
    assert response.status_code == 503
    assert "no route" not in response.text
    assert site.model.calls == []


@pytest.mark.parametrize("key", [None, "", "wrong", KEY + "x"])
@pytest.mark.parametrize("path", ["/api/ask", "/api/status", "/mcp", "/docs", "/openapi.json"])
def test_only_cloudfront_gets_in(site: Site, path: str, key: str | None) -> None:
    headers = {} if key is None else {"X-Origin-Key": key}
    with site.client(headers) as client:
        assert client.get(path, params=QUESTION).status_code == 403
        assert client.get("/api/health").status_code == 200  # the container's own check
    assert site.limits.admitted == []


def test_the_gate_needs_a_key() -> None:
    with pytest.raises(ValueError, match="ORIGIN_KEY"):
        live.LiveGate(lambda *_: None, "", FakeLimits())  # type: ignore[arg-type]


def test_status_names_the_next_model_or_says_why_ask_is_closed(site: Site) -> None:
    with site.client() as client:
        assert client.get("/api/status").json() == {
            "ask": "open",
            "model": "provider/asker",
            "reason": None,
            "repos": ["acme/demo"],
        }
        assert client.get("/api/status", params={"repo": "no/such"}).status_code == 200
        site.limits.refuse["money"] = NO_MONEY
        closed = client.get("/api/status", params={"repo": "acme/demo"}).json()
    assert (closed["ask"], closed["model"], closed["reason"]) == (
        "closed",
        None,
        "Come back tomorrow.",
    )


def test_mcp_works_from_a_client_but_not_from_a_website_and_is_limited(site: Site) -> None:
    accept = {"Accept": "application/json, text/event-stream"}
    with site.client() as client:
        response = client.post("/mcp", json=LIST_TOOLS, headers=accept)
        assert response.status_code == 200, response.text
        names = [tool["name"] for tool in response.json()["result"]["tools"]]
        assert names == list(TOOL_NAMES)
        assert site.limits.admitted == [("mcp", ADDRESS)]
        foreign = {**accept, "Origin": "https://evil.example"}
        assert client.post("/mcp", json=LIST_TOOLS, headers=foreign).status_code == 403
        site.limits.refuse["mcp"] = TOO_MANY
        limited = client.post("/mcp", json=LIST_TOOLS, headers=accept)
    assert (limited.status_code, limited.headers["retry-after"]) == (429, "30")


class FakeSsm:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def get_parameters(self, *, Names: list[str], WithDecryption: bool) -> dict[str, Any]:  # noqa: N803
        assert WithDecryption
        return {
            "Parameters": [{"Name": n, "Value": self.values[n]} for n in Names if n in self.values],
            "InvalidParameters": [n for n in Names if n not in self.values],
        }


def test_secrets_come_from_ssm_and_a_missing_one_stops_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in live.SECRETS:
        monkeypatch.setenv(variable, "before")
    values = {f"/evidence-warden/{name}": f"value of {name}" for name in live.SECRETS}
    live.load_secrets("/evidence-warden/", FakeSsm(values))
    assert os.environ["ORIGIN_KEY"] == "value of ORIGIN_KEY"
    assert os.environ["DATABASE_URL"] == "value of DATABASE_URL"
    del values["/evidence-warden/VOYAGE_API_KEY"]
    with pytest.raises(RuntimeError, match="VOYAGE_API_KEY") as caught:
        live.load_secrets("/evidence-warden", FakeSsm(values))
    assert "value of" not in str(caught.value)
