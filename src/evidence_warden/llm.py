"""The model gateway: the only module that calls models (AGENTS.md rule 6).

Callers name a LiteLLM alias, never a provider model; `infra/litellm/config.yaml` maps aliases
to models (ADR-0001). In development every call goes through the LiteLLM proxy, which holds the
provider keys and sends traces to Langfuse. On the live site (`MODEL_MODE=sdk`) LiteLLM runs in
this process, with the same config file, only the aliases the site needs, and no tracing
(ADR-0002).

LiteLLM is imported by the functions that need it: loading it takes most of a command's start, and
many commands call no model.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

# Prices come from the price map bundled with the pinned LiteLLM version, not one downloaded at
# import time, so costs are reproducible (ADR-0001, rule 2). Must be set before importing litellm.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import httpx
import yaml

from evidence_warden import socketpairs
from evidence_warden.config import Settings, get_settings

if TYPE_CHECKING:
    import litellm

socketpairs.install()  # LiteLLM starts an event loop on every streamed call


class Alias(StrEnum):
    """Model roles; ADR-0001 maps each one to a model."""

    WRITER = "writer"
    VERIFIER = "verifier"
    ASKER = "asker"
    JUDGE = "judge"
    JUDGE_ALT = "judge-alt"
    JUDGE_REF = "judge-ref"
    CHEAP = "cheap"
    OPEN = "open"
    OPEN_SMALL = "open-small"
    EMBED = "embed"


CHAT_ALIASES = frozenset(Alias) - {Alias.EMBED}
LIVE_ALIASES = frozenset({Alias.ASKER, Alias.CHEAP, Alias.EMBED})
"""What the live site may call in-process."""
LIVE_TIMEOUT = 60
LIVE_RETRIES = 1

# Current Claude and OpenAI models reject these (ADR-0001, rule 1). Failing here gives a clear
# error instead of a provider 400 halfway through a batch run.
FORBIDDEN_PARAMS = frozenset({"temperature", "top_p", "top_k"})

_TRACE_ID = re.compile(r"[0-9a-f]{32}")


def new_trace_id() -> str:
    """A random W3C trace ID (32 lowercase hex characters), as Langfuse expects."""
    return secrets.token_hex(16)


def complete(
    alias: Alias | str,
    messages: Sequence[Mapping[str, Any]],
    *,
    trace_id: str | None = None,
    settings: Settings | None = None,
    **params: Any,
) -> litellm.ModelResponse:
    """Run one chat completion on `alias` through the LiteLLM proxy.

    `trace_id` makes the call findable in Langfuse; extra `params` (for example `max_tokens`)
    go to LiteLLM unchanged.
    """
    if params.get("stream"):
        raise ValueError("complete() does not stream; use stream()")
    import litellm

    response = _send(_request(alias, messages, trace_id, settings, params), settings)
    if not isinstance(response, litellm.ModelResponse):
        raise TypeError(f"expected a ModelResponse, got {type(response).__name__}")
    return response


def stream(
    alias: Alias | str,
    messages: Sequence[Mapping[str, Any]],
    *,
    trace_id: str | None = None,
    settings: Settings | None = None,
    **params: Any,
) -> Iterator[Any]:
    """Run one streamed chat completion on `alias`; yields LiteLLM chunks as they arrive.

    The same rules as `complete()`. The last chunk carries the usage; pass the chunks to
    `collect()` for the whole response.
    """
    if "stream" in params or "stream_options" in params:
        raise ValueError("stream() sets `stream` and `stream_options` itself")
    request = _request(alias, messages, trace_id, settings, params)
    response: Iterable[Any] = _send(
        {**request, "stream": True, "stream_options": {"include_usage": True}}, settings
    )
    return iter(response)


@dataclass(frozen=True)
class Collected:
    response: litellm.ModelResponse
    """The chunks assembled into one response, with usage and cost."""
    model: str | None
    """The provider model that answered: from the proxy's headers, or from the in-process router's
    deployment. None if neither says."""
    fallbacks: int
    """How many fallbacks the proxy tried before this answer."""


def collect(chunks: Iterable[Any], messages: Sequence[Mapping[str, Any]]) -> Collected:
    """Assemble streamed chunks into one response, and read which model answered."""
    received = list(chunks)
    if not received:
        raise ValueError("the stream returned no chunks")
    import litellm

    built = litellm.stream_chunk_builder(received, messages=[dict(m) for m in messages])
    if not isinstance(built, litellm.ModelResponse):
        raise TypeError(f"expected a ModelResponse, got {type(built).__name__}")
    hidden = getattr(received[-1], "_hidden_params", None) or {}
    if hidden.get("response_cost") is not None:
        built._hidden_params["response_cost"] = hidden["response_cost"]
    headers: dict[str, Any] = {}
    for chunk in received:
        params = getattr(chunk, "_hidden_params", None) or {}
        headers.update(params.get("additional_headers") or {})
    model = _header(headers, "x-litellm-model-name") or _deployments.get(
        str(hidden.get("model_id"))
    )
    fallbacks = _header(headers, "x-litellm-attempted-fallbacks")
    return Collected(built, model, int(fallbacks) if fallbacks and fallbacks.isdigit() else 0)


def _header(headers: Mapping[str, Any], name: str) -> str | None:
    """A proxy header, whatever prefix LiteLLM put on it (`llm_provider-…`)."""
    for key, value in headers.items():
        if key.lower().endswith(name) and value not in (None, ""):
            return str(value)
    return None


def _request(
    alias: Alias | str,
    messages: Sequence[Mapping[str, Any]],
    trace_id: str | None,
    settings: Settings | None,
    params: dict[str, Any],
) -> dict[str, Any]:
    """The `litellm.completion` arguments shared by `complete()` and `stream()`."""
    chat_alias = _chat_alias(alias)
    _check_params(params)
    settings = settings or get_settings()
    if settings.model_mode == "sdk":
        if trace_id is not None and not _TRACE_ID.fullmatch(trace_id):
            raise ValueError(f"trace_id must be 32 lowercase hex characters, got {trace_id!r}")
        return {"model": chat_alias.value, "messages": [dict(m) for m in messages], **params}

    if trace_id is not None:
        if not _TRACE_ID.fullmatch(trace_id):
            raise ValueError(f"trace_id must be 32 lowercase hex characters, got {trace_id!r}")
        params["extra_headers"] = {
            **params.get("extra_headers", {}),
            "traceparent": f"00-{trace_id}-{secrets.token_hex(8)}-01",
            "langfuse_trace_id": trace_id,
        }
        extra_body = dict(params.get("extra_body", {}))
        extra_body["metadata"] = {**extra_body.get("metadata", {}), "trace_id": trace_id}
        params["extra_body"] = extra_body

    return {
        "model": f"litellm_proxy/{chat_alias.value}",
        "messages": [dict(m) for m in messages],
        "api_base": settings.litellm_proxy_url,
        "api_key": settings.litellm_master_key.get_secret_value(),
        **params,
    }


def _send(request: dict[str, Any], settings: Settings | None) -> Any:
    settings = settings or get_settings()
    if settings.model_mode == "sdk":
        return _router(settings.litellm_config).completion(**request)
    import litellm

    return litellm.completion(**request)


_deployments: dict[str, str] = {}
"""The router's deployment id → the provider model behind it."""


