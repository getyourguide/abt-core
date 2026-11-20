"""The one place a runtime guard ends a run.

Loop detection, the token budget, the model-call limit, the wall-clock timeout and the progress tracker all end a run
early. None of them writes its own sentence ("Loop detected: ...", "Token budget exhausted...") into
the closing ``AIMessage``: a guard's diagnostics would otherwise become the agent's answer, streamed
to the user, stored in ``RunResult.text`` and relayed to downstream agents as if it were a finding.

The contract enforced here:

* A closing message's *content* is only what the model wrote (a synthesis of the evidence already
  in the thread), and is empty when no synthesis is available. Guards never author it.
* Why the run stopped travels as typed metadata (``additional_kwargs``), which
  :func:`stop_from_message` reads back into ``RunResult.stop``.

Every guard goes through :func:`stop_updates` / :func:`finalize_stopped_run`; a test fails if
any other module writes the stop markers. The sync hooks cannot call a model, so they always end
with an empty answer; only the async path (the one abt runs) can synthesize one.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage

from abt.contracts.types import RunStop
from abt.infra.llm.constants import ABT_RUN_STOP_KEY, ABT_RUN_WARNING_KEY
from abt.log import get_logger

logger = get_logger(__name__)

#: Handed to the synthesis model instead of the guard's reason: the stop is operator-facing and a
#: model that is told "loop detected" tends to report it as an incident in the user's systems.
SYNTHESIS_TRIGGER = "The agent can no longer call tools. Write its final answer from the evidence in the conversation."


#: Prefixes of the instructions guards inject into the thread for the agent (``[loop_detection:...]``,
#: ``[run_timeout]``, ``[model_call_limit]``). They are not evidence, so a summary must not draw on them.
_NOTICE_PREFIXES = ("[loop_detection:", "[run_timeout]", "[model_call_limit]")


#: Set on a notice whose body is a model-written summary of verified progress (a warn-level synthesis or
#: reflection). Unlike the bare instructions above it is evidence, so a later synthesis keeps it.
GUARD_SUMMARY_KEY = "abt_guard_summary"


def is_guard_notice(message: Any) -> bool:
    """Whether *message* is a runtime instruction addressed to the agent rather than conversation."""
    content = getattr(message, "content", "")
    if (getattr(message, "additional_kwargs", None) or {}).get(GUARD_SUMMARY_KEY):
        return False
    return getattr(message, "type", "") == "human" and isinstance(content, str) and content.startswith(_NOTICE_PREFIXES)


def is_final_answer(messages: list[Any], *, schema_tool_name: str = "") -> bool:
    """Whether the thread already ends with the model's finished answer.

    A turn of text with no tool calls (or the ``output_schema`` tool call) ends the run by itself. A guard
    that fires on it would only stop a run that is over, and mark it partial.
    """
    last = messages[-1] if messages else None
    if not isinstance(last, AIMessage):
        return False
    if last.tool_calls:
        return bool(schema_tool_name) and any(call.get("name") == schema_tool_name for call in last.tool_calls)
    return bool(str(last.text).strip())


def stop_message(kind: str, *, text: str = "", detector: str = "", reason: str = "") -> AIMessage:
    """Closing message for a guard-ended run; *text* must be model-written or empty."""
    return AIMessage(
        content=text,
        additional_kwargs={ABT_RUN_WARNING_KEY: kind, ABT_RUN_STOP_KEY: {"detector": detector, "reason": reason}},
    )


def stop_from_message(message: Any) -> RunStop | None:
    """Read the stop recorded by :func:`stop_message`, or ``None`` for an ordinary message."""
    kwargs = getattr(message, "additional_kwargs", None) or {}
    kind = kwargs.get(ABT_RUN_WARNING_KEY)
    if not kind:
        return None
    detail = kwargs.get(ABT_RUN_STOP_KEY) or {}
    return RunStop(kind=str(kind), detector=str(detail.get("detector", "")), reason=str(detail.get("reason", "")))


def stop_updates(
    kind: str,
    *,
    text: str = "",
    detector: str = "",
    reason: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """State update that ends the run with a closing message built by :func:`stop_message`."""
    return {
        "jump_to": "end",
        "messages": [stop_message(kind, text=text, detector=detector, reason=reason)],
        **(extra or {}),
    }


async def finalize_stopped_run(
    *,
    kind: str,
    detector: str = "",
    reason: str = "",
    messages: list[Any],
    synthesis_model_factory: Callable[[], Any] | None,
    synthesis_settings: Any | None,
    output_schema: type | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """End the run, writing the answer from the thread's evidence when a synthesis model is set.

    Without one, or when it returns nothing, the answer is empty: an honest "no answer" the caller
    reports as a stopped run, never a guard sentence passed off as one.
    """
    text = ""
    if synthesis_model_factory is not None and synthesis_settings is not None:
        from abt.infra.llm.synthesis import invoke_synthesis

        text = await invoke_synthesis(
            model_factory=synthesis_model_factory,
            messages=messages,
            settings=synthesis_settings,
            trigger_reason=SYNTHESIS_TRIGGER,
            output_schema=output_schema,
        )
        if not text:
            logger.warning("[RUN_STOP] synthesis returned nothing for %s (%s) — ending with no answer", kind, detector)
    return stop_updates(kind, text=text, detector=detector, reason=reason, extra=extra)
