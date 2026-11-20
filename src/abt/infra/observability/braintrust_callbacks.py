"""Optional Braintrust LangChain tracing — lazy, env-gated, one span per workflow run."""

from __future__ import annotations

import functools
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from abt.infra.exception_root_cause import error_summary
from abt.infra.extras import install_command
from abt.infra.observability.config import braintrust_project, is_braintrust_enabled
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass
class _BraintrustInit:
    logger_ready: bool = False
    import_failed: bool = False
    logger_kwarg_unsupported: bool = False


_init = _BraintrustInit()
_init_lock = threading.Lock()

# Published by `braintrust_workflow_span_scope` for the lifetime of one `abt dispatch` run, so
# every agent stream underneath nests under one trace instead of starting its own root span.
# Never set outside that scope, so `abt run` (single agent, no dispatch) is unaffected.
_workflow_span_var: ContextVar[Any | None] = ContextVar("abt_braintrust_workflow_span", default=None)


def reset_braintrust_for_tests() -> None:
    with _init_lock:
        _init.logger_ready = False
        _init.import_failed = False
        _init.logger_kwarg_unsupported = False
    _workflow_span_var.set(None)


def _ensure_braintrust_ready() -> tuple[Any, Any] | None:
    """Import braintrust and initialize its logger once.

    Returns ``(braintrust_module, BraintrustCallbackHandler)``, or ``None`` when the package
    isn't installed (warns once on the first failure; every later call short-circuits).
    """
    with _init_lock:
        if _init.import_failed:
            return None
        try:
            import braintrust
            from braintrust.integrations.langchain import BraintrustCallbackHandler
        except ImportError:
            _init.import_failed = True
            logger.warning(
                "BRAINTRUST_API_KEY is set but braintrust is not installed. Install with: %s",
                install_command("braintrust"),
            )
            return None
        if not _init.logger_ready:
            braintrust.init_logger(project=braintrust_project())
            _enable_mcp_tracing()
            _init.logger_ready = True
    return braintrust, BraintrustCallbackHandler


def _enable_mcp_tracing() -> None:
    """Add a span per MCP client round trip; tracing is optional, so a failure here only costs those spans.

    Client side only: abt never hosts an MCP server. Payloads stay off because the LangChain tool span
    already carries the arguments and result.
    """
    try:
        from braintrust.integrations import MCPIntegration

        enabled = MCPIntegration.setup(client=True, server=False, capture_content=False)
    except Exception:
        logger.warning("Braintrust MCP tracing could not be enabled; MCP calls get no spans", exc_info=True)
        return
    if not enabled:
        logger.warning("Braintrust MCP tracing is unavailable for the installed `mcp` version; MCP calls get no spans")


_ERROR_CALLBACKS = ("on_llm_error", "on_chain_error", "on_tool_error", "on_retriever_error")


def _with_unwrapped_errors(handler: Any) -> Any:
    """Make *handler* log an ``ExceptionGroup``'s root cause as the span error (see :func:`error_summary`).

    Braintrust logs ``str(error)`` as the span error, so without this a tool's plain HTTP 502
    shows up as ``unhandled errors in a TaskGroup (1 sub-exception)`` — the model sees the real
    cause (``format_tool_error``), the trace doesn't. Plain errors pass through untouched.
    """
    for name in _ERROR_CALLBACKS:
        original = getattr(handler, name, None)
        if original is None:  # a braintrust release that drops a callback must not break tracing
            continue

        @functools.wraps(original)
        def _callback(error: BaseException, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            if isinstance(error, BaseExceptionGroup):
                error = Exception(error_summary(error))
            return _original(error, *args, **kwargs)

        setattr(handler, name, _callback)
    return handler


def get_braintrust_callback() -> Any | None:
    """Return a fresh :class:`BraintrustCallbackHandler`, or ``None`` when unavailable.

    Parented to the span opened by :func:`braintrust_workflow_span_scope` when one is active, so
    every agent in one ``abt dispatch`` run nests under a single trace instead of each starting
    its own root span.
    """
    if not is_braintrust_enabled():
        return None
    ready = _ensure_braintrust_ready()
    if ready is None:
        return None
    _braintrust, handler_cls = ready
    parent_span = _workflow_span_var.get()
    if parent_span is not None and not _init.logger_kwarg_unsupported:
        try:
            return _with_unwrapped_errors(handler_cls(logger=parent_span))
        except TypeError:
            # An installed `braintrust` version whose `BraintrustCallbackHandler` doesn't
            # accept `logger` — fall back to unparented rather than break tracing outright.
            # Warn once; every later agent stream in this process just skips the attempt.
            _init.logger_kwarg_unsupported = True
            logger.warning(
                "installed braintrust.integrations.langchain.BraintrustCallbackHandler does not "
                "accept a `logger` parent span; agents will not be grouped under one workflow span"
            )
    return _with_unwrapped_errors(handler_cls())


@contextmanager
def braintrust_workflow_span_scope(name: str, *, tags: Sequence[str] | None = None) -> Iterator[None]:
    """Open one Braintrust root span named *name* for one ``abt dispatch`` run.

    Every :func:`get_braintrust_callback` call made while this scope is active returns a
    handler parented to the span, so all of a dispatch run's agents nest under one trace.
    *tags* is forwarded to the span itself (used only when workflow tags_inherit is disabled —
    see ``coordinator.py::_with_run_lifecycle``; the enabled path merges tags into every node
    instead and never sets this). No-op when Braintrust isn't enabled or the package isn't
    installed — mirrors :func:`get_braintrust_callback`'s own guard exactly.
    """
    if not is_braintrust_enabled():
        yield
        return
    ready = _ensure_braintrust_ready()
    if ready is None:
        yield
        return
    braintrust_mod, _handler_cls = ready
    with braintrust_mod.start_span(name=name, tags=tags) as span:
        token = _workflow_span_var.set(span)
        try:
            yield
        finally:
            _workflow_span_var.reset(token)
