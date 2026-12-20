"""The model gateway: the only module that calls models (AGENTS.md rule 6).

Callers name a LiteLLM alias, never a provider model; `infra/litellm/config.yaml` maps aliases
to models (ADR-0001). In development every call goes through the LiteLLM proxy, which holds the
provider keys and sends traces to Langfuse. The in-process SDK mode for production is M7
(ADR-0002).
"""

import os
import re
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

# Prices come from the price map bundled with the pinned LiteLLM version, not one downloaded at
# import time, so costs are reproducible (ADR-0001, rule 2). Must be set before importing litellm.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import httpx
import litellm
from litellm import exceptions as provider_errors

from evidence_warden.config import Settings, get_settings


class Alias(StrEnum):
    """Model roles; ADR-0001 maps each one to a model."""

    WRITER = "writer"
    VERIFIER = "verifier"
    ASKER = "asker"
    JUDGE = "judge"
    CHEAP = "cheap"
    OPEN = "open"
    EMBED = "embed"


CHAT_ALIASES = frozenset(Alias) - {Alias.EMBED}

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
    chat_alias = _chat_alias(alias)
    _check_params(params)
    settings = settings or get_settings()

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

    response = litellm.completion(
        model=f"litellm_proxy/{chat_alias.value}",
        messages=[dict(m) for m in messages],
        api_base=settings.litellm_proxy_url,
        api_key=settings.litellm_master_key.get_secret_value(),
        **params,
    )
    if not isinstance(response, litellm.ModelResponse):
        raise TypeError(f"expected a ModelResponse, got {type(response).__name__}")
    return response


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
    if params.get("stream"):
        raise ValueError("complete() does not stream; streaming gets its own function in M4")


InputType = Literal["document", "query"]


class TransientModelError(RuntimeError):
    """A rate limit or a temporary provider failure: the caller may retry."""


@dataclass(frozen=True)
class Embeddings:
    vectors: list[list[float]]
    tokens: int


_TRANSIENT = (
    provider_errors.RateLimitError,
    provider_errors.APIConnectionError,
    provider_errors.InternalServerError,
    provider_errors.ServiceUnavailableError,
    provider_errors.Timeout,
)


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
    settings = settings or get_settings()
    try:
        response = litellm.embedding(
            model=f"litellm_proxy/{Alias.EMBED.value}",
            input=list(texts),
            input_type=input_type,
            api_base=settings.litellm_proxy_url,
            api_key=settings.litellm_master_key.get_secret_value(),
        )
    except _TRANSIENT as exc:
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