@lru_cache(maxsize=2)
def _live_config(path: str) -> dict[str, Any]:
    """The proxy's config file, cut to the aliases of the live site."""
    config: dict[str, Any] = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    models = [m for m in config["model_list"] if m["model_name"] in LIVE_ALIASES]
    fallbacks = [
        rule for rule in config["router_settings"]["fallbacks"] if set(rule) & LIVE_ALIASES
    ]
    return {"model_list": models, "fallbacks": fallbacks}


@lru_cache(maxsize=2)
def _router(path: str) -> litellm.Router:
    import litellm

    router = litellm.Router(**_live_config(path), num_retries=LIVE_RETRIES, timeout=LIVE_TIMEOUT)
    entry: Any
    for entry in router.registry().all():
        _deployments[str(entry["model_info"]["id"])] = str(entry["litellm_params"]["model"])
    return router


def warm_up(settings: Settings | None = None) -> None:
    """Build the in-process router now rather than during the first question."""
    settings = settings or get_settings()
    if settings.model_mode == "sdk":
        _router(settings.litellm_config)


def _chat_alias(alias: Alias | str) -> Alias:
    try:
        resolved = Alias(alias)
    except ValueError:
        allowed = ", ".join(sorted(CHAT_ALIASES))
        raise ValueError(
            f"unknown model alias {alias!r}: use one of {allowed} (provider model names are "
            "configured in infra/litellm/config.yaml, never in code)"
        ) from None
    if resolved not in CHAT_ALIASES:
        raise ValueError(f"{resolved.value!r} is an embedding alias; complete() is for chat")
    return resolved


