"""HTTP/MCP error classification for retries and logging."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from abt.infra.exception_root_cause import extract_root_cause
from abt.log import get_logger

if TYPE_CHECKING:
    from tenacity import RetryCallState

logger = get_logger(__name__)

__all__ = ["extract_root_cause", "is_auth_or_hard_client_error", "is_retryable_mcp_error", "log_retry_before_sleep"]


_AUTH_STATUSES = frozenset({401, 403})
_HARD_CLIENT_STATUSES = frozenset({400, 422})
# Status codes as whole numbers: ``403`` must not match inside port ``59403`` or tenant id ``4031``.
_AUTH_MESSAGE = re.compile(r"(?<!\d)(?:401|403)(?!\d)|unauthorized|forbidden|invalid token|authentication")
_HARD_CLIENT_MESSAGE = re.compile(r"(?<!\d)(?:400|422)(?!\d)|validation|bad request")
_URL = re.compile(r"\b\w+://\S+")


def is_auth_or_hard_client_error(exc: BaseException) -> tuple[bool, bool]:
    """Return ``(auth_error, hard_client_error)`` for MCP/HTTP failures.

    An HTTP status on the exception decides alone. Only an error that carries none (an MCP protocol error,
    a wrapped message) is classified by its text, with URLs removed first: ``HTTPStatusError`` messages embed
    the request URL, whose port, path or host can contain ``401`` or ``forbidden`` and turned a retryable
    429/5xx into a permanent "authentication" failure.
    """
    code = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(code, int):
        return code in _AUTH_STATUSES, code in _HARD_CLIENT_STATUSES

    msg = _URL.sub(" ", str(exc).lower())
    return bool(_AUTH_MESSAGE.search(msg)), bool(_HARD_CLIENT_MESSAGE.search(msg))


def is_retryable_mcp_error(exc: BaseException) -> bool:
    auth_err, hard_client_err = is_auth_or_hard_client_error(exc)
    return not auth_err and not hard_client_err


def log_retry_before_sleep(state: RetryCallState, *, source_name: str, action: str) -> None:
    if state.outcome is None or state.outcome.failed is False:
        return
    exc = state.outcome.exception()
    if exc is None:
        return
    root = extract_root_cause(exc)
    delay = float(getattr(state.next_action, "sleep", 0.0) or 0.0)
    max_attempts = getattr(state.retry_object.stop, "max_attempt_number", None)
    denom: int | str = max_attempts if isinstance(max_attempts, int) and max_attempts > 0 else "?"
    logger.warning(
        "%s: transient MCP %s error '%s: %s' — retrying in %.2fs (attempt %d/%s)",
        source_name,
        action,
        type(root).__name__,
        root,
        delay,
        state.attempt_number,
        denom,
    )
