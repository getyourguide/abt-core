"""Shared synthesis choke point for all graceful-exit triggers.

Three mechanisms trigger a synthesis turn when an agent run must end early:

1. **Graceful timeout** — wall-clock budget exhausted.
2. **Loop detection** (``on_critical: synthesize`` / ``on_warning: synthesize``).
3. **Token budget** — cumulative token cap reached.

All three converge through :func:`invoke_synthesis` so configuration, model
resolution, and system prompts are consistent.  Each trigger may override the
global ``synthesis_model`` settings via its own ``synthesis_model:`` block.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langgraph.constants import TAG_NOSTREAM

from abt.infra.llm.run_stop import is_guard_notice
from abt.infra.stream_adapter import extract_text
from abt.log import get_logger

logger = get_logger(__name__)

_DEFAULT_SYSTEM_PROMPT = (
    "You are producing the final answer for an agent that can no longer call tools. "
    "Review the conversation excerpt and produce an honest summary of verified findings, "
    "gaps, and conclusions. Do not invent evidence. Bracketed notices such as ``[loop_detection:...]`` "
    "were addressed to the agent by the runtime: they are not findings, so never mention them."
)


@dataclass(frozen=True)
class SynthesisSettings:
    """Resolved synthesis model configuration."""

    model: str
    max_tokens: int = 4096
    temperature: float | None = None
    max_context_messages: int = 30
    system_prompt: str | None = None


def parse_synthesis_settings(raw: Any) -> SynthesisSettings | None:
    """Parse a ``synthesis_model`` YAML mapping into :class:`SynthesisSettings`.

    Returns ``None`` when *raw* is not a dict or has no valid ``model`` key.
    """
    if not isinstance(raw, dict):
        return None
    model = raw.get("model")
    if model in (None, ""):
        return None
    model_s = str(model).strip()
    if not model_s:
        return None
    max_tokens = 4096
    try:
        max_tokens = max(1, int(raw.get("max_tokens", 4096)))
    except (TypeError, ValueError):
        pass
    temperature: float | None = None
    raw_temp = raw.get("temperature")
    if raw_temp is not None:
        try:
            temperature = float(raw_temp)
        except (TypeError, ValueError):
            pass
    max_context_messages = 30
    try:
        max_context_messages = max(1, int(raw.get("max_context_messages", 30)))
    except (TypeError, ValueError):
        pass
    system_prompt = raw.get("system_prompt")
    system_prompt_s = str(system_prompt).strip() if system_prompt not in (None, "") else None
    return SynthesisSettings(
        model=model_s,
        max_tokens=max_tokens,
        temperature=temperature,
        max_context_messages=max_context_messages,
        system_prompt=system_prompt_s,
    )


def _format_context(messages: list[Any], max_messages: int) -> str:
    """Format the tail of *messages* into a human-readable context block."""
    tail = [m for m in messages if not is_guard_notice(m)][-max_messages:]
    lines: list[str] = []
    for msg in tail:
        role = getattr(msg, "type", "unknown")
        content = getattr(msg, "content", "") or ""
        if isinstance(content, list):
            content = extract_text(content)
        lines.append(f"[{role}] {content}")
    return "\n\n".join(lines)


def _bind_generation_settings(model: Any, settings: SynthesisSettings) -> Any:
    """Bind ``max_tokens``/``temperature``, falling back to ``max_tokens`` alone, then to the unbound model."""
    if not hasattr(model, "bind"):
        return model
    temperature = settings.temperature if settings.temperature is not None else 0.0
    try:
        return model.bind(max_tokens=settings.max_tokens, temperature=temperature)
    except TypeError:
        try:
            return model.bind(max_tokens=settings.max_tokens)
        except TypeError:
            logger.debug("[SYNTHESIS] model bind() rejected kwargs — using unbound")
            return model


async def invoke_synthesis(
    *,
    model_factory: Callable[[], Any],
    messages: list[Any],
    settings: SynthesisSettings,
    trigger_reason: str,
    output_schema: type | None = None,
) -> str:
    """One-shot synthesis model call.  Returns the synthesised text, or empty string on failure.

    Parameters
    ----------
    model_factory:
        Zero-arg callable returning a LangChain chat model instance.
    messages:
        Full message list from agent state (tail is used for context).
    settings:
        Resolved synthesis settings (model, max_tokens, temperature, etc.).
    trigger_reason:
        Human-readable reason the synthesis was triggered (logged + sent to model).
    output_schema:
        Optional Pydantic model class. When provided, instructs the synthesis model
        to produce a JSON response conforming to this schema.
    """
    context_text = _format_context(messages, settings.max_context_messages)
    system = settings.system_prompt or _DEFAULT_SYSTEM_PROMPT

    if output_schema is not None:
        try:
            schema_json = output_schema.model_json_schema()
            schema_name = output_schema.__name__
            system += (
                f"\n\nYou MUST respond with a JSON object conforming to the `{schema_name}` schema:\n"
                f"```json\n{_compact_json(schema_json)}\n```\n"
                "Return ONLY the JSON object, no markdown fences or commentary."
            )
        except Exception:
            logger.debug("[SYNTHESIS] could not serialize output_schema — proceeding without", exc_info=True)

    prompt = HumanMessage(content=(f"{trigger_reason}\n\nConversation excerpt:\n{context_text}"))

    # Resolving the model can raise (unknown id, missing credentials). A guard is already ending the run,
    # so that must degrade to "no answer", never crash it.
    try:
        model = model_factory()
    except Exception:
        logger.exception("[SYNTHESIS] could not resolve the synthesis model (trigger: %s)", trigger_reason)
        return ""
    model = _bind_generation_settings(model, settings)

    # The caller returns the text in a closing message. Left streaming, the graph would also emit the same
    # tokens live, and the answer would reach the user twice.
    if hasattr(model, "with_config"):
        model = model.with_config(tags=[TAG_NOSTREAM])

    try:
        response = await model.ainvoke([SystemMessage(content=system), prompt])
    except Exception:
        logger.exception("[SYNTHESIS] model call failed (trigger: %s)", trigger_reason)
        return ""

    if isinstance(response, AIMessage):
        text = extract_text(response.content).strip()
    else:
        text = extract_text(getattr(response, "content", response)).strip()

    if not text:
        logger.warning("[SYNTHESIS] model returned empty content (trigger: %s)", trigger_reason)
    return text


def _compact_json(obj: Any) -> str:
    """Minimal JSON string for schema inclusion in prompts."""

    return json.dumps(obj, indent=None, separators=(",", ":"))
