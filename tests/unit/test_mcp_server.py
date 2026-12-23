"""Spec m4-ask-mcp A5: the MCP server through the SDK's in-memory client."""

import asyncio
from collections.abc import Sequence
from typing import Any

import pytest
from mcp import Client
from mcp_types import TextContent
from test_tools import FakeSearch, hit, make_tools

from evidence_warden.agents.prompts import load_prompt
from evidence_warden.index.search import SearchError
from evidence_warden.mcp_server.server import TOOL_NAMES, RepoSummary, build_server
from evidence_warden.tools.repo import RepoTools


class MemoryRegistry:
    def __init__(self, tools: RepoTools) -> None:
        self._tools = tools

    def repos(self) -> Sequence[RepoSummary]:
        return [RepoSummary("acme/demo", "c" * 40, "2026-12-23", 2)]

    def tools(self, spec: str) -> RepoTools:
        if spec not in ("acme/demo", "demo"):
            raise SearchError(f"{spec!r} is not indexed: run `warden index {spec}` first")
        return self._tools


TOOLS = make_tools(FakeSearch([hit(1, "src/demo/core.py", 20, 22, "demo.core.load")]))


def call(name: str, arguments: dict[str, Any] | None = None) -> Any:
    async def go() -> Any:
        async with Client(build_server(MemoryRegistry(TOOLS))) as client:
            if name == "__list__":
                return await client.list_tools()
            return await client.call_tool(name, arguments or {})

    return asyncio.run(go())


def text_of(result: Any) -> str:
    (block,) = result.content
    assert isinstance(block, TextContent)
    return block.text


def test_the_eight_read_only_tools_are_listed_and_there_is_no_ask() -> None:
    listed = call("__list__").tools
    names = [tool.name for tool in listed]
    assert names == list(TOOL_NAMES)
    assert "ask" not in names
    descriptions = load_prompt("tools")
    for tool in listed:
        assert tool.description == descriptions.section(tool.name)
        hints = tool.annotations
        assert hints is not None
        assert hints.read_only_hint is True
        assert hints.destructive_hint is False
        assert hints.idempotent_hint is True
        assert hints.open_world_hint is False
        if tool.name != "list_repos":
            assert "repo" in tool.input_schema["required"]


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("read_lines", {"path": "src/demo/core.py", "start": 10, "end": 12}, None),
        ("get_symbol", {"qualname": "Loader.run"}, None),
        ("callers", {"qualname": "demo.core.Loader.run"}, None),
        ("callees", {"qualname": "demo.core.load"}, None),
        ("search_code", {"query": "load", "k": 3}, None),
        ("get_claims", {"status": "confirmed"}, None),
        ("list_pages", {}, None),
    ],
)
def test_results_equal_the_shared_tools(
    name: str, arguments: dict[str, Any], expected: None
) -> None:
    result = call(name, {"repo": "acme/demo", **arguments})
    assert result.is_error is False
    method = getattr(TOOLS, name)
    assert text_of(result) == method(**arguments).text


def test_list_repos_names_each_repository_and_its_commit() -> None:
    result = call("list_repos")
    assert "- acme/demo @ cccccccccccc (indexed 2026-12-23; 2 documentation pages)" in text_of(
        result
    )


def test_an_unknown_repository_is_a_tool_error() -> None:
    result = call("read_lines", {"repo": "nope/nope", "path": "x.py", "start": 1, "end": 2})
    assert result.is_error is True
    assert "'nope/nope' is not indexed" in text_of(result)
    assert "list_repos" in text_of(result)


def test_a_tool_error_is_marked_as_an_error() -> None:
    result = call("read_lines", {"repo": "demo", "path": "../etc/passwd", "start": 1, "end": 2})
    assert result.is_error is True
    assert text_of(result).startswith("error: ")


def test_arguments_outside_their_bounds_are_rejected() -> None:
    result = call("search_code", {"repo": "demo", "query": "x", "k": 99})
    assert result.is_error is True
