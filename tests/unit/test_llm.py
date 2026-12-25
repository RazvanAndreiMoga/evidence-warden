"""Spec A5: the gateway calls the proxy by alias, adds trace headers, and refuses bad input."""

import re
from pathlib import Path
from typing import Any

import httpx
import litellm
import pytest
import yaml
from litellm import exceptions as litellm_errors

from evidence_warden import llm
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


# --------------------------------------------------------------------------- streaming (M4 A4)


def test_stream_asks_for_usage_and_keeps_the_trace(
    fake: FakeCompletion, settings: Settings
) -> None:
    trace_id = new_trace_id()
    llm.stream(Alias.ASKER, MESSAGES, settings=settings, trace_id=trace_id, max_tokens=5)
    (call,) = fake.calls
    assert call["model"] == "litellm_proxy/asker"
    assert call["stream"] is True
    assert call["stream_options"] == {"include_usage": True}
    assert call["extra_headers"]["langfuse_trace_id"] == trace_id


@pytest.mark.parametrize("param", ["temperature", "top_p", "top_k"])
def test_stream_rejects_sampling_parameters_before_any_call(
    fake: FakeCompletion, settings: Settings, param: str
) -> None:
    params: dict[str, Any] = {param: 0}
    with pytest.raises(ValueError, match="sampling parameters"):
        llm.stream(Alias.ASKER, MESSAGES, settings=settings, **params)
    assert not fake.calls


@pytest.mark.parametrize("param", ["stream", "stream_options"])
def test_stream_sets_streaming_itself(fake: FakeCompletion, settings: Settings, param: str) -> None:
    params: dict[str, Any] = {param: True}
    with pytest.raises(ValueError, match="sets `stream`"):
        llm.stream(Alias.ASKER, MESSAGES, settings=settings, **params)


def test_stream_rejects_the_embedding_alias(fake: FakeCompletion, settings: Settings) -> None:
    with pytest.raises(ValueError, match="embedding alias"):
        llm.stream("embed", MESSAGES, settings=settings)
    assert not fake.calls


def test_real_litellm_streams_and_collects(settings: Settings) -> None:
    """Unpatched LiteLLM, short-circuited by `mock_response`: a real chunk stream."""
    chunks = list(llm.stream(Alias.CHEAP, MESSAGES, settings=settings, mock_response="po ng"))
    assert len(chunks) > 1
    collected = llm.collect(chunks, MESSAGES)
    assert collected.response.choices[0].message.content == "po ng"
    assert collected.model is None
    assert collected.fallbacks == 0


def _chunk(text: str, headers: dict[str, str] | None = None, cost: float | None = None) -> Any:
    chunk = litellm.ModelResponseStream(
        choices=[{"index": 0, "delta": {"role": "assistant", "content": text}}]
    )
    chunk._hidden_params = {"additional_headers": headers or {}, "response_cost": cost}
    return chunk


def test_collect_reads_the_answering_model_fallbacks_and_cost() -> None:
    headers = {
        "llm_provider-x-litellm-model-name": "anthropic/claude-haiku-5-5",
        "llm_provider-x-litellm-model-group": "asker",
        "llm_provider-x-litellm-attempted-fallbacks": "1",
    }
    collected = llm.collect([_chunk("a", headers), _chunk("b", cost=0.25)], MESSAGES)
    assert collected.response.choices[0].message.content == "ab"
    assert collected.model == "anthropic/claude-haiku-5-5"
    assert collected.fallbacks == 1
    assert collected.response._hidden_params["response_cost"] == 0.25


def test_collect_needs_chunks() -> None:
    with pytest.raises(ValueError, match="no chunks"):
        llm.collect([], MESSAGES)


# --------------------------------------------------------------------------- embeddings (B7)


class FakeEmbedding:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error = error

    def __call__(self, **kwargs: Any) -> litellm.EmbeddingResponse:
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        data = [
            {"object": "embedding", "index": i, "embedding": [float(i)] * 3}
            for i in range(len(kwargs["input"]))
        ]
        # Out of order on purpose: results must be matched to inputs by index.
        return litellm.EmbeddingResponse(
            model="x", data=data[::-1], usage=litellm.Usage(prompt_tokens=7, total_tokens=7)
        )


