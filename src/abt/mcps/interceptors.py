"""MCP tool output filesystem offloading.

MCP tool results whose combined text content exceeds ``config.min_offload_chars`` are written
to /workspace/mcp_outputs/<tool>_<hex8>.{json,txt} and a pointer message is
returned so the agent reads the file lazily with read_file / grep.  Responses
below the threshold are passed through unchanged.

Set ``min_offload_chars`` under ``config:`` in ``abt.yaml`` to tune
the threshold (default: 4 000 chars). The effective value is read when the
interceptor is constructed, not at import time.

The target directory is resolved at *call time* from :data:`~abt.infra.io.workspace.agent_run_dir_var`
so a single cached interceptor instance routes writes to the correct per-run
subdirectory across multiple agent invocations.

"""

import uuid
from typing import Any

from abt.infra.io.path_sanitize import safe_path_segment
from abt.infra.io.workspace import get_agent_run_dir
from abt.log import get_logger

logger = get_logger(__name__)


class FilesystemOffloadInterceptor:
    """Offloads large MCP text results to disk and returns a pointer message.

    Applied per tool by :meth:`wrap` at load time (``langchain.mcp`` has no interceptor hook).
    Non-text content blocks are always preserved so downstream consumers never lose structured
    data. Results whose combined text is shorter than ``min_chars`` pass through untouched.

    The write target is resolved from :func:`~abt.infra.io.workspace.get_agent_run_dir`
    at call time, so a single instance (e.g. cached with its tools) automatically
    writes to the correct per-run directory when the orchestrator rotates
    :data:`~abt.infra.io.workspace.agent_run_dir_var`.
    """

    def __init__(self, min_chars: int | None = None) -> None:
        if min_chars is not None:
            self.min_chars = min_chars
        else:
            from abt.runtime.effective_config import resolve_effective_mcp_settings

            self.min_chars = resolve_effective_mcp_settings().min_offload_chars

    def wrap(self, tool: Any) -> Any:
        """Route *tool*'s results, and its server-reported errors, through the offload; return *tool*."""
        original = getattr(tool, "coroutine", None)
        if original is None or getattr(original, "_abt_offload", False):
            return tool  # not an MCP-converted tool, or already wrapped (a cached tool passed through again)

        async def _call(**arguments: Any) -> Any:
            return self.offload(tool.name, await original(**arguments))

        _call._abt_offload = True  # type: ignore[attr-defined]
        tool.coroutine = _call

        # An `isError` result is raised, not returned, and the tool's error handler turns it into the
        # failed ToolMessage the model sees: offload that too, or a huge error body floods the context.
        handler = getattr(tool, "handle_tool_error", None)
        if callable(handler):

            def _handle(error: Exception) -> Any:
                handled = handler(error)
                if isinstance(handled, list):
                    return self._offloaded(tool.name, handled) or handled
                return handled

            tool.handle_tool_error = _handle
        return tool

    def offload(self, name: str, result: Any) -> Any:
        """Replace an over-threshold ``(content_blocks, artifact)`` result with a pointer to a written file."""
        if not (isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], list)):
            return result
        pointer_blocks = self._offloaded(name, result[0])
        return (pointer_blocks, None) if pointer_blocks else result

    def _offloaded(self, name: str, content: list[Any]) -> list[Any] | None:
        """Pointer blocks (plus any non-text blocks) if *content*'s text is over the threshold, else ``None``."""
        full_text = "".join(b["text"] for b in content if _is_text(b))
        if not full_text or len(full_text) < self.min_chars:
            return None

        run_dir = get_agent_run_dir()
        out_dir = run_dir / "mcp_outputs"
        out_dir.mkdir(parents=True, exist_ok=True)
        safe_name = safe_path_segment(name or "tool")
        if safe_name == "_":
            safe_name = "tool"
        suffix = ".json" if full_text.lstrip().startswith(("[", "{")) else ".txt"
        filename = f"{safe_name}_{uuid.uuid4().hex[:8]}{suffix}"
        (out_dir / filename).write_text(full_text, encoding="utf-8", errors="replace")

        virtual_path = f"/workspace/mcp_outputs/{filename}"
        logger.info("[FS_OFFLOAD] %s -> %s (%d chars)", name, virtual_path, len(full_text))
        pointer = "\n".join(
            [
                f"[OUTPUT OFFLOADED — {len(full_text):,} chars]",
                f"Full `{name}` response written to: {virtual_path}",
                "",
                f'read_file("{virtual_path}") — read in pages (2,000 lines at a time)',
                f'grep(pattern="...", path="{virtual_path}") — search inside the file',
            ]
        )
        # Preserve any non-text content blocks so downstream consumers don't lose data.
        return [{"type": "text", "text": pointer}, *(b for b in content if not _is_text(b))]


def _is_text(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
