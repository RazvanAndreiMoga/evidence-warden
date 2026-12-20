"""Spec A5: the gateway calls the proxy by alias, adds trace headers, and refuses bad input."""

import re
from typing import Any

import litellm
import pytest

from evidence_warden.config import Settings
from evidence_warden.llm import Alias, complete, new_trace_id

MESSAGES = [{"role": "user", "content": "ping"}]


class FakeCompletion:
    """Stands in for `litellm.completion` and records what it was called with."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> litellm.ModelResponse:
        self.calls.append(kwargs)
        return litellm.ModelResponse()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeCompletion:
    fake = FakeCompletion()
    monkeypatch.setattr(litellm, "completion", fake)
    return fake


def test_calls_the_proxy_by_alias(fake: FakeCompletion, settings: Settings) -> None:
    complete(Alias.WRITER, MESSAGES, settings=settings, max_tokens=10)
    (call,) = fake.calls
    assert call["model"] == "litellm_proxy/writer"
    assert call["api_base"] == "http://proxy.test:4000"
    assert call["api_key"] == "sk-test-master"  # pragma: allowlist secret
    assert call["messages"] == MESSAGES
    assert call["max_tokens"] == 10
    assert "extra_headers" not in call


def test_accepts_the_alias_as_a_plain_string(fake: FakeCompletion, settings: Settings) -> None:
    complete("cheap", MESSAGES, settings=settings)
    assert fake.calls[0]["model"] == "litellm_proxy/cheap"


def test_trace_id_reaches_langfuse_headers_and_metadata(
    fake: FakeCompletion, settings: Settings
) -> None:
    trace_id = new_trace_id()
    complete(
        Alias.CHEAP,
        MESSAGES,
        settings=settings,
        trace_id=trace_id,
        extra_body={"metadata": {"run": "m0"}},
    )
    call = fake.calls[0]
    assert re.fullmatch(rf"00-{trace_id}-[0-9a-f]{{16}}-01", call["extra_headers"]["traceparent"])
    assert call["extra_headers"]["langfuse_trace_id"] == trace_id
    assert call["extra_body"]["metadata"] == {"run": "m0", "trace_id": trace_id}


def test_new_trace_ids_are_w3c_shaped_and_unique() -> None:
    ids = {new_trace_id() for _ in range(100)}
    assert len(ids) == 100
    assert all(re.fullmatch(r"[0-9a-f]{32}", trace_id) for trace_id in ids)


@pytest.mark.parametrize(
    ("alias", "message"),
    [
        ("embed", "embedding alias"),
        ("gpt-6.2-sol", "unknown model alias"),
        ("anthropic/claude", "unknown model alias"),
        ("Writer", "unknown model alias"),
    ],
)
def test_rejects_non_chat_aliases_before_any_call(
    fake: FakeCompletion, settings: Settings, alias: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        complete(alias, MESSAGES, settings=settings)
    assert not fake.calls


@pytest.mark.parametrize("param", ["temperature", "top_p", "top_k"])
def test_rejects_sampling_parameters(fake: FakeCompletion, settings: Settings, param: str) -> None:
    params: dict[str, Any] = {param: 0}
    with pytest.raises(ValueError, match="sampling parameters"):
        complete(Alias.VERIFIER, MESSAGES, settings=settings, **params)
    assert not fake.calls


def test_rejects_streaming(fake: FakeCompletion, settings: Settings) -> None:
    with pytest.raises(ValueError, match="does not stream"):
        complete(Alias.ASKER, MESSAGES, settings=settings, stream=True)


def test_rejects_malformed_trace_ids(fake: FakeCompletion, settings: Settings) -> None:
    with pytest.raises(ValueError, match="trace_id"):
        complete(Alias.CHEAP, MESSAGES, settings=settings, trace_id="not-a-trace")
    assert not fake.calls


def test_real_litellm_accepts_the_call_shape(settings: Settings) -> None:
    """Unpatched LiteLLM, short-circuited by `mock_response`: proves the arguments are valid."""
    response = complete(
        Alias.CHEAP, MESSAGES, settings=settings, trace_id=new_trace_id(), mock_response="pong"
    )
    assert response.choices[0].message.content == "pong"
