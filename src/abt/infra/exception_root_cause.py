"""Walk ExceptionGroup/cause/context chains down to the innermost actionable error."""

from __future__ import annotations

import asyncio

from abt.infra.redaction import redact_sensitive_text


def _is_taskgroup_cleanup_noise(exc: BaseException) -> bool:
    """anyio TaskGroup teardown raises these alongside the real failure; never the actual cause."""
    if isinstance(exc, asyncio.CancelledError):
        return True
    return isinstance(exc, RuntimeError) and "no running event loop" in str(exc).lower()


def _flatten_exception_group(group: BaseExceptionGroup) -> list[BaseException]:
    leaves: list[BaseException] = []
    for sub in group.exceptions:
        if isinstance(sub, BaseExceptionGroup):
            leaves.extend(_flatten_exception_group(sub))
        else:
            leaves.append(sub)
    return leaves


def _walk_cause_chain(exc: BaseException) -> list[BaseException]:
    """`exc` followed down its __cause__/__context__ links, outermost first."""
    chain = [exc]
    seen = {id(exc)}
    current = exc
    while True:
        nxt = (
            current.__cause__
            if current.__cause__ is not None
            else current.__context__
            if current.__context__ is not None and not current.__suppress_context__
            else None
        )
        if nxt is None or id(nxt) in seen:
            return chain
        chain.append(nxt)
        seen.add(id(nxt))
        current = nxt


def _last_actionable(chain: list[BaseException]) -> BaseException:
    """Deepest exception in `chain` that isn't TaskGroup teardown noise, else the innermost one."""
    return next((e for e in reversed(chain) if not _is_taskgroup_cleanup_noise(e)), chain[-1])


def extract_root_cause(exc: BaseException) -> BaseException:
    """Walk ExceptionGroup/cause/context chains to the innermost actionable error.

    A stray ``RuntimeError("no running event loop")`` or ``CancelledError`` from
    anyio TaskGroup teardown can end up as the true innermost link in an
    otherwise-unrelated __context__ chain — ahead of the real failure (e.g. an
    httpx 401/403 or 502) that triggered the teardown in the first place. Naively
    walking to the innermost exception would report the noise instead, so at
    each step we prefer the deepest *non-noise* exception and only fall back
    to the innermost one when the whole chain is noise.
    """
    seen: set[int] = set()
    while id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, BaseExceptionGroup) and exc.exceptions:
            candidate = _last_actionable(_flatten_exception_group(exc))
        else:
            candidate = _last_actionable(_walk_cause_chain(exc))
        if candidate is exc:
            break
        exc = candidate
    return exc


#: Cap for :func:`error_summary` — enough for a status line and URL, not an HTML error page.
_MAX_SUMMARY_CHARS = 500


def error_summary(exc: BaseException) -> str:
    """One-line, redacted text for logs and trace spans.

    A plain exception is ``str(exc)``. An ``ExceptionGroup`` — what every MCP tool failure is,
    since the adapter runs calls in an anyio ``TaskGroup`` — is reduced to its root cause as
    ``Type: message``; ``str(group)`` is only ``unhandled errors in a TaskGroup (1 sub-exception)``.
    """
    root = extract_root_cause(exc) if isinstance(exc, BaseExceptionGroup) else exc
    if isinstance(root, asyncio.CancelledError) and not any(isinstance(arg, str) for arg in root.args):
        # LangGraph cancels in-flight tasks with a bare `object()` sentinel as the message, whose `str()` is a
        # memory address that says nothing about why the call ended.
        return "CancelledError: the call was cancelled before it completed"
    if isinstance(exc, BaseExceptionGroup):
        text = " ".join(str(root).split())
        text = f"{type(root).__name__}: {text}" if text else type(root).__name__
    else:
        text = str(exc)
    text = redact_sensitive_text(text)
    return text if len(text) <= _MAX_SUMMARY_CHARS else text[:_MAX_SUMMARY_CHARS] + "… (truncated)"
