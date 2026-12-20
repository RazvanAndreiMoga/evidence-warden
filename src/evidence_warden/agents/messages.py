"""Message layout for agent calls (spec, "Prompt messages").

The system prompt comes first, then one user message: the fenced repository data, then the task.
When `cache` is set, the data block is marked for prompt caching, so later calls that share the
system prompt and the data (repair rounds) read it at the cache price.
"""

from typing import Any

from evidence_warden.guard.fence import fence

CACHE_CONTROL = {"type": "ephemeral"}


def data_messages(
    system: str, data: str, *, source: str, task: str, cache: bool
) -> list[dict[str, Any]]:
    block: dict[str, Any] = {"type": "text", "text": fence(data, source=source)}
    if cache:
        block["cache_control"] = dict(CACHE_CONTROL)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": [block, {"type": "text", "text": task}]},
    ]
