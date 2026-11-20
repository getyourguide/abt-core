"""Token and context audit callback for the on-call agent.

Logs detailed size/token information at every step of the LangChain agent
loop so CloudWatch (and local debugging) can pinpoint where context blows up.

This callback is **observability-only**: it does not raise or enforce any
budget limits.  Budget enforcement has moved to the AgentMiddleware workflow:

- :class:`~langchain.agents.middleware.ModelCallLimitMiddleware` caps model-call
  counts via ``run_limit``.
- :class:`~abt.infra.llm.token_budget_middleware.TokenBudgetMiddleware` caps
  cumulative input+output tokens.

Both middlewares use ``exit_behavior='end'`` (graceful synthesis) instead of
raising exceptions inside callbacks.

Attach it via:
    config={"callbacks": [TokenAuditCallback()]}
"""

import time
from uuid import UUID

import orjson
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langchain_core.outputs import LLMResult

from abt.infra.config.settings import get_settings
from abt.infra.exception_root_cause import error_summary, extract_root_cause
from abt.infra.llm.usage_tokens import cache_tokens_from_usage
from abt.infra.token_estimator import estimate_tokens
from abt.log import get_logger

logger = get_logger(__name__)


def _text_of(msg: BaseMessage) -> str:
    """Serialise message content to a string for token counting."""
    content = msg.content
    if isinstance(content, str):
        text = content
    else:
        text = orjson.dumps(content).decode("utf-8")

    tool_calls = getattr(msg, "tool_calls", None)
    if tool_calls:
        text += orjson.dumps(tool_calls).decode("utf-8")

    return text


def _msg_label(msg: BaseMessage) -> str:
    label = type(msg).__name__
    name = getattr(msg, "name", None)
    if name:
        label += f"({name})"
    return label


