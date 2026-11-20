"""Message collapse (experimental): bridge to langchain-collapse.

The one message-collapse implementation in abt.
Declared before ``compaction`` so the message list is trimmed before summarisation decides
whether to fire.

See docs/guides/collapse.md for user-facing documentation.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from abt.infra._middleware_bridge import MiddlewareSettings, bare_tool_names
from abt.infra.extras import install_command
from abt.log import get_logger

logger = get_logger(__name__)

try:
    from langchain_collapse import CollapseMiddleware

    _COLLAPSE_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via monkeypatch in tests
    _COLLAPSE_AVAILABLE = False
    CollapseMiddleware = None  # type: ignore[misc, assignment]


class CollapseSettings(MiddlewareSettings):
    """Declared ``collapse`` middleware config."""

    #: Tool names whose consecutive calls collapse. ``<server>__<tool>`` specs match on the bare
    #: tool name (that is what tool calls carry). Unset = langchain-collapse defaults
    #: (read_file, grep, glob, web_search).
    collapse_tools: list[str] | None = None
    #: Minimum consecutive tool-call pairs that form a collapsible group (langchain-collapse needs >= 2).
    min_group_size: int = Field(2, ge=2)

    @property
    def bare_collapse_tools(self) -> frozenset[str] | None:
        return self.resolve_collapse_tools(None)

    def resolve_collapse_tools(self, bound: frozenset[str] | None) -> frozenset[str] | None:
        """Names tool calls carry for ``collapse_tools``; *bound* lets spec-style keys match the bound tools."""
        if not self.collapse_tools:
            return None
        return bare_tool_names(self.collapse_tools, label="collapse.collapse_tools", bound=bound)


def build_collapse_middleware(settings: CollapseSettings, *, tool_names: frozenset[str] | None = None) -> list[Any]:
    """Instantiate langchain-collapse middleware for LangChain / Deep Agents.

    Returns an empty list (with a warning) when the optional package is not
    installed so that agent creation does not hard-fail.
    """
    if not _COLLAPSE_AVAILABLE:
        logger.warning(
            "Message collapse is configured but langchain-collapse is not installed. Install with: %s",
            install_command("collapse"),
        )
        return []
    return [
        CollapseMiddleware(
            collapse_tools=settings.resolve_collapse_tools(tool_names),
            min_group_size=settings.min_group_size,
        ),
    ]
