"""Spec m4-ask-mcp A6: the HTTP API with a fake agent."""

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_ask import ANSWER, READ, asker
from test_mcp_server import TOOLS, MemoryRegistry

from evidence_warden.agents.ask import AskResult
from evidence_warden.api.app import PreparedAsk, create_app
from evidence_warden.index.search import SearchError
from evidence_warden.mcp_server.server import TOOL_NAMES, build_server
from support.fake_ask import FakeModel, Step

BASE = "http://127.0.0.1:8000"


class FakeService:
    def __init__(self, model: FakeModel) -> None:
        self.model = model
        self.prepared: list[str] = []
        self.saved: list[AskResult] = []

    def prepare(self, repo: str) -> PreparedAsk:
        if repo != "acme/demo":
            raise SearchError(f"{repo!r} is not indexed")
        self.prepared.append(repo)
        agent, _ = asker(self.model)
        return PreparedAsk("b" * 32, agent, self.saved.append)


def events(body: str) -> list[tuple[str, Any]]:
    """Parse a `text/event-stream` body into (event, data) pairs."""
    parsed = []
    for block in body.strip().split("\n\n"):
        fields: dict[str, str] = {}
        for line in block.splitlines():
            key, _, value = line.partition(": ")
            fields[key] = value
        parsed.append((fields.get("event", "message"), json.loads(fields["data"])))
    return parsed


@pytest.fixture
def service() -> FakeService:
    return FakeService(FakeModel([Step(calls=[READ]), ANSWER]))


def test_health(service: FakeService) -> None:
    with TestClient(create_app(service), base_url=BASE) as client:
        assert client.get("/api/health").json() == {"status": "ok"}


def test_ask_streams_steps_tokens_and_one_answer_in_order(service: FakeService) -> None:
    with TestClient(create_app(service), base_url=BASE) as client:
        response = client.get("/api/ask", params={"repo": "acme/demo", "q": "What does load do?"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    stream = events(response.text)
    assert [name for name, _ in stream] == ["step", "token", "token", "answer"]
    assert stream[0][1] == {"step": 1, "tools": [{"name": READ[0], "args": READ[1]}]}
    answer = stream[-1][1]
    assert answer["ask_id"] == "b" * 32
    assert answer["status"] == "grounded"
    assert answer["citations"][0]["path"] == "src/demo/core.py"
    assert len(service.saved) == 1


def test_a_failed_model_call_streams_an_error_event() -> None:
    service = FakeService(FakeModel([Step(calls=[READ]), ANSWER], fail_at=1))
    with TestClient(create_app(service), base_url=BASE) as client:
        response = client.get("/api/ask", params={"repo": "acme/demo", "q": "What?"})
    stream = events(response.text)
    assert stream[-1][0] == "error"
    assert "provider down" in stream[-1][1]["message"]
    assert service.saved == []


@pytest.mark.parametrize("q", ["", "   ", "x" * 501])
def test_a_bad_question_is_a_422_before_any_model_call(service: FakeService, q: str) -> None:
    with TestClient(create_app(service), base_url=BASE) as client:
        response = client.get("/api/ask", params={"repo": "acme/demo", "q": q})
    assert response.status_code == 422
    assert service.model.calls == []


def test_an_unknown_repository_is_a_404_before_any_model_call(service: FakeService) -> None:
    with TestClient(create_app(service), base_url=BASE) as client:
        response = client.get("/api/ask", params={"repo": "nope/nope", "q": "What?"})
    assert response.status_code == 404
    assert "not indexed" in response.json()["detail"]
    assert service.model.calls == []


def test_mcp_is_served_at_slash_mcp(service: FakeService) -> None:
    app = create_app(service, build_server(MemoryRegistry(TOOLS)))
    with TestClient(app, base_url=BASE) as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-11-25",
            },
        )
        assert response.status_code == 200, response.text
        names = [tool["name"] for tool in response.json()["result"]["tools"]]
        assert names == list(TOOL_NAMES)
        assert client.get("/api/health").status_code == 200


def test_mcp_refuses_a_foreign_host_header(service: FakeService) -> None:
    app = create_app(service, build_server(MemoryRegistry(TOOLS)))
    with TestClient(app, base_url="http://evil.example") as client:
        response = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert response.status_code in (403, 421)
