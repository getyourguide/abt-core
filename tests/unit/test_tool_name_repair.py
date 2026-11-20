"""Tests for ToolNameRepairMiddleware — repairing tool calls that name a nonexistent tool."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, tool

from abt.infra.llm.tool_name_repair import ToolNameRepairMiddleware, build_tool_name_index


@tool
def file_read(path: str) -> str:
    """Read a file."""
    return f"contents of {path}"


@tool
def repo_search(query: str) -> str:
    """Search the repo."""
    return f"hits for {query}"


@dataclass
class _Request:
    """Stand-in for LangGraph's ``ToolCallRequest`` (same ``override``-returns-a-copy contract)."""

    tool_call: dict[str, Any]
    tool: BaseTool | None

    def override(self, **overrides: Any) -> _Request:
        return replace(self, **overrides)


def _request(name: str, tool: BaseTool | None = None) -> _Request:
    return _Request(tool_call={"name": name, "args": {}, "id": "call_1"}, tool=tool)


def _run(mw: ToolNameRepairMiddleware, request: _Request) -> _Request:
    """Invoke the middleware, returning the request the handler actually received."""
    seen: list[_Request] = []
    mw.wrap_tool_call(request, lambda req: seen.append(req) or req)
    return seen[0]


# ── build_tool_name_index ────────────────────────────────────────────────────


def test_index_keys_are_order_insensitive() -> None:
    index = build_tool_name_index([file_read])
    assert index[frozenset({"read", "file"})] is file_read


def test_index_drops_keys_claimed_by_two_tools() -> None:
    @tool
    def search_repo(query: str) -> str:
        """Search the repo, the other way round."""
        return query

    index = build_tool_name_index([repo_search, search_repo])
    assert frozenset({"repo", "search"}) not in index


def test_index_ignores_non_tools_and_nameless_entries() -> None:
    assert build_tool_name_index(["not a tool", None, 42]) == {}


# ── ToolNameRepairMiddleware ─────────────────────────────────────────────────


def test_repairs_word_order_swap() -> None:
    """`read_file` is what the model says; `file_read` is what the agent bound."""
    mw = ToolNameRepairMiddleware([file_read, repo_search])
    forwarded = _run(mw, _request("read_file"))
    assert forwarded.tool_call["name"] == "file_read"
    assert forwarded.tool is file_read
    assert forwarded.tool_call["id"] == "call_1"


def test_repairs_placeholder_junk_characters() -> None:
    mw = ToolNameRepairMiddleware([file_read])
    forwarded = _run(mw, _request("$FILE_READ"))
    assert forwarded.tool_call["name"] == "file_read"


def test_passes_through_when_tool_already_resolved() -> None:
    """ToolNode resolved the name itself — the middleware must not touch the request."""
    mw = ToolNameRepairMiddleware([file_read])
    request = _request("file_read", tool=file_read)
    assert _run(mw, request) is request


def test_passes_through_unmappable_name(caplog: pytest.LogCaptureFixture) -> None:
    """`$FUNCTION_NAME` matches no bound tool — ToolNode's invalid-tool error must survive."""
    caplog.set_level(logging.WARNING)
    mw = ToolNameRepairMiddleware([file_read])
    request = _request("$FUNCTION_NAME")
    assert _run(mw, request) is request
    assert "no unambiguous match" in caplog.text


def _invalid_tool_name_message(requested: str, available: str = "file_read") -> ToolMessage:
    return ToolMessage(
        content=f"Error: {requested} is not a valid tool, try one of [{available}].",
        tool_call_id="call_1",
        name=requested,
        status="error",
    )


def test_explains_unmappable_name_error_to_the_model(caplog: pytest.LogCaptureFixture) -> None:
    """A hallucinated name that matches nothing gets a reason, not just a bare name list —
    so the model self-corrects instead of spending a turn asking a peer tool what went wrong."""
    caplog.set_level(logging.WARNING)
    mw = ToolNameRepairMiddleware([file_read])
    request = _request("junior")

    def handler(_req: _Request) -> ToolMessage:
        return _invalid_tool_name_message("junior")

    result = mw.wrap_tool_call(request, handler)
    assert isinstance(result, ToolMessage)
    assert "is not a valid tool, try one of [file_read]" in result.content
    assert "do not ask another tool" in result.content
    assert result.status == "error"
    assert result.tool_call_id == "call_1"


async def test_explains_unmappable_name_error_to_the_model_async() -> None:
    mw = ToolNameRepairMiddleware([file_read])
    request = _request("junior")

    async def handler(_req: _Request) -> ToolMessage:
        return _invalid_tool_name_message("junior")

    result = await mw.awrap_tool_call(request, handler)
    assert "do not ask another tool" in result.content


def test_does_not_touch_a_tool_that_ran_and_failed_for_an_unrelated_reason() -> None:
    """A real tool failure (status='error', no invalid-tool marker) must survive byte-for-byte."""
    mw = ToolNameRepairMiddleware([file_read])
    request = _request("file_read", tool=file_read)
    original = ToolMessage(content="boom: disk full", tool_call_id="call_1", name="file_read", status="error")

    result = mw.wrap_tool_call(request, lambda _req: original)
    assert result is original


def test_never_repairs_onto_a_semantically_different_tool() -> None:
    """A close-but-different name must not be routed to a destructive neighbour."""

    @tool
    def file_create(path: str) -> str:
        """Create a file."""
        return path

    mw = ToolNameRepairMiddleware([file_create])
    request = _request("file_delete")
    assert _run(mw, request) is request


def test_ambiguous_match_is_not_repaired() -> None:
    @tool
    def search_repo(query: str) -> str:
        """Search the repo, the other way round."""
        return query

    mw = ToolNameRepairMiddleware([repo_search, search_repo])
    request = _request("REPO-SEARCH")
    assert _run(mw, request) is request


def test_never_repairs_into_a_protected_tool(caplog: pytest.LogCaptureFixture) -> None:
    """HumanInTheLoop and ToolCallLimit act on the model-emitted name and have already run — repairing
    into a gated or call-limited tool would execute it with no approval prompt and no slot taken."""
    caplog.set_level(logging.WARNING)
    mw = ToolNameRepairMiddleware([file_read], protected_names=frozenset({"file_read"}))
    request = _request("read_file")
    assert _run(mw, request) is request
    assert "protected (confirmation-gated or call-limited) tool 'file_read'" in caplog.text


def test_repairs_into_unprotected_tool_when_other_tools_are_protected() -> None:
    mw = ToolNameRepairMiddleware([file_read, repo_search], protected_names=frozenset({"repo_search"}))
    assert _run(mw, _request("read_file")).tool is file_read


def test_repair_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    mw = ToolNameRepairMiddleware([file_read])
    _run(mw, _request("read_file"))
    assert "model called 'read_file'; executing bound tool 'file_read'" in caplog.text


async def test_async_path_repairs_too() -> None:
    mw = ToolNameRepairMiddleware([file_read])
    seen: list[_Request] = []

    async def handler(req: _Request) -> _Request:
        seen.append(req)
        return req

    await mw.awrap_tool_call(_request("read_file"), handler)
    assert seen[0].tool_call["name"] == "file_read"
    assert seen[0].tool is file_read