class TokenAuditCallback(BaseCallbackHandler):
    """Observability-only callback: logs token/char usage at every model call, tool start, and tool end.

    Feeds ``[TOKEN_AUDIT]`` and ``[TOOL_METRIC]`` log lines that power Datadog
    dashboards.  Does **not** enforce any limits — that responsibility belongs
    to :class:`~langchain.agents.middleware.ModelCallLimitMiddleware` and
    :class:`~abt.infra.llm.token_budget_middleware.TokenBudgetMiddleware`.
    """

    def __init__(self) -> None:
        super().__init__()
        self._model_call_count = 0
        self._tool_runs: dict[str, tuple[str, float, int]] = {}

    # ── Model calls ──────────────────────────────────────────────────────────

    def on_chat_model_start(
        self,
        serialized: dict,
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs,
    ) -> None:
        self._model_call_count += 1
        step = self._model_call_count
        flat: list[BaseMessage] = messages[0] if messages else []

        s = get_settings()
        warn_at = int(s.token_audit_warning_threshold)
        msg_texts = [_text_of(m) for m in flat]
        msg_tokens = [estimate_tokens(t) for t in msg_texts]
        total_chars = sum(len(t) for t in msg_texts)
        total_tokens = sum(msg_tokens)

        logger.info(
            "[TOKEN_AUDIT] ── MODEL CALL #%d ── %d messages | %d chars | ~%d tokens",
            step,
            len(flat),
            total_chars,
            total_tokens,
        )
        if total_tokens > warn_at:
            logger.warning("[TOKEN_AUDIT] ⚠ Context approaching limit: ~%d tokens (limit 200k)", total_tokens)

        for i, msg in enumerate(flat):
            logger.info(
                "[TOKEN_AUDIT]   [%2d] %-35s %7d chars  ~%6d tokens",
                i,
                _msg_label(msg),
                len(msg_texts[i]),
                msg_tokens[i],
            )

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        # Extract token usage from the first generation's message
        usage = None
        try:
            gen = response.generations[0][0]
            msg = getattr(gen, "message", None)
            if msg:
                usage = getattr(msg, "usage_metadata", None)
        except (IndexError, AttributeError):
            pass

        if usage:
            cache_read, cache_create = cache_tokens_from_usage(usage)
            if cache_read or cache_create:
                logger.info(
                    "[TOKEN_AUDIT] MODEL CALL #%d DONE — input_tokens=%s output_tokens=%s"
                    " cache_read=%s cache_create=%s total_tokens=%s",
                    self._model_call_count,
                    usage.get("input_tokens", "?"),
                    usage.get("output_tokens", "?"),
                    cache_read,
                    cache_create,
                    usage.get("total_tokens", "?"),
                )
            else:
                logger.info(
                    "[TOKEN_AUDIT] MODEL CALL #%d DONE — input_tokens=%s output_tokens=%s total_tokens=%s",
                    self._model_call_count,
                    usage.get("input_tokens", "?"),
                    usage.get("output_tokens", "?"),
                    usage.get("total_tokens", "?"),
                )
        else:
            logger.info(
                "[TOKEN_AUDIT] MODEL CALL #%d DONE — no usage metadata in response",
                self._model_call_count,
            )

    # ── Tool calls ───────────────────────────────────────────────────────────

    def on_tool_start(self, serialized: dict, input_str: str, *, run_id: UUID, **kwargs) -> None:
        tool_name = serialized.get("name", "unknown")
        input_chars = len(input_str) if input_str else 0
        input_bytes = len(input_str.encode("utf-8")) if input_str else 0
        self._tool_runs[str(run_id)] = (tool_name, time.monotonic(), input_bytes)
        logger.info(
            "[TOKEN_AUDIT] TOOL_START  %-40s input_chars=%d",
            tool_name,
            input_chars,
        )
        logger.info(
            "[TOOL_METRIC] %s",
            orjson.dumps(
                {
                    "event": "tool_call",
                    "status": "start",
                    "tool_name": tool_name,
                    "payload_bytes": input_bytes,
                },
                option=orjson.OPT_SORT_KEYS,
            ).decode(),
        )

    def on_tool_end(self, output, *, run_id: UUID, **kwargs) -> None:
        output_str = output if isinstance(output, str) else orjson.dumps(output, default=str).decode()
        output_chars = len(output_str)
        output_bytes = len(output_str.encode("utf-8"))
        tool_name, started_at, input_bytes = self._tool_runs.pop(str(run_id), ("unknown", time.monotonic(), 0))
        latency_ms = int((time.monotonic() - started_at) * 1000)
        logger.info(
            "[TOKEN_AUDIT] TOOL_END    output_chars=%7d  ~%6d tokens  preview=%r",
            output_chars,
            estimate_tokens(output_str),
            output_str[:300],
        )
        logger.info(
            "[TOOL_METRIC] %s",
            orjson.dumps(
                {
                    "event": "tool_call",
                    "status": "success",
                    "tool_name": tool_name,
                    "latency_ms": latency_ms,
                    "payload_bytes": output_bytes,
                    "input_bytes": input_bytes,
                },
                option=orjson.OPT_SORT_KEYS,
            ).decode(),
        )

    def on_tool_error(self, error, *, run_id: UUID, **kwargs) -> None:
        tool_name, started_at, input_bytes = self._tool_runs.pop(str(run_id), ("unknown", time.monotonic(), 0))
        latency_ms = int((time.monotonic() - started_at) * 1000)
        logger.error("[TOKEN_AUDIT] TOOL_ERROR   %s", error_summary(error))
        logger.error(
            "[TOOL_METRIC] %s",
            orjson.dumps(
                {
                    "event": "tool_call",
                    "status": "error",
                    "tool_name": tool_name,
                    "latency_ms": latency_ms,
                    "input_bytes": input_bytes,
                    "error_class": type(error).__name__,
                    "root_cause_class": type(extract_root_cause(error)).__name__,
                },
                option=orjson.OPT_SORT_KEYS,
            ).decode(),
        )
