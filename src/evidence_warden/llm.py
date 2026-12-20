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
from enum import StrEnum
from typing import Any

# Prices come from the price map bundled with the pinned LiteLLM version, not one downloaded at
# import time, so costs are reproducible (ADR-0001, rule 2). Must be set before importing litellm.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm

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
