"""One-shot reflection invoke when loop detection fires with ``on_warning/on_critical: reflect``."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.constants import TAG_NOSTREAM

from abt.infra.stream_adapter import REASONING_BLOCK_TYPES, extract_text
from abt.log import get_logger

logger = get_logger(__name__)

ReflectionLevel = Literal["warn", "critical"]

_REFLECTION_SYSTEM_CRITICAL = (
    "You are recovering a stuck agent investigation. The agent hit a loop detector "
    "and cannot continue calling tools. Review the conversation excerpt and produce "
    "an honest partial answer summarising verified findings, gaps, and recommended "
    "next steps. Do not invent evidence."
)

_REFLECTION_SYSTEM_WARN = (
    "You are assisting an agent that may be stuck in a tool loop. The run will "
    "continue after your response. Review the conversation excerpt and produce a "
    "concise summary of verified findings so far, what is still unknown, and one "
    "concrete next step. Do not invent evidence."
)


@dataclass(frozen=True)
class ReflectionSettings:
    """Options for ``on_warning/on_critical: reflect`` (attached to :class:`LoopDetectionSettings`)."""

    model: str | None = None
    max_tokens: int = 1024
    temperature: float | None = None
    max_context_messages: int = 15
    max_context_chars: int | None = 50_000
    include_tool_results: bool = True
    system_prompt: str | None = None


def _message_content(msg: Any) -> str:
    content = getattr(msg, "content", "") or ""
    if isinstance(content, list):
        return " ".join(str(c) for c in content if not (isinstance(c, dict) and c.get("type") in REASONING_BLOCK_TYPES))
    return str(content)


def _truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[-max_len:]


def curate_messages_for_reflection(
    messages: list[Any],
    settings: ReflectionSettings,
) -> list[BaseMessage]:
    """Take the tail of *messages* for a reflection model call."""
    tail = list(messages[-settings.max_context_messages :]) if settings.max_context_messages else list(messages)
    if not settings.include_tool_results:
        tail = [m for m in tail if getattr(m, "type", "") != "tool"]

    if settings.max_context_chars is None:
        return [HumanMessage(content=_format_reflection_context(tail))]

    total = 0
    kept: list[Any] = []
    for msg in reversed(tail):
        chunk = _format_single_message(msg)
        chunk_len = len(chunk)
        if chunk_len > settings.max_context_chars and not kept:
            kept.append(msg)
            break
        if total + chunk_len > settings.max_context_chars and kept:
            break
        kept.append(msg)
        total += chunk_len
    kept.reverse()
    content = _format_reflection_context(kept)
    return [HumanMessage(content=_truncate_text(content, settings.max_context_chars))]


def _format_single_message(msg: Any) -> str:
    role = getattr(msg, "type", "unknown")
    name = getattr(msg, "name", "") or ""
    content = _message_content(msg)
    prefix = f"{role}"
    if name:
        prefix = f"{prefix}({name})"
    return f"[{prefix}] {content}"


def _format_reflection_context(messages: list[Any]) -> str:
    lines = [_format_single_message(m) for m in messages]
    return "\n\n".join(lines)


def _default_reflection_system(level: ReflectionLevel) -> str:
    return _REFLECTION_SYSTEM_WARN if level == "warn" else _REFLECTION_SYSTEM_CRITICAL


async def invoke_loop_reflection(
    *,
    model: Any,
    messages: list[Any],
    settings: ReflectionSettings,
    loop_reason: str,
    detector: str,
    level: ReflectionLevel = "critical",
) -> str:
    """One-shot reflection call; returns synthesis text."""
    system = settings.system_prompt or _default_reflection_system(level)
    curated = curate_messages_for_reflection(messages, settings)
    threshold_label = "warning" if level == "warn" else "critical"
    prompt = HumanMessage(
        content=(
            f"Loop detector '{detector}' triggered at {threshold_label} threshold.\n"
            f"Reason: {loop_reason}\n\n"
            "Conversation excerpt:\n"
            f"{curated[0].content}"
        )
    )
    bound = model
    if hasattr(model, "bind"):
        bind_kwargs: dict[str, Any] = {"max_tokens": settings.max_tokens}
        if settings.temperature is not None:
            bind_kwargs["temperature"] = settings.temperature
        try:
            bound = model.bind(**bind_kwargs)
        except TypeError:
            logger.debug(
                "[LOOP_DETECT] reflection model bind() rejected max_tokens/temperature for detector=%s — using unbound model",
                detector,
            )
    logger.debug(
        "[LOOP_DETECT] invoking reflection model for detector=%s level=%s max_tokens=%d",
        detector,
        level,
        settings.max_tokens,
    )
    # The text is returned to the caller; streaming it as well would show it twice.
    if hasattr(bound, "with_config"):
        bound = bound.with_config(tags=[TAG_NOSTREAM])
    try:
        response = await bound.ainvoke([SystemMessage(content=system), prompt])
    except Exception:
        logger.exception("[LOOP_DETECT] reflection model call failed for detector=%s", detector)
        raise
    if isinstance(response, AIMessage):
        text = extract_text(response.content).strip()
    else:
        text = extract_text(getattr(response, "content", response)).strip()
    if not text:
        logger.warning("[LOOP_DETECT] reflection model returned empty content for detector=%s", detector)
    return text
