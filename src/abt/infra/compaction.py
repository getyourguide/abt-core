"""Context compaction (experimental): keeps any abt agent inside its context window.

Applies to every agent shape, a supervisor with subagents or a single agent. Built only on
libraries abt already depends on: Deep Agents' ``SummarizationMiddleware`` (summary, history offload,
tool-argument truncation, a cutoff that keeps tool calls and results together), its
``SummarizationToolMiddleware`` (manual ``compact_conversation`` tool) and LangChain's
``ContextEditingMiddleware`` (clearing old tool results). All three are plain agent middleware, so
none needs ``create_deep_agent``.

See docs/guides/compaction.md for user-facing documentation.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from functools import cache
from typing import Annotated, Any

from pydantic import BeforeValidator, Field

from abt.infra._middleware_bridge import MiddlewareSettings, OptionalText
from abt.log import get_logger

logger = get_logger(__name__)

_DEFAULT_TRIGGER_TOKENS = 170_000
_DEFAULT_CLEAR_TOOL_RESULTS_TRIGGER_TOKENS = 100_000


def _reject_fraction(value: Any) -> Any:
    """Reject a (0, 1) ``trigger`` — leftover fraction-of-context-window config.

    ``trigger`` is an absolute token count; truncating 0.85 to an int would make compaction fire
    on nearly every turn.
    """
    if isinstance(value, bool):
        raise ValueError("`trigger` is an absolute token count, not a boolean")
    if isinstance(value, int | float) and 0 < value < 1:
        raise ValueError(f"{value} looks like a fraction of the context window; `trigger` is an absolute token count")
    return value


#: Absolute token threshold (``trigger`` keys).
TriggerTokens = Annotated[int, BeforeValidator(_reject_fraction), Field(ge=1)]


_MODEL_WINDOW_SAFETY_MARGIN = 0.9


def _clamp_to_model_window(trigger: int, model: Any) -> int:
    """Clamp an absolute-token trigger below the model's context window when resolvable.

    A fixed default (170000) can exceed a small-context model's actual window --
    letting the model reject an over-limit request before the trigger ever fires.
    Only clamps down, and only when the model's profile resolves max_input_tokens
    (the same provider-side static registry lookup used elsewhere in this module);
    silent no-op otherwise, since that's no worse than the pre-existing behavior.
    """
    profile = getattr(model, "profile", None)
    if not isinstance(profile, dict):
        return trigger
    max_input = profile.get("max_input_tokens")
    if not isinstance(max_input, int | float) or max_input <= 0:
        return trigger
    safe_ceiling = max(1, int(max_input * _MODEL_WINDOW_SAFETY_MARGIN))
    if trigger > safe_ceiling:
        logger.warning(
            "compaction trigger=%s exceeds this model's resolvable context window "
            "(max_input_tokens=%s); clamping to %s tokens so compaction fires before "
            "the model rejects an over-limit request.",
            trigger,
            max_input,
            safe_ceiling,
        )
        return safe_ceiling
    return trigger


class ClearToolResultsSettings(MiddlewareSettings):
    """``compaction.clear_tool_results`` — replace old tool results with a placeholder once ``trigger`` is reached."""

    enabled: bool = False
    trigger: TriggerTokens = _DEFAULT_CLEAR_TOOL_RESULTS_TRIGGER_TOKENS
    keep_recent: int = Field(5, ge=0)
    exclude_tools: tuple[str, ...] = ()


class TruncateArgsSettings(MiddlewareSettings):
    """``compaction.truncate_args`` — shorten large tool-call arguments once ``trigger`` is reached."""

    enabled: bool = True
    trigger: TriggerTokens | None = None
    max_length: int = Field(2_000, ge=1)


class CompactionSettings(MiddlewareSettings):
    """Declared ``compaction`` middleware config.

    ``trigger`` is an absolute accumulated-token count (not a fraction of the model's
    context window); it is clamped below the agent model's window when that is resolvable.
    """

    trigger: TriggerTokens = _DEFAULT_TRIGGER_TOKENS
    keep_messages: int = Field(20, ge=1)
    model_id: OptionalText = None
    custom_instructions: OptionalText = None
    enable_manual_tool: bool = False
    clear_tool_results: ClearToolResultsSettings = ClearToolResultsSettings()
    truncate_args: TruncateArgsSettings = TruncateArgsSettings()


def _summary_prompt(custom_instructions: str | None) -> str:
    """The Deep Agents summary prompt, with *custom_instructions* ahead of it when set.

    The prompt is a ``str.format`` template (``{messages}`` is its one placeholder), so literal
    braces in the instructions are escaped. Prepending leaves the upstream template untouched.
    """
    from deepagents.middleware.summarization import DEEPAGENTS_DEFAULT_SUMMARY_PROMPT

    if not custom_instructions:
        return DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
    escaped = custom_instructions.replace("{", "{{").replace("}", "}}")
    return f"<additional_instructions>\n{escaped}\n</additional_instructions>\n\n{DEEPAGENTS_DEFAULT_SUMMARY_PROMPT}"


_TOKENS_PER_MESSAGE = 3


def _schema_tokens(tool: Any) -> int:
    """Tokens of one tool's schema; provider-native tool dicts that LangChain cannot convert count as raw JSON."""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from abt.infra.token_estimator import estimate_tokens

    try:
        schema = convert_to_openai_tool(tool)
    except (ValueError, TypeError):
        schema = tool
    return estimate_tokens(json.dumps(schema, default=str))