def _check_params(params: Mapping[str, Any]) -> None:
    forbidden = sorted(FORBIDDEN_PARAMS & params.keys())
    if forbidden:
        raise ValueError(f"sampling parameters are not allowed (ADR-0001, rule 1): {forbidden}")


InputType = Literal["document", "query"]


class TransientModelError(RuntimeError):
    """A rate limit or a temporary provider failure: the caller may retry."""


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    tokens: int


def embed(
    texts: Sequence[str], *, input_type: InputType, settings: Settings | None = None
) -> Embeddings:
    """Embed `texts` with the `embed` alias. `input_type` tells the model which side of a search
    the text is on (Voyage prepends a different instruction to each).

    Raises TransientModelError for rate limits and temporary failures, so callers can back off.
    """
    if input_type not in ("document", "query"):
        raise ValueError(f"input_type must be 'document' or 'query', got {input_type!r}")
    if not texts:
        return Embeddings([], 0)
    import litellm
    from litellm import exceptions as errors

    settings = settings or get_settings()
    try:
        if settings.model_mode == "sdk":
            response = _router(settings.litellm_config).embedding(
                model=Alias.EMBED.value, input=list(texts), input_type=input_type
            )
        else:
            response = litellm.embedding(
                model=f"litellm_proxy/{Alias.EMBED.value}",
                input=list(texts),
                input_type=input_type,
                api_base=settings.litellm_proxy_url,
                api_key=settings.litellm_master_key.get_secret_value(),
            )
    except (
        errors.RateLimitError,
        errors.APIConnectionError,
        errors.InternalServerError,
        errors.ServiceUnavailableError,
        errors.Timeout,
    ) as exc:
        raise TransientModelError(f"{type(exc).__name__}: {exc}") from exc
    vectors = [list(item["embedding"]) for item in sorted(response.data, key=lambda d: d["index"])]
    if len(vectors) != len(texts):
        raise ValueError(f"asked for {len(texts)} embeddings, got {len(vectors)}")
    usage = getattr(response, "usage", None)
    return Embeddings(vectors, int(getattr(usage, "total_tokens", 0) or 0))


def alias_model(
    alias: Alias | str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> str:
    """The provider model behind `alias`, as the proxy reports it (for cache keys and records)."""
    resolved = Alias(alias)
    settings = settings or get_settings()
    if settings.model_mode == "sdk":
        for entry in _live_config(settings.litellm_config)["model_list"]:
            if entry["model_name"] == resolved.value:
                return str(entry["litellm_params"]["model"])
        raise LookupError(f"the live site has no {resolved.value!r} alias")
    http = client or httpx.Client()
    try:
        reply = http.get(
            f"{settings.litellm_proxy_url.rstrip('/')}/v1/model/info",
            headers={"Authorization": f"Bearer {settings.litellm_master_key.get_secret_value()}"},
            timeout=10,
        )
        reply.raise_for_status()
    finally:
        if client is None:
            http.close()
    for entry in reply.json().get("data", []):
        if entry.get("model_name") == resolved.value:
            return str(entry["litellm_params"]["model"])
    raise LookupError(f"the proxy serves no {resolved.value!r} alias")
