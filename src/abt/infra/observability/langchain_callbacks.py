"""LangChain callback bridging model/tool activity to OTLP spans."""

from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

from abt.infra.observability.config import is_observability_enabled
from abt.infra.observability.otel import start_manual_span
from abt.log import get_logger

logger = get_logger(__name__)


class ObservabilityCallback(BaseCallbackHandler):
    """Optional LangChain callback: one span per model call and tool invocation."""

    def __init__(self, *, run_id: str = "", agent_name: str = "") -> None:
        super().__init__()
        self.run_id = run_id
        self.agent_name = agent_name
        self._tool_started: dict[str, float] = {}
        self._active_spans: dict[str, Any] = {}

    def _base_attrs(self) -> dict[str, str]:
        attrs: dict[str, str] = {}
        if self.run_id:
            attrs["abt.run_id"] = self.run_id
        if self.agent_name:
            attrs["abt.agent_name"] = self.agent_name
        return attrs

    def _end_span(self, run_id: UUID) -> None:
        span = self._active_spans.pop(str(run_id), None)
        if span is not None:
            span.end()

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[Any]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        if not is_observability_enabled():
            return
        model_name = serialized.get("name") or serialized.get("id") or "chat_model"
        attrs = {**self._base_attrs(), "llm.model": str(model_name)}
        span = start_manual_span("abt.llm.chat", attributes=attrs)
        if span is not None:
            self._active_spans[str(run_id)] = span
        logger.debug("observability llm_start model=%s run_id=%s", model_name, self.run_id)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        if not is_observability_enabled():
            return
        usage = None
        try:
            gen = response.generations[0][0]
            msg = getattr(gen, "message", None)
            if msg is not None:
                usage = getattr(msg, "usage_metadata", None)
        except (IndexError, AttributeError):
            usage = None
        if usage:
            logger.debug(
                "observability llm_end input_tokens=%s output_tokens=%s",
                usage.get("input_tokens"),
                usage.get("output_tokens"),
            )
        self._end_span(run_id)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if not is_observability_enabled():
            return
        self._end_span(run_id)

    def on_tool_start(self, serialized: dict[str, Any], input_str: str, *, run_id: UUID, **kwargs: Any) -> None:
        if not is_observability_enabled():
            return
        tool_name = str(serialized.get("name") or "unknown")
        self._tool_started[str(run_id)] = time.monotonic()
        attrs = {**self._base_attrs(), "tool.name": tool_name}
        span = start_manual_span("abt.tool.call", attributes=attrs)
        if span is not None:
            self._active_spans[str(run_id)] = span
        logger.debug("observability tool_start tool=%s", tool_name)

    def on_tool_end(self, output: Any, *, run_id: UUID, **kwargs: Any) -> None:
        if not is_observability_enabled():
            return
        started = self._tool_started.pop(str(run_id), None)
        if started is not None:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            logger.debug("observability tool_end elapsed_ms=%d", elapsed_ms)
        self._end_span(run_id)

    def on_tool_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if not is_observability_enabled():
            return
        self._tool_started.pop(str(run_id), None)
        self._end_span(run_id)
        logger.debug("observability tool_error error=%s", type(error).__name__)
