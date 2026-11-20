"""Composable policies for LangGraph stream execution (retry, hard timeout, observability)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from langchain_core.callbacks import BaseCallbackHandler
from langgraph.errors import GraphRecursionError

from abt.infra.config.settings import get_settings
from abt.infra.llm.logging_callback import TokenAuditCallback


@dataclass(frozen=True)
class LlmStreamRetryPolicy:
    """Retry the LLM stream consumer on transient failures (not budget or recursion limits)."""

    max_attempts: int
    min_wait_seconds: float
    max_wait_seconds: float
    exponential_base: float = 2.0

    @classmethod
    def from_settings(cls) -> LlmStreamRetryPolicy:
        s = get_settings()
        ma = max(1, int(s.llm_stream_max_attempts))
        return cls(
            max_attempts=ma,
            min_wait_seconds=float(s.llm_stream_retry_min_wait_seconds),
            max_wait_seconds=float(s.llm_stream_retry_max_wait_seconds),
        )


@dataclass(frozen=True)
class TokenBudgetPolicy:
    """Attaches :class:`TokenAuditCallback` for per-run observability (logs + Datadog metrics).

    Budget enforcement lives in the AgentMiddleware workflow
    (:class:`~langchain.agents.middleware.ModelCallLimitMiddleware` and
    :class:`~abt.infra.llm.token_budget_middleware.TokenBudgetMiddleware`).
    """

    def callbacks(self) -> list[BaseCallbackHandler]:
        return [TokenAuditCallback()]


@dataclass(frozen=True)
class StreamExecutionPolicies:
    """Applied by :func:`run_agent_stream` (retry loop, then ``asyncio.wait_for`` around one pass)."""

    hard_timeout_seconds: float | None = None
    retry: LlmStreamRetryPolicy | None = None
    retryable_exception: Callable[[BaseException], bool] | None = None


def default_retryable_llm_stream_exception(exc: BaseException) -> bool:
    """Return True only when restarting the whole stream may help."""
    if isinstance(exc, (GraphRecursionError, asyncio.CancelledError)):
        return False
    if isinstance(exc, (ConnectionError, OSError)):
        return True
    status_code = getattr(exc, "status_code", None)
    if not isinstance(status_code, int):
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None) if response is not None else None
    if isinstance(status_code, int) and (status_code == 429 or 500 <= status_code < 600):
        return True
    try:
        import httpx
    except ImportError:
        return False
    return isinstance(exc, httpx.TransportError)