def test_embed_calls_the_embed_alias(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    fake = FakeEmbedding()
    monkeypatch.setattr(litellm, "embedding", fake)
    result = llm.embed(["a", "b"], input_type="query", settings=settings)
    (call,) = fake.calls
    assert call["model"] == "litellm_proxy/embed"
    assert call["input"] == ["a", "b"]
    assert call["input_type"] == "query"
    assert call["api_base"] == "http://proxy.test:4000"
    assert result.vectors == [[0.0] * 3, [1.0] * 3]
    assert result.tokens == 7


def test_embed_turns_rate_limits_into_transient_errors(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    error = litellm_errors.RateLimitError("429 slow down", llm_provider="voyage", model="x")
    monkeypatch.setattr(litellm, "embedding", FakeEmbedding(error))
    with pytest.raises(llm.TransientModelError, match="slow down"):
        llm.embed(["a"], input_type="document", settings=settings)


def test_embed_validates_its_input(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    fake = FakeEmbedding()
    monkeypatch.setattr(litellm, "embedding", fake)
    with pytest.raises(ValueError, match="input_type"):
        llm.embed(["a"], input_type="passage", settings=settings)  # type: ignore[arg-type]
    assert llm.embed([], input_type="document", settings=settings).vectors == []
    assert not fake.calls


def test_alias_model_reads_the_proxy(settings: Settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"model_name": "cheap", "litellm_params": {"model": "provider/small"}},
                    {"model_name": "embed", "litellm_params": {"model": "provider/code-embed"}},
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert llm.alias_model(Alias.EMBED, settings=settings, client=client) == "provider/code-embed"
    assert str(seen[0].url) == "http://proxy.test:4000/v1/model/info"
    assert seen[0].headers["Authorization"] == "Bearer sk-test-master"
    with pytest.raises(LookupError, match="writer"):
        llm.alias_model(Alias.WRITER, settings=settings, client=client)


# -- m7-ui-deploy G6: LiteLLM in this process, without the proxy

CONFIG = Path(__file__).resolve().parents[2] / "infra" / "litellm" / "config.yaml"


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-key")  # pragma: allowlist secret
    monkeypatch.setenv("VOYAGE_API_KEY", "pa-not-a-key")  # pragma: allowlist secret
    llm._router.cache_clear()
    return Settings(_env_file=None, model_mode="sdk", litellm_config=str(CONFIG))


def test_the_live_router_has_only_its_aliases_with_the_models_of_the_config(live: Settings) -> None:
    entries = {m["model_name"]: m for m in yaml.safe_load(CONFIG.read_text("utf-8"))["model_list"]}
    router = llm._router(live.litellm_config)
    assert set(router.registry().names()) == llm.LIVE_ALIASES
    for alias in llm.LIVE_ALIASES:
        assert llm.alias_model(alias, settings=live) == entries[alias]["litellm_params"]["model"]
    with pytest.raises(LookupError, match="writer"):
        llm.alias_model("writer", settings=live)


def test_in_process_calls_name_the_alias_and_carry_no_proxy_settings(
    live: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCompletion()
    monkeypatch.setattr(llm._router(live.litellm_config), "completion", fake)
    complete("cheap", MESSAGES, settings=live, trace_id=new_trace_id(), max_tokens=10)
    assert fake.calls == [{"model": "cheap", "messages": MESSAGES, "max_tokens": 10}]
    list(llm.stream("asker", MESSAGES, settings=live))
    assert fake.calls[1]["model"] == "asker"
    assert fake.calls[1]["stream_options"] == {"include_usage": True}
    with pytest.raises(ValueError, match="sampling parameters"):
        complete("cheap", MESSAGES, settings=live, temperature=0)


def test_the_fallback_answers_and_is_named(live: Settings) -> None:
    router = llm._router(live.litellm_config)
    chunks = list(
        router.completion(
            model="asker",
            messages=MESSAGES,
            stream=True,
            mock_testing_fallbacks=True,
            mock_response="pong",
        )
    )
    collected = llm.collect(chunks, MESSAGES)
    assert collected.model == llm.alias_model("cheap", settings=live)
    assert collected.response.choices[0].message.content == "pong"
