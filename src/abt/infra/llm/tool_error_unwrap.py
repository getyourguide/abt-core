"""Unwrap opaque ExceptionGroup errors into actionable tool error messages.

When MCP tools are invoked via asyncio.TaskGroup, transient failures (HTTP 502,
timeouts, connection resets) surface as ``ExceptionGroup("unhandled errors in a
TaskGroup (1 sub-exception)")`` — which is meaningless to the LLM.  This module
provides :func:`build_tool_error_middleware`, a ``wrap_tool_call`` middleware that
extracts the root cause and formats a clear, actionable error message.
"""

from __future__ import annotations

from typing import Any

from abt.infra.exception_root_cause import extract_root_cause
from abt.infra.redaction import redact_sensitive_text


def format_tool_error(exc: Exception) -> str:
    """Format an exception into a clear, actionable error message for the LLM.

    Unwraps ExceptionGroup to the root cause, then classifies the error
    (HTTP status, timeout, connection) and returns guidance on what to do next.

    """
    root = extract_root_cause(exc)
    return _format_single_exception(root)


def is_transient_failure(exc: Exception) -> bool:
    """Whether *exc* is a failure that clears by itself: a 5xx, 408/429, a timeout or a dropped connection.

    Mirrors the classes :func:`format_tool_error` words as transient, so a caller can tell them from a
    4xx or a bad-argument error, where repeating or giving up is the wrong advice.
    """
    root = extract_root_cause(exc)
    status = _extract_http_status(root)
    if status:
        return status[0] >= 500 or status[0] in (408, 429)
    text = f"{type(root).__name__} {root}".lower()
    return "timeout" in text or "connect" in text


def _format_single_exception(exc: BaseException) -> str:
    """Produce an LLM-friendly error message from a single exception."""
    exc_type = type(exc).__name__
    exc_msg = str(exc).strip()
    detail = _error_detail(exc)

    http_status = _extract_http_status(exc)
    if http_status:
        code, phrase = http_status
        if 500 <= code < 600:
            return (
                f"Tool failed: HTTP {code} {phrase} (server error). "
                "This is a transient issue — the external service is temporarily unavailable. "
                f"Try a different approach or skip this data source.{detail}"
            )
        if code == 429:
            return (
                f"Tool failed: HTTP {code} {phrase} (rate limited). "
                "The service is throttling requests. Use a different tool or "
                f"reduce request frequency.{detail}"
            )
        if 400 <= code < 500:
            return (
                f"Tool failed: HTTP {code} {phrase} (client error). "
                "The service rejected the request — repeating it unchanged will fail the same way. "
                f"Correct the call, or try a different tool.{detail}"
            )
        return f"Tool failed: HTTP {code} {phrase}.{detail}"

    if "timeout" in exc_type.lower() or "timeout" in exc_msg.lower():
        return (
            f"Tool failed: request timed out ({exc_type}). "
            f"The external service did not respond in time. Try a different approach.{detail}"
        )

    if "connection" in exc_type.lower() or "connect" in exc_msg.lower():
        return (
            f"Tool failed: connection error ({exc_type}). "
            f"Could not reach the external service. Try a different data source.{detail}"
        )

    if exc_msg:
        # Unclassified failures replay the exception text verbatim, so it gets the same redaction
        # as a `Details:` clause — an auth error is just as likely to echo the rejected credential.
        return f"Tool failed ({exc_type}): {redact_sensitive_text(exc_msg)}"
    return f"Tool failed: {exc_type}"


#: How much of a failed response to replay. A 4xx body that names the offending field
#: (Bedrock's ``ValidationException``, a JSON API's ``errors[]``) is well under this; an HTML
#: error page or a stack-trace-shaped 500 body is not, and the tail of one is worth nothing to
#: the model while costing it context on every retry.
_MAX_DETAIL_CHARS = 500


