"""A scripted streaming model for tests of the Ask agent (spec m4-ask-mcp, A3 and A8)."""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import litellm

from evidence_warden import llm

Call = tuple[str, dict[str, Any]]


@dataclass
class Step:
    """One scripted model call: text deltas, then tool calls (if any)."""

    text: Sequence[str] = ()
    calls: Sequence[Call] = ()
    finish: str | None = None
    model: str | None = "provider/answering-model"


@dataclass
class FakeModel:
    steps: list[Step]
    calls: list[dict[str, Any]] = field(default_factory=list)
    fail_at: int | None = None

    def stream(self, alias: str, messages: Sequence[Mapping[str, Any]], **params: Any) -> Any:
        index = len(self.calls)
        self.calls.append({"alias": alias, "messages": list(messages), **params})
        if self.fail_at == index:
            raise RuntimeError("provider down")
        step = self.steps[min(index, len(self.steps) - 1)]
        chunks = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=t))])
            for t in step.text
        ]
        return iter([*chunks, SimpleNamespace(choices=[], step=step, index=index)])

    def collect(
        self, chunks: Sequence[Any], messages: Sequence[Mapping[str, Any]]
    ) -> llm.Collected:
        step: Step = chunks[-1].step
        index = chunks[-1].index
        tool_calls = [
            {
                "id": f"call_{index}_{n}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
            for n, (name, args) in enumerate(step.calls)
        ]
        message: dict[str, Any] = {"role": "assistant", "content": "".join(step.text) or None}
        if tool_calls:
            message["tool_calls"] = tool_calls
        response = litellm.ModelResponse(
            choices=[
                {
                    "index": 0,
                    "finish_reason": step.finish or ("tool_calls" if tool_calls else "stop"),
                    "message": message,
                }
            ],
            usage={"prompt_tokens": 1000, "completion_tokens": 50},
        )
        response._hidden_params["response_cost"] = 0.01
        return llm.Collected(response, step.model, 0)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 0.5
        return self.now
