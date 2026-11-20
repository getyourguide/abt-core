"""RunOutputSink that forwards supervisor tokens into an asyncio queue for SSE."""

from __future__ import annotations

import asyncio
from typing import Any

from abt.contracts.confirmation import ConfirmationRequest
from abt.contracts.sinks import RunOutputSink
from abt.infra.redaction import redact_sensitive_text


class SSEStreamSink(RunOutputSink):
    """Push streaming chunks to *queue* as ``(event, payload)`` tuples."""

    __slots__ = ("_queue",)

    def __init__(self, queue: asyncio.Queue[tuple[str, Any]]) -> None:
        self._queue = queue

    def append_supervisor_token(self, text: str) -> None:
        if text:
            self._queue.put_nowait(("token", text))

    def append_progress_markdown(self, text: str) -> None:
        if text and text.strip():
            self._queue.put_nowait(("progress", text))

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        del kwargs
        if text:
            self._queue.put_nowait(("token", text))

    def tick(self) -> None:
        pass

    def stop_stream(self, markdown_text: str | None = None) -> None:
        self._queue.put_nowait(("stop", markdown_text))

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        self._queue.put_nowait(("span_start", {"name": name, "index": index, "total": total}))

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        self._queue.put_nowait(
            (
                "span_end",
                {
                    "name": name,
                    "elapsed_s": elapsed_s,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "ok": ok,
                    "error": redact_sensitive_text(error),
                },
            ),
        )

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        self._queue.put_nowait(
            (
                "confirmation_required",
                {
                    "request_id": req.request_id,
                    "agent_name": req.agent_name,
                    "tool_name": req.tool_name,
                    "tool_args": req.tool_args,
                },
            )
        )

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        self._queue.put_nowait(("confirmation_resolved", {"request_id": request_id, "approved": approved}))