def _error_detail(exc: BaseException) -> str:
    """Return the failure's own text as a trailing ``Details:`` clause (empty when there is none).

    The classification sentences above say what *kind* of failure this is; only this says what
    actually went wrong. For a 4xx it is the sole actionable content — dropping it leaves the
    model retrying blind (an agent burned two retries per call and then reported
    the opaque failure to the user).
    """
    # Strip each candidate before choosing, not after: a body of pure whitespace is truthy, and
    # picking it would suppress an exception message that did have something to say.
    text = _response_body(exc).strip() or str(exc).strip()
    if not text:
        return ""
    # Bodies arrive pretty-printed or HTML-wrapped; the model gains nothing from the whitespace
    # and this keeps the truncation budget spent on content.
    collapsed = " ".join(text.split())
    # A failed response is an output surface like any other. Its body reaches the model's context, the
    # conversation artifact, and whatever the agent's exposures post — and a 401/403 body is
    # exactly where a service echoes back the credential it rejected. Redact before truncating,
    # so masking can't be what pushes content past the cap.
    redacted = redact_sensitive_text(collapsed)
    if len(redacted) > _MAX_DETAIL_CHARS:
        redacted = redacted[:_MAX_DETAIL_CHARS] + "… (truncated)"
    return f" Details: {redacted}"


def _response_body(exc: BaseException) -> str:
    """Return the failed response's body text, or ``""`` when there isn't one we can read.

    ``httpx.HTTPStatusError``'s own message is only the status line and URL — the part that
    names the bad field lives in ``response.text``, which is why the body is preferred over
    ``str(exc)`` (that preference lives in :func:`_error_detail`). Reading it can raise (a
    streamed response that was never read) or return a non-``str`` (an ``aiohttp`` coroutine
    method, a test double's auto-attribute); neither is worth failing error formatting over, so
    both yield ``""`` and let the caller fall back.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        text = response.text
    except Exception:  # any read failure just means "no body available"
        return ""
    return text if isinstance(text, str) else ""


def _extract_http_status(exc: BaseException) -> tuple[int, str] | None:
    """Extract HTTP status code from structured exception attributes.

    Real HTTP exceptions (httpx.HTTPStatusError, aiohttp.ClientResponseError, etc.)
    always carry the status code as a typed attribute — no string parsing needed.
    """
    # httpx.HTTPStatusError: exc.response.status_code + exc.response.reason_phrase
    response = getattr(exc, "response", None)
    if response is not None:
        code = getattr(response, "status_code", None)
        if isinstance(code, int) and 100 <= code < 600:
            phrase = getattr(response, "reason_phrase", "") or ""
            return code, str(phrase) or _status_phrase(code)

    # aiohttp.ClientResponseError: exc.status + exc.message
    # requests.HTTPError: exc.response.status_code (same as httpx pattern above)
    for attr in ("status_code", "status", "code"):
        code = getattr(exc, attr, None)
        if isinstance(code, int) and 100 <= code < 600:
            phrase = getattr(exc, "message", "") or getattr(exc, "reason", "") or ""
            return code, str(phrase) or _status_phrase(code)

    return None


_STATUS_PHRASES = {
    400: "Bad Request",
    401: "Unauthorized",
    403: "Forbidden",
    404: "Not Found",
    408: "Request Timeout",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}


def _status_phrase(code: int) -> str:
    """Minimal status phrase lookup for common codes."""
    return _STATUS_PHRASES.get(code, "")


def build_tool_error_middleware() -> Any:
    """LangChain ``ToolErrorMiddleware`` that renders every tool exception via :func:`format_tool_error`.

    Installed as the **outermost** tool wrapper (see
    :func:`abt.runtime.agent_factory._assemble_middleware`), so it formats errors raised
    by the tool itself *and* by every inner ``wrap_tool_call`` middleware (``tool_retry`` with
    ``on_failure: error`` re-raises into it; with ``continue`` it calls :func:`format_tool_error` itself). Interrupts and ``Command`` hand-offs always propagate.
    """
    from langchain.agents.middleware import ToolErrorMiddleware

    return ToolErrorMiddleware(on_error=lambda exc, _request: format_tool_error(exc))
