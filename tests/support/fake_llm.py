"""A model that answers structured calls from a function (specs m5-evals, E1 and E4)."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import litellm


class FakeStructured:
    """`reply(call number, messages)` gives the content; an exception it returns is raised."""

    def __init__(
        self, reply: Callable[[int, list[dict[str, Any]]], str | Exception], cost: float = 0.01
    ) -> None:
        self.reply = reply
        self.cost = cost
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any
    ) -> litellm.ModelResponse:
        sent = [dict(m) for m in messages]
        self.calls.append({"alias": alias, "messages": sent, **params})
        content = self.reply(len(self.calls), sent)
        if isinstance(content, Exception):
            raise content
        response = litellm.ModelResponse(
            choices=[{"index": 0, "message": {"role": "assistant", "content": content}}],
            usage={"prompt_tokens": 100, "completion_tokens": 10},
        )
        response._hidden_params["response_cost"] = self.cost
        return response


def text_of(messages: Sequence[Mapping[str, Any]]) -> str:
    """Everything the model was sent, as one string."""
    parts: list[str] = []
    for message in messages:
        content = message["content"]
        if isinstance(content, str):
            parts.append(content)
        else:
            parts.extend(str(block["text"]) for block in content)
    return "\n\n".join(parts)
