"""Writes the model request a run's first model call sent, to ``run_results/<run_id>/model_request.json``.

A LangChain callback on the chat model: it receives the messages and tools as they reach the provider,
after every middleware (abt's and deepagents') has shaped them, so the recording does not depend on
middleware order. It only observes the call, and a failed write is logged and never fails the model call.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, SystemMessage
from langchain_core.outputs import LLMResult

from abt.infra.io.workspace import agent_run_dir_var
from abt.infra.redaction import redact_sensitive_text
from abt.infra.token_estimator import estimate_tokens
from abt.log import get_logger

logger = get_logger(__name__)

MODEL_REQUEST_FILENAME = "model_request.json"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block.get("text", "") if isinstance(block, dict) else str(block) for block in content)
    return "" if content is None else str(content)


def _redact_strings(value: Any) -> Any:
    """Mask credentials in every string *value* of a schema, keeping its keys (property names) and shape."""
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {k: _redact_strings(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_strings(v) for v in value]
    return value


def _tool_entry(tool: Any) -> dict[str, Any]:
    # Tools arrive in the provider's wire shape (OpenAI ``function`` or Anthropic ``input_schema``).
    if isinstance(tool, dict):
        spec = tool.get("function", tool)
        return {
            "name": str(spec.get("name") or tool.get("type") or ""),
            "description": redact_sensitive_text(str(spec.get("description", ""))),
            "args_schema": _redact_strings(spec.get("parameters") or spec.get("input_schema")),
        }
    return {"name": str(getattr(tool, "name", type(tool).__name__)), "description": "", "args_schema": None}


def _size(text: str) -> dict[str, int | None]:
    # The size hint must never cost the artifact: tiktoken fetches its vocabulary on first use and can fail offline.
    try:
        tokens: int | None = estimate_tokens(text)
    except Exception:
        logger.debug("Token estimate unavailable for %s", MODEL_REQUEST_FILENAME, exc_info=True)
        tokens = None
    return {"chars": len(text), "approx_tokens": tokens}


def _write_temp(path: Path, payload: dict[str, Any]) -> Path:
    tmp = path.with_name(f".{MODEL_REQUEST_FILENAME}.{uuid.uuid4().hex}")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return tmp


class ModelRequestRecorder(BaseCallbackHandler):
    """Records the first request of the run; later calls and other agents in the same run leave it alone."""

    # Inline so ``agent_run_dir_var`` (a ContextVar) is read in the calling task's context.
    run_inline = True

    def __init__(self, *, agent_name: str, middleware: list[dict[str, str]]) -> None:
        self._agent_name = agent_name
        self._middleware = middleware
        self._recorded_dir: Any = None
        # The recorded call awaiting its response: (run_id, file path, payload).
        self._pending: tuple[Any, Path, dict[str, Any]] | None = None

    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[BaseMessage]], **kwargs: Any) -> None:
        # Resolved per call, not at build time: an async subagent is built with the shared run_results root,
        # and only the orchestrator's per-run dir is the run's own.
        run_dir = agent_run_dir_var.get()
        if run_dir is None or run_dir == self._recorded_dir:
            return
        try:
            tools = (kwargs.get("invocation_params") or {}).get("tools") or []
            payload = self._payload(messages[0], tools)
            path = run_dir / MODEL_REQUEST_FILENAME
            path.parent.mkdir(parents=True, exist_ok=True)
            # Write the whole file under a temp name, then hard-link it into place: the first writer wins
            # atomically and a reader never sees a partial file.
            tmp = _write_temp(path, payload)
            try:
                os.link(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
            self._pending = (kwargs.get("run_id"), path, payload)
        except FileExistsError:
            pass
        except Exception:
            logger.warning("Failed to write %s for agent %r", MODEL_REQUEST_FILENAME, self._agent_name, exc_info=True)
            return
        self._recorded_dir = run_dir

    def on_llm_end(self, response: LLMResult, *, run_id: Any = None, **kwargs: Any) -> None:
        """Adds the provider-reported token usage of the recorded call, the exact figure behind ``sizes``."""
        if self._pending is None or self._pending[0] != run_id:
            return
        _, path, payload = self._pending
        self._pending = None
        try:
            usage = getattr(getattr(response.generations[0][0], "message", None), "usage_metadata", None) or {}
            if not usage.get("input_tokens"):
                return
            payload["usage"] = {"input_tokens": usage["input_tokens"], "output_tokens": usage.get("output_tokens")}
            tmp = _write_temp(path, payload)
            os.replace(tmp, path)
        except Exception:
            logger.debug("Could not add token usage to %s", MODEL_REQUEST_FILENAME, exc_info=True)

    def _payload(self, messages: list[BaseMessage], raw_tools: list[Any]) -> dict[str, Any]:
        # Free text is scrubbed for credentials; key-based masking is skipped for tool schemas, where a
        # property named `token` or `password` is a schema field, not a secret value.
        system_prompt = redact_sensitive_text(
            "\n\n".join(_text(m.content) for m in messages if isinstance(m, SystemMessage))
        )
        tools = [_tool_entry(t) for t in raw_tools]
        tools_json = json.dumps(tools, ensure_ascii=False, default=str)
        return {
            "schema_version": "v1",
            "agent_name": self._agent_name,
            "generated_at": datetime.now(UTC).isoformat(),
            "system_prompt": system_prompt,
            "tools": tools,
            "middleware": self._middleware,
            "sizes": {"system_prompt": _size(system_prompt), "tools": _size(tools_json)},
        }