def _message_tokens(message: Any) -> int:
    from langchain_core.messages import AIMessage

    from abt.infra.token_estimator import estimate_tokens

    total = _TOKENS_PER_MESSAGE + estimate_tokens(message.text)
    if isinstance(message, AIMessage):
        if message.tool_calls:
            total += estimate_tokens(json.dumps([call["args"] for call in message.tool_calls], default=str))
        if isinstance(message.content, list):
            # `.text` skips reasoning blocks, yet providers bill them when the turn is replayed.
            total += sum(
                estimate_tokens(str(block.get("thinking") or ""))
                for block in message.content
                if isinstance(block, dict) and block.get("type") == "thinking"
            )
    return total


def _token_counter() -> Any:
    """A tiktoken-based prompt-size counter: message text, tool-call arguments, reasoning and tool schemas.

    Deep Agents and LangChain default to ``chars / 4``, which undercounts JSON and logs by 40% or
    more, so a ``trigger`` would fire far above the number the user set. tiktoken (cl100k) lands
    within roughly 15% below the provider's own count, so leave some headroom under the model's window.

    Tool schemas are counted on every model call and are expensive to convert (about 1 ms each), so
    they are memoized per tool object for the lifetime of the counter.
    """
    schema_cache: dict[int, tuple[Any, int]] = {}

    def count(messages: Sequence[Any], *, tools: Sequence[Any] | None = None) -> int:
        total = sum(_message_tokens(message) for message in messages)
        for tool in tools or ():
            cached = schema_cache.get(id(tool))
            if cached is None or cached[0] is not tool:
                cached = schema_cache[id(tool)] = (tool, _schema_tokens(tool))
            total += cached[1]
        return total

    return count


class _SummaryFailedError(Exception):
    """The summarization model call failed; ``wrap_model_call`` degrades to the uncompacted request."""


@cache
def _compaction_summarizer_class() -> Any:
    """``SummarizationMiddleware`` under a name of its own, tolerant of a failing summary call.

    On a supervisor, Deep Agents drops and replaces middleware by ``.name``: the stock class's name
    matches the built-in summarizer abt excludes (so the stock class would be dropped with it) and
    the slot that would place it outside every declared middleware. A subclass reports its own
    name, so it stays where the ``middleware:`` list puts it. Other agents are unaffected.

    Upstream lets a failed summary call (throttling, a bad ``model_id``) abort the whole run. Compaction
    is housekeeping, so the call proceeds with the uncompacted messages instead; the history is
    already offloaded and the next model call tries again.
    """
    from deepagents.middleware.summarization import SummarizationMiddleware

    class CompactionSummarizationMiddleware(SummarizationMiddleware):
        """The ``compaction`` middleware's summarizer."""

        def _create_summary(self, messages_to_summarize: list[Any]) -> str:
            try:
                return super()._create_summary(messages_to_summarize)
            except Exception as exc:
                logger.exception("compaction: summarization failed; continuing without compacting")
                raise _SummaryFailedError(f"summarization failed: {exc}") from exc

        async def _acreate_summary(self, messages_to_summarize: list[Any]) -> str:
            try:
                return await super()._acreate_summary(messages_to_summarize)
            except Exception as exc:
                logger.exception("compaction: summarization failed; continuing without compacting")
                raise _SummaryFailedError(f"summarization failed: {exc}") from exc

        def wrap_model_call(self, request: Any, handler: Any) -> Any:
            try:
                return super().wrap_model_call(request, handler)
            except _SummaryFailedError:
                return handler(request.override(messages=self._get_effective_messages(request)))

        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            try:
                return await super().awrap_model_call(request, handler)
            except _SummaryFailedError:
                return await handler(request.override(messages=self._get_effective_messages(request)))

    return CompactionSummarizationMiddleware


def build_compaction_middleware(
    settings: CompactionSettings,
    *,
    model: Any,
    backend: Any,
    agent_model: Any = None,
) -> list[Any]:
    """Instantiate the Deep Agents / LangChain middleware that implement *settings*.

    ``model`` performs the summarization calls (overridable via `model_id`,
    e.g. a cheaper model); ``agent_model`` -- the agent's own model, regardless
    of that override -- is what the trigger's safety clamp checks, since it's
    the agent model's context window that accumulated tokens must fit in.
    Defaults to ``model`` when not given (no summarization-model override).

    Summarized history is offloaded by Deep Agents to the backend's ``conversation_history`` folder,
    one file per summarization session.
    """
    from deepagents.middleware.summarization import SummarizationToolMiddleware
    from deepagents.middleware.summarization import TruncateArgsSettings as DeepagentsTruncateArgs
    from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware

    keep = ("messages", settings.keep_messages)
    ta = settings.truncate_args
    truncate_args = DeepagentsTruncateArgs(
        trigger=("tokens", ta.trigger) if ta.enabled and ta.trigger is not None else None,
        keep=keep,
        max_length=ta.max_length,
    )
    token_counter = _token_counter()
    summarizer = _compaction_summarizer_class()(
        model,
        backend=backend,
        trigger=("tokens", _clamp_to_model_window(settings.trigger, agent_model if agent_model is not None else model)),
        keep=keep,
        summary_prompt=_summary_prompt(settings.custom_instructions),
        token_counter=token_counter,
        trim_tokens_to_summarize=None,
        truncate_args_settings=truncate_args,
    )

    built: list[Any] = [summarizer]
    clear = settings.clear_tool_results
    if clear.enabled:
        # Inside the summarizer: it sees (and offloads) the original tool results, and this edit then
        # counts the already-summarized messages rather than the full raw history.
        edit = ClearToolUsesEdit(trigger=clear.trigger, keep=clear.keep_recent, exclude_tools=clear.exclude_tools)
        built.append(ContextEditingMiddleware(edits=[edit], token_counter=token_counter))
    if settings.enable_manual_tool:
        built.append(SummarizationToolMiddleware(summarizer))
    return built
