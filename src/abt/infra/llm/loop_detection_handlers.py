"""Shared warn/critical handler choke point for loop detection.

Detectors produce :class:`DetectorHit` values; handler functions apply
``advise`` / ``terminate`` / ``synthesize`` / ``reflect`` uniformly for both
``warn_threshold`` and ``critical_threshold``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.messages import HumanMessage, RemoveMessage

from abt.infra.llm.constants import ABT_RUN_WARNING_LOOP
from abt.infra.llm.loop_reflection import ReflectionSettings, invoke_loop_reflection
from abt.infra.llm.run_stop import GUARD_SUMMARY_KEY, SYNTHESIS_TRIGGER, stop_updates
from abt.log import get_logger

logger = get_logger(__name__)

# Dedup marker in HumanMessage.additional_kwargs (keeps user-facing prompt clean).
LOOP_DETECTION_DEDUP_KEY = "abt_loop_detection_dedup"

LoopHandlerMode = Literal["advise", "terminate", "synthesize", "reflect", "rollback"]
# Critical-level handlers (``advise`` is warn-only).
OnCriticalMode = Literal["terminate", "synthesize", "reflect", "rollback"]
ThresholdLevel = Literal["warn", "critical"]

# The critical prompt omits the detector and reason: the model's reply is the run's answer, and a model
# told "loop detected" reports it to the user as an incident instead of answering the question.
_LOOP_SYNTHESIS_PROMPT_CRITICAL = (
    "[loop_detection:synthesize] Stop calling tools. Using only evidence already in this conversation, "
    "produce your best final answer now. Do not mention this notice."
)

_LOOP_SYNTHESIS_PROMPT_WARN = (
    "[loop_detection:synthesize] Possible investigation loop ({detector}: {reason}). "
    "Before continuing, briefly summarize verified findings from this conversation. "
    "You may resume tool calls afterward if a different approach is warranted."
)


def synthesis_prompt(level: ThresholdLevel, detector: str, reason: str) -> str:
    template = _LOOP_SYNTHESIS_PROMPT_CRITICAL if level == "critical" else _LOOP_SYNTHESIS_PROMPT_WARN
    return template.format(detector=detector, reason=reason)


@dataclass(frozen=True)
class DetectorHit:
    """One detector firing at warn or critical threshold."""

    level: ThresholdLevel
    detector: str
    reason: str
    mode: LoopHandlerMode
    dedup_key: str | None = None
    tool: str = ""


@dataclass
class HandlerRuntime:
    """Per-run mutable flags coordinating multi-phase handlers (synthesize)."""

    synthesis_requested: bool = False
    synthesis_exits_run: bool = True
    run_blocked: bool = False
    #: Detectors that already spent their one rollback this run; each detector gets its own.
    rolled_back: list[str] = field(default_factory=list)
    #: The hit that requested the exiting synthesis turn; recorded on the closing message.
    stop_detector: str = ""
    stop_reason: str = ""


def advise_message(detector: str, reason: str) -> str:
    return f"[loop_detection:{detector}] {reason}"


_REFLECT_OUTPUT_SCHEMA_MAX_SUMMARY = 500


def _brief_reflection_summary(text: str, *, max_chars: int = _REFLECT_OUTPUT_SCHEMA_MAX_SUMMARY) -> str:
    """Trim reflection prose for output-schema agents (drop Slack-style headings)."""
    summary = text.strip()
    if not summary:
        return ""
    lines = [ln for ln in summary.splitlines() if not ln.strip().startswith("#")]
    summary = " ".join(ln.strip() for ln in lines if ln.strip())
    if len(summary) > max_chars:
        summary = summary[: max_chars - 3] + "..."
    return summary


def reflect_injection_body(
    hit: DetectorHit,
    reflection_text: str,
    *,
    output_schema_tool_name: str | None = None,
) -> str:
    """Build the injected HumanMessage body for loop reflection handling.

    Used both for the normal reflection/advisory path and, when
    ``output_schema_tool_name`` is set, for the final structured-output turn
    that instructs the model to return the named schema tool JSON.
    """
    marker = f"[loop_detection:{hit.detector}]"
    if output_schema_tool_name:
        body = (
            f"{marker} Use evidence above. "
            f"Return your `{output_schema_tool_name}` JSON now — do not write Slack markdown."
        )
        summary = _brief_reflection_summary(reflection_text)
        if summary:
            body += f"\n\nBrief summary: {summary}"
        return body
    return advise_message(hit.detector, reflection_text)


def advise_dedup_key(detector: str, tool_signature: str) -> str:
    return f"[loop_detection:{detector}] '{tool_signature}'"


def action_dedup_key(level: ThresholdLevel, mode: LoopHandlerMode, detector: str, tool_signature: str) -> str:
    return f"[loop_detection:{level}:{mode}:{detector}] '{tool_signature}'"


def handler_already_emitted(messages: list[Any], dedup_key: str) -> bool:
    """Return True if a handler message with the same dedup key was already injected."""
    for msg in messages:
        if getattr(msg, "type", "") != "human":
            continue
        kwargs = getattr(msg, "additional_kwargs", None) or {}
        if kwargs.get(LOOP_DETECTION_DEDUP_KEY) == dedup_key:
            return True
        content = getattr(msg, "content", "") or ""
        if isinstance(content, str) and content.startswith(dedup_key):
            return True
    return False


def handler_human_message(hit: DetectorHit, body: str, *, carries_summary: bool = False) -> HumanMessage:
    """Build a handler HumanMessage; store dedup metadata out-of-band when available.

    *carries_summary* marks a body that is a model-written summary of verified progress, which a later
    synthesis must keep (see :data:`~abt.infra.llm.run_stop.GUARD_SUMMARY_KEY`).
    """
    kwargs: dict[str, Any] = {LOOP_DETECTION_DEDUP_KEY: hit.dedup_key} if hit.dedup_key else {}
    if carries_summary:
        kwargs[GUARD_SUMMARY_KEY] = True
    return HumanMessage(content=body, additional_kwargs=kwargs)


def _reflect_unavailable_mode(level: ThresholdLevel) -> LoopHandlerMode:
    """Sync path cannot invoke the reflection model; degrade gracefully by level."""
    return "advise" if level == "warn" else "terminate"


def _reflect_failure_update(hit: DetectorHit, runtime: HandlerRuntime) -> dict[str, Any]:
    """Fallback when async reflection is unavailable or fails."""
    if hit.level == "critical":
        return loop_exit(hit, runtime)
    return _advise_update(hit)


def _advise_update(hit: DetectorHit) -> dict[str, Any]:
    return {"messages": [handler_human_message(hit, advise_message(hit.detector, hit.reason))]}


def loop_exit(hit: DetectorHit, runtime: HandlerRuntime, *, text: str = "") -> dict[str, Any]:
    """End the run for *hit*. *text* is model-written or empty (see :mod:`abt.infra.llm.run_stop`)."""
    runtime.run_blocked = True
    return stop_updates(ABT_RUN_WARNING_LOOP, text=text, detector=hit.detector, reason=hit.reason)


_ROLLBACK_RECOVERY_TEMPLATE = (
    "[loop_detection:rollback] Previous approach was repeating ({detector}: {reason}). "
    "Messages after last productive step have been removed. "
    "Progress preserved: {summary}. Try a different strategy."
)

_ROLLBACK_SUMMARY_MAX_CHARS = 300


def _find_rollback_checkpoint(messages: list[Any]) -> int | None:
    """Find the checkpoint just before duplicated tool-result content first recurs.

    Scans forward through substantive ToolMessage results, skipping errors/empties.
    If the most recent result's content hash already occurred earlier — whether
    back-to-back or interleaved with other calls, e.g. an A,B,A,B alternating
    pattern — the checkpoint is the entry right before that earlier
    occurrence, discarding the whole unproductive episode including anything
    sandwiched between the two copies. Falls back to the earliest entry when
    the duplicated content spans the entire history, or to the most recent
    entry when nothing repeats at all.
    """
    from abt.infra.llm.loop_detection.message_parsing import hash_args, is_tool_empty, is_tool_error

    substantive: list[tuple[int, str]] = []  # (message index, content hash), chronological
    for i, msg in enumerate(messages):
        if getattr(msg, "type", "") != "tool":
            continue
        if is_tool_error(msg) or is_tool_empty(msg):
            continue
        content = getattr(msg, "content", "") or ""
        if isinstance(content, list):
            content = " ".join(str(c) for c in content)
        name = getattr(msg, "name", "") or ""
        substantive.append((i, hash_args(f"{name}:{content}")))

    if not substantive:
        return None

    tail_hash = substantive[-1][1]
    earliest_pos = next(pos for pos, (_, h) in enumerate(substantive) if h == tail_hash)
    if earliest_pos == len(substantive) - 1:
        return substantive[-1][0]  # tail content is unique — nothing to roll back past
    return substantive[max(earliest_pos - 1, 0)][0]


def _summarize_checkpoint(msg: Any) -> str:
    content = getattr(msg, "content", "") or ""
    if isinstance(content, list):
        content = " ".join(str(c) for c in content)
    content = str(content).strip()
    if len(content) > _ROLLBACK_SUMMARY_MAX_CHARS:
        return content[: _ROLLBACK_SUMMARY_MAX_CHARS - 3] + "..."
    return content or "(tool completed successfully)"


def handle_rollback(
    hit: DetectorHit,
    messages: list[Any],
    *,
    runtime: HandlerRuntime,
) -> dict[str, Any]:
    """Truncate to last productive checkpoint and inject recovery prompt.

    Each detector gets one rollback. When it is spent, or there is no checkpoint to return to,
    a critical hit ends the run but a warning only advises: another detector's earlier rollback
    is not evidence that this one is a loop, and a warning must never end a run.
    """
    checkpoint_idx = None if hit.detector in runtime.rolled_back else _find_rollback_checkpoint(messages)
    if checkpoint_idx is None:
        logger.warning("[LOOP_DETECT] rollback unavailable for %r at %s", hit.detector, hit.level)
        return loop_exit(hit, runtime) if hit.level == "critical" else _advise_update(hit)

    remove_msgs: list[RemoveMessage] = []
    for msg in messages[checkpoint_idx + 1 :]:
        msg_id = getattr(msg, "id", None)
        if msg_id:
            remove_msgs.append(RemoveMessage(id=msg_id))

    summary = _summarize_checkpoint(messages[checkpoint_idx])
    recovery = HumanMessage(
        content=_ROLLBACK_RECOVERY_TEMPLATE.format(
            detector=hit.detector,
            reason=hit.reason,
            summary=summary,
        ),
        additional_kwargs={LOOP_DETECTION_DEDUP_KEY: hit.dedup_key} if hit.dedup_key else {},
    )

    runtime.rolled_back.append(hit.detector)
    return {"messages": [*remove_msgs, recovery]}


def resolve_threshold_hit(
    *,
    level: ThresholdLevel,
    detector: str,
    advise_reason: str,
    mode: LoopHandlerMode,
    dedup_signature: str,
    messages: list[Any],
) -> DetectorHit | None:
    """Build a :class:`DetectorHit` for warn-level firing, applying dedup when needed."""
    if mode == "advise":
        dedup_key = advise_dedup_key(detector, dedup_signature)
        if handler_already_emitted(messages, dedup_key):
            return None
        return DetectorHit(
            level=level,
            detector=detector,
            reason=advise_reason,
            mode="advise",
            dedup_key=dedup_key,
        )
    dedup_key = action_dedup_key(level, mode, detector, dedup_signature)
    if handler_already_emitted(messages, dedup_key):
        return None
    return DetectorHit(
        level=level,
        detector=detector,
        reason=advise_reason,
        mode=mode,
        dedup_key=dedup_key,
    )


def handle_detector_hit_sync(
    hit: DetectorHit,
    messages: list[Any],
    *,
    runtime: HandlerRuntime,
    reflection_model: Any | None = None,
    reflection_settings: ReflectionSettings | None = None,
) -> dict[str, Any] | None:
    """Apply handler mode for a warn or critical hit (sync path)."""
    mode = hit.mode
    exits_run = hit.level == "critical"

    if mode == "reflect":
        fallback = _reflect_unavailable_mode(hit.level)
        if reflection_model is None:
            logger.warning(
                "[LOOP_DETECT] on_%s=reflect for %r but no reflection model — falling back to %s",
                hit.level,
                hit.detector,
                fallback,
            )
            mode = fallback
        else:
            logger.warning(
                "[LOOP_DETECT] on_%s=reflect unavailable on sync path for %r — falling back to %s",
                hit.level,
                hit.detector,
                fallback,
            )
            mode = fallback

    if mode == "terminate":
        return loop_exit(hit, runtime)

    if mode == "rollback":
        return handle_rollback(hit, messages, runtime=runtime)

    if mode == "synthesize":
        runtime.synthesis_requested = True
        runtime.synthesis_exits_run = exits_run
        if exits_run:
            runtime.run_blocked = True
            runtime.stop_detector, runtime.stop_reason = hit.detector, hit.reason
        return {
            "messages": [
                handler_human_message(hit, synthesis_prompt(hit.level, hit.detector, hit.reason)),
            ]
        }

    # advise
    return {
        "messages": [
            handler_human_message(hit, advise_message(hit.detector, hit.reason)),
        ]
    }


async def handle_detector_hit_async(
    hit: DetectorHit,
    messages: list[Any],
    *,
    runtime: HandlerRuntime,
    reflection_model: Any | None,
    reflection_settings: ReflectionSettings | None,
    synthesis_model_factory: Any | None = None,
    synthesis_settings: Any | None = None,
    output_schema_tool_name: str | None = None,
    output_schema: type | None = None,
    thread_messages: list[Any] | None = None,
) -> dict[str, Any] | None:
    """Apply handler mode for a warn or critical hit (async path — supports reflect + synthesis model).

    *messages* is the current turn, which the detectors count; *thread_messages* (default: *messages*) is the
    whole thread, which a synthesis model needs because a follow-up is often only answerable from earlier turns.
    ``terminate`` and an exhausted ``rollback`` end the run without a model call; ``synthesize`` is the opt-in
    for an answer.
    """
    thread = messages if thread_messages is None else thread_messages
    mode = hit.mode
    exits_run = hit.level == "critical"

    if mode == "synthesize" and synthesis_model_factory is not None and synthesis_settings is not None:
        from abt.infra.llm.synthesis import invoke_synthesis

        if exits_run:
            trigger = SYNTHESIS_TRIGGER
        else:
            trigger = (
                f"Loop detected ({hit.detector}: {hit.reason}). "
                "Summarise verified progress so far. The agent will continue afterward."
            )
        text = await invoke_synthesis(
            model_factory=synthesis_model_factory,
            messages=thread,
            settings=synthesis_settings,
            trigger_reason=trigger,
            output_schema=output_schema,
        )
        if text:
            if exits_run:
                return loop_exit(hit, runtime, text=text)
            runtime.synthesis_requested = True
            runtime.synthesis_exits_run = False
            return {
                "messages": [
                    handler_human_message(hit, advise_message(hit.detector, text), carries_summary=True),
                ]
            }
        logger.warning("[LOOP_DETECT] synthesis model returned empty — falling back to executor synthesize")

    if mode == "reflect":
        if reflection_model is None:
            logger.warning(
                "[LOOP_DETECT] on_%s=reflect for %r but no reflection model — falling back to %s",
                hit.level,
                hit.detector,
                _reflect_unavailable_mode(hit.level),
            )
            return _reflect_failure_update(hit, runtime)
        settings = reflection_settings or ReflectionSettings()
        try:
            text = await invoke_loop_reflection(
                model=reflection_model,
                messages=messages,
                settings=settings,
                loop_reason=hit.reason,
                detector=hit.detector,
                level=hit.level,
            )
        except Exception as exc:
            logger.warning(
                "[LOOP_DETECT] reflection invoke failed: %s — falling back to %s",
                exc,
                _reflect_unavailable_mode(hit.level),
            )
            return _reflect_failure_update(hit, runtime)
        if not text.strip():
            logger.warning(
                "[LOOP_DETECT] reflection returned empty content for %r — falling back to %s",
                hit.detector,
                _reflect_unavailable_mode(hit.level),
            )
            return _reflect_failure_update(hit, runtime)
        if exits_run:
            runtime.run_blocked = True
            if output_schema_tool_name:
                runtime.synthesis_requested = True
                runtime.synthesis_exits_run = True
                runtime.stop_detector, runtime.stop_reason = hit.detector, hit.reason
                return {
                    "messages": [
                        handler_human_message(
                            hit,
                            reflect_injection_body(
                                hit,
                                text,
                                output_schema_tool_name=output_schema_tool_name,
                            ),
                        ),
                    ]
                }
            return loop_exit(hit, runtime, text=text)
        return {
            "messages": [
                handler_human_message(
                    hit,
                    reflect_injection_body(
                        hit,
                        text,
                        output_schema_tool_name=output_schema_tool_name,
                    ),
                    carries_summary=True,
                ),
            ]
        }

    return handle_detector_hit_sync(
        hit,
        messages,
        runtime=runtime,
        reflection_model=reflection_model,
        reflection_settings=reflection_settings,
    )


def after_synthesis_turn(runtime: HandlerRuntime) -> dict[str, Any] | None:
    """Called from middleware ``after_model`` when a synthesis turn completes."""
    if not runtime.synthesis_requested:
        return None
    runtime.synthesis_requested = False
    if not runtime.synthesis_exits_run:
        return None
    return stop_updates(ABT_RUN_WARNING_LOOP, detector=runtime.stop_detector, reason=runtime.stop_reason)
