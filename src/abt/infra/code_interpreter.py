"""Code-interpreter middleware bridge (experimental): wraps langchain-quickjs.

Gives agents a sandboxed QuickJS JavaScript REPL so they can execute code,
do data transforms, and call programmatic tools without leaving the Python
process.  Requires the ``quickjs`` extra::

    uv sync --extra quickjs
    # or
    uv pip install 'abt-core[quickjs] @ git+https://github.com/getyourguide/abt-core.git'

See docs/guides/code-interpreter.md for user-facing documentation.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, PositiveInt

from abt.infra._middleware_bridge import MiddlewareSettings, OptionalText, bare_tool_names
from abt.infra.extras import install_command
from abt.log import get_logger
from abt.secrets import resolve_value

logger = get_logger(__name__)

try:
    from langchain_quickjs.middleware import CodeInterpreterMiddleware

    _CODE_INTERPRETER_AVAILABLE = True
except ImportError:  # pragma: no cover - exercised via monkeypatch in tests
    _CODE_INTERPRETER_AVAILABLE = False
    CodeInterpreterMiddleware = None  # type: ignore[misc, assignment]


def _zero_is_none(value: Any) -> Any:
    return None if value == 0 else value


class CodeInterpreterSettings(MiddlewareSettings):
    """Declared ``code_interpreter`` config.

    Fields map 1-to-1 to :class:`langchain_quickjs.middleware.CodeInterpreterMiddleware`
    constructor parameters, except ``ptc``, which YAML can only express as ``bool`` or a list of
    tool names (``BaseTool`` instances go through ``extra_ptc_tools=`` on
    :func:`build_code_interpreter_middleware`), and ``snapshot_signing_key``, which is resolved
    from ``{{ env_var('NAME') }}`` / secret refs at build time.
    """

    #: Maximum heap memory the QuickJS VM may allocate (bytes). Default: 64 MiB.
    memory_limit: int = Field(67_108_864, ge=1)
    #: Wall-clock seconds any single ``eval`` call may run.
    timeout: float = Field(5.0, ge=0)
    #: Maximum programmatic tool calls (PTC) per ``eval`` call. ``null``/``0`` = unlimited.
    max_ptc_calls: Annotated[PositiveInt | None, BeforeValidator(_zero_is_none)] = 256
    #: Name the agent sees for the code-execution tool.
    tool_name: str = Field("eval", min_length=1)
    #: Truncate evaluation results to this many characters.
    max_result_chars: int = Field(4_000, ge=1)
    #: Whether ``console.log`` output is captured and returned.
    capture_console: bool = True
    #: Exposes a top-level ``task(...)`` JS global for dynamic subagent dispatch. Calls made this
    #: way run inside an already-approved ``eval`` and do not trigger per-dispatch HITL approval
    #: (same caveat as PTC).
    subagents: bool = True
    #: REPL persistence: ``thread`` across calls and turns, ``turn`` within a turn, ``call`` fresh.
    mode: Literal["thread", "turn", "call"] = "thread"
    #: Maximum snapshot size in bytes. ``null``/``0`` = upstream default (equals ``memory_limit``).
    max_snapshot_bytes: Annotated[PositiveInt | None, BeforeValidator(_zero_is_none)] = None
    #: HMAC-SHA256 key (reference) used to sign persisted REPL snapshots in ``thread`` mode.
    snapshot_signing_key: OptionalText = None
    #: ``true`` exposes every agent tool in the REPL as ``tools.<name>()``; a list exposes that
    #: subset (entries match bound tools the same way ``tools:`` entries do).
    ptc: bool | list[str] = False

    @property
    def ptc_all(self) -> bool:
        return self.ptc is True

    @property
    def ptc_tools(self) -> frozenset[str] | None:
        return self.resolve_ptc_tools(None)

    def resolve_ptc_tools(self, bound: frozenset[str] | None) -> frozenset[str] | None:
        """Names ``ptc`` selects; *bound* lets ``tools:``-style entries match the agent's bound tools
        (MCP camelCase specs such as ``server__getAlerts`` bind as ``get_alerts``)."""
        if isinstance(self.ptc, bool):
            return None
        return bare_tool_names(self.ptc, label="code_interpreter ptc", bound=bound)

    def signing_key_bytes(self) -> bytes | None:
        if not self.snapshot_signing_key:
            return None
        resolved = resolve_value(self.snapshot_signing_key)
        return resolved.encode("utf-8") if resolved else None


def _resolve_ptc(
    settings: CodeInterpreterSettings,
    *,
    tool_names: frozenset[str] | None,
    limited_tool_names: frozenset[str] | None,
    gated_tool_names: frozenset[str] | None,
    extra_ptc_tools: list[Any] | None,
) -> list[Any] | None:
    """Merge YAML-resolved tool names with SDK-supplied ``BaseTool`` instances into upstream's
    ``ptc`` shape. Only ever returns ``list[str | BaseTool] | None`` — ``ptc_all``/``ptc_tools``
    are always resolved to concrete names/instances here, never forwarded as a bare ``bool``.

    A tool in *limited_tool_names* stays out: ``tools.*`` calls skip ``ToolNode``, so its
    ``tool_call_limit`` would never count them. A tool in *gated_tool_names* stays out too: ``tools.*``
    calls skip the approval gate, so one approved ``eval`` would run it with no human decision."""
    resolved: list[Any] = []
    available = tool_names or frozenset()
    limited = limited_tool_names or frozenset()
    gated = gated_tool_names or frozenset()
    if settings.ptc_all:
        selected = sorted(available)
    else:
        selected = []
        for name in sorted(settings.resolve_ptc_tools(available) or ()):
            if name in available:
                selected.append(name)
            else:
                logger.warning(
                    "code_interpreter ptc: tool %r is not one of the agent's tools — skipping",
                    name,
                )
    for name in selected:
        if name in gated:
            logger.warning(
                "code_interpreter ptc: tool %r requires confirmation, which calls made through tools.* skip "
                "— not exposing it in the REPL (the agent can still call it directly)",
                name,
            )
        elif name in limited:
            logger.warning(
                "code_interpreter ptc: tool %r has a tool_call_limit, which calls made through tools.* skip "
                "— not exposing it in the REPL (the agent can still call it directly)",
                name,
            )
        else:
            resolved.append(name)
    if extra_ptc_tools:
        resolved.extend(extra_ptc_tools)
    if not resolved:
        return None
    return resolved


def build_code_interpreter_middleware(
    settings: CodeInterpreterSettings,
    *,
    tool_names: frozenset[str] | None = None,
    limited_tool_names: frozenset[str] | None = None,
    gated_tool_names: frozenset[str] | None = None,
    extra_ptc_tools: list[Any] | None = None,
) -> list[Any]:
    """Instantiate CodeInterpreterMiddleware for LangChain / Deep Agents.

    ``tool_names`` is the agent's own bound tool names (used to resolve ``ptc: true`` /
    ``ptc: [...]`` from YAML). ``limited_tool_names`` are the bound tools that have a
    ``tool_call_limit``; ``gated_tool_names`` are those that require confirmation. Neither is exposed through ``ptc``.
    ``extra_ptc_tools`` lets an SDK caller expose ``BaseTool`` instances that aren't bound to the agent at all — the one case YAML can't express.
    """
    if not _CODE_INTERPRETER_AVAILABLE:
        logger.warning(
            "Code interpreter is configured but langchain-quickjs is not installed. Install with: %s",
            install_command("quickjs"),
        )
        return []

    ptc = _resolve_ptc(
        settings,
        tool_names=tool_names,
        limited_tool_names=limited_tool_names,
        gated_tool_names=gated_tool_names,
        extra_ptc_tools=extra_ptc_tools,
    )

    mw = CodeInterpreterMiddleware(
        memory_limit=settings.memory_limit,
        timeout=settings.timeout,
        max_ptc_calls=settings.max_ptc_calls,
        tool_name=settings.tool_name,
        max_result_chars=settings.max_result_chars,
        capture_console=settings.capture_console,
        subagents=settings.subagents,
        mode=settings.mode,
        max_snapshot_bytes=settings.max_snapshot_bytes,
        snapshot_signing_key=settings.signing_key_bytes(),
        ptc=ptc,
    )
    return [mw]
