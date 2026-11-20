"""Shared helpers for LLM calls: truncation, message content, structured output."""

from __future__ import annotations

import asyncio
from typing import TypeVar

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from pydantic import BaseModel

from abt.log import get_logger

logger = get_logger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)


def truncate_text(text: str, max_chars: int) -> str:
    """Strip *text* and truncate to *max_chars* with ``...`` when needed."""
    d = (text or "").strip()
    if len(d) > max_chars:
        return d[: max_chars - 3] + "..."
    return d


async def ainvoke_structured(
    model: BaseChatModel,
    messages: list[BaseMessage],
    schema: type[TModel],
    *,
    timeout_seconds: float = 120,
) -> TModel:
    """Bind *schema* with ``with_structured_output`` and ``ainvoke`` *messages*."""
    structured = model.with_structured_output(schema)
    try:
        return await asyncio.wait_for(structured.ainvoke(messages), timeout=timeout_seconds)
    except TimeoutError as exc:
        raise TimeoutError(f"Structured LLM invocation timed out after {timeout_seconds:.0f}s") from exc
    except Exception:
        logger.exception("Structured LLM invocation failed")
        raise
