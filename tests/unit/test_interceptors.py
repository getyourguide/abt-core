"""Unit tests for MCP filesystem offload (``FilesystemOffloadInterceptor.wrap``)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.tools import StructuredTool

from abt.infra.io.workspace import agent_run_dir_var
from abt.mcps.interceptors import FilesystemOffloadInterceptor


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool(result: Any, *, name: str = "tool_name") -> StructuredTool:
    """A tool shaped like ``langchain.mcp.as_langchain_tool``'s: ``(content blocks, artifact)``."""

    async def _call(**_: Any) -> Any:
        return result

    return StructuredTool(
        name=name,
        description="d",
        args_schema={"type": "object", "properties": {}},
        coroutine=_call,
        response_format="content_and_artifact",
    )


@pytest.fixture
def run_dir(tmp_path: Path):
    token = agent_run_dir_var.set(tmp_path)
    yield tmp_path
    agent_run_dir_var.reset(token)


async def test_short_text_passes_through_untouched(run_dir: Path) -> None:
    tool = FilesystemOffloadInterceptor(min_chars=999).wrap(_tool(([_text("short")], {"structured_content": 1})))

    message = await tool.ainvoke({"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"})

    assert message.content == [_text("short")]
    assert message.artifact == {"structured_content": 1}
    assert not (run_dir / "mcp_outputs").exists()


async def test_non_tuple_result_passes_through(run_dir: Path) -> None:
    interceptor = FilesystemOffloadInterceptor(min_chars=1)

    assert interceptor.offload("t", {"ok": True}) == {"ok": True}
    assert not (run_dir / "mcp_outputs").exists()


async def test_large_text_is_written_and_replaced_by_pointer(run_dir: Path, monkeypatch) -> None:
    payload = '{"a": 1}'
    monkeypatch.setattr("abt.mcps.interceptors.uuid.uuid4", lambda: SimpleNamespace(hex="deadbeefcafebabe"))
    tool = FilesystemOffloadInterceptor(min_chars=3).wrap(_tool(([_text(payload)], {"structured_content": payload})))

    message = await tool.ainvoke({"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"})

    pointer = message.content[0]["text"]
    assert "/workspace/mcp_outputs/tool_name_deadbeef.json" in pointer  # flat path, no run_id sub-directory
    assert (run_dir / "mcp_outputs" / "tool_name_deadbeef.json").read_text() == payload
    assert message.artifact is None  # the artifact would carry the same bulk the pointer replaces


async def test_non_text_blocks_survive_offload(run_dir: Path) -> None:
    image = {"type": "image", "base64": "AAAA", "mime_type": "image/png"}
    tool = FilesystemOffloadInterceptor(min_chars=3).wrap(_tool(([_text("x" * 50), image], None)))

    message = await tool.ainvoke({"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"})

    assert "OUTPUT OFFLOADED" in message.content[0]["text"]
    assert message.content[1] == image


async def test_multiple_text_blocks_are_joined_for_the_threshold_and_the_file(run_dir: Path) -> None:
    tool = FilesystemOffloadInterceptor(min_chars=10).wrap(_tool(([_text("aaaaaa"), _text("bbbbbb")], None)))

    await tool.ainvoke({"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"})

    [written] = (run_dir / "mcp_outputs").iterdir()
    assert written.suffix == ".txt"
    assert written.read_text() == "aaaaaabbbbbb"


async def test_run_dir_is_read_at_call_time(tmp_path: Path) -> None:
    """A cached, wrapped tool must write into whichever per-run dir is current when it is *called*."""
    run_a, run_b = tmp_path / "run_a", tmp_path / "run_b"
    run_a.mkdir()
    run_b.mkdir()
    tool = FilesystemOffloadInterceptor(min_chars=3).wrap(_tool(([_text('{"x": 1}')], None)))
    call = {"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"}

    for directory in (run_a, run_b):
        token = agent_run_dir_var.set(directory)
        try:
            await tool.ainvoke(call)
        finally:
            agent_run_dir_var.reset(token)

    files_a = {f.name for f in (run_a / "mcp_outputs").iterdir()}
    files_b = {f.name for f in (run_b / "mcp_outputs").iterdir()}
    assert len(files_a) == len(files_b) == 1
    assert files_a.isdisjoint(files_b)


async def test_tool_name_is_sanitized_for_the_filename(run_dir: Path) -> None:
    tool = FilesystemOffloadInterceptor(min_chars=3).wrap(_tool(([_text('{"a": 1}')], None), name="../evil/tool"))

    message = await tool.ainvoke({"type": "tool_call", "name": "../evil/tool", "args": {}, "id": "1"})

    vpath = re.search(r"written to: (/workspace/[^\s]+)", message.content[0]["text"]).group(1)
    assert "../" not in vpath
    assert len(list((run_dir / "mcp_outputs").iterdir())) == 1
    assert not (run_dir / "evil").exists()


def test_tool_without_async_entrypoint_is_returned_unchanged() -> None:
    tool = SimpleNamespace(name="sync_only", coroutine=None)

    assert FilesystemOffloadInterceptor(min_chars=1).wrap(tool) is tool
    assert tool.coroutine is None


async def test_error_handler_output_is_offloaded_and_small_errors_are_untouched(run_dir: Path) -> None:
    from langchain_core.tools import ToolException

    calls: list[Exception] = []

    def handler(error: Exception) -> list[dict[str, Any]]:
        calls.append(error)
        return [_text(str(error))]

    tool = _tool(([_text("ok")], None))
    tool.handle_tool_error = handler
    FilesystemOffloadInterceptor(min_chars=50).wrap(tool)

    small = tool.handle_tool_error(ToolException("short"))
    big = tool.handle_tool_error(ToolException("x" * 80))

    assert small == [_text("short")]
    assert "OUTPUT OFFLOADED" in big[0]["text"]
    assert len(calls) == 2  # the original handler still decides what an error looks like


async def test_non_list_error_handler_output_passes_through(run_dir: Path) -> None:
    tool = _tool(([_text("ok")], None))
    tool.handle_tool_error = lambda error: "plain string message"
    FilesystemOffloadInterceptor(min_chars=1).wrap(tool)

    assert tool.handle_tool_error(Exception("boom")) == "plain string message"


async def test_wrapping_twice_does_not_offload_twice(run_dir: Path) -> None:
    """A cached tool passed through ``wrap`` again must stay wrapped exactly once."""
    interceptor = FilesystemOffloadInterceptor(min_chars=3)
    tool = interceptor.wrap(_tool(([_text('{"a": 1}')], None)))
    wrapped_once = tool.coroutine

    assert interceptor.wrap(tool).coroutine is wrapped_once
    await tool.ainvoke({"type": "tool_call", "name": "tool_name", "args": {}, "id": "1"})
    assert len(list((run_dir / "mcp_outputs").iterdir())) == 1
