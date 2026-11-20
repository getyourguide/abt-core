"""Innermost middleware guard: makes the messages in the history valid for any provider.

Several repairs, all applied to the exact messages that hit the provider:

* **Orphaned tool_call/tool_result pairs.** When context-management middleware (compaction,
  summarisation) slices message history on a token/count boundary it can drop ToolMessages
  that match an AIMessage's tool_calls, leaving Bedrock ConverseStream with unpaired tool_use
  blocks → ValidationException. For each tool_call_id with no matching ToolMessage a synthetic
  placeholder is injected immediately after the AIMessage that made the call.
* **Blank tool results.** A tool that succeeds silently (``gh pr review``, ``gh issue close``)
  yields an empty ToolMessage. Anthropic accepts it; an OpenAI-compatible gateway that converts
  the history to the Responses API drops the empty ``output`` and rejects the request
  (``Missing required parameter: 'input[N].output'``), and Bedrock rejects blank text blocks.
  Every blank result is replaced with :data:`EMPTY_TOOL_RESULT`, whatever tool or middleware
  produced it and whether it was just created or restored from a checkpoint.
* **Blank text parts in a reply.** A streamed reply from a model that thinks first is stored as
  ``["", {"type": "thinking", ...}, "answer"]``. langchain-anthropic drops an empty ``{"type": "text"}``
  block but sends a bare ``""`` as ``{"type": "text", "text": ""}``, which Anthropic rejects (``text content
  blocks must be non-empty``) on every later turn of a thread that replays that reply from its checkpoint.
* **Unresolved offloaded media.** With ``flags.offload_binary_content`` deepagents keeps a reference
  (``deepagents_blob``) instead of the bytes and swaps the bytes back in before each model call. A
  thread checkpointed that way and continued with the flag off (a rollback) would send the bare
  reference to the provider, which rejects it (``KeyError: 'source'`` from the Bedrock converter) on
  every later run of that thread. Any reference still present here becomes a text notice.

This middleware must be appended last (after all skill/filesystem middleware)
in create_agent_from_config so it fires on the exact messages that hit the
provider.  Both repairs are no-ops on a well-formed history; repair_tool_messages returns
None without allocating a new list in the common case.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from abt.log import get_logger

logger = get_logger(__name__)

#: What the model sees in place of a tool result that carried no content.
EMPTY_TOOL_RESULT = "(tool returned no output)"
#: Same, for a result flagged ``status="error"`` — "no output" alone would read as a silent success.
EMPTY_TOOL_ERROR = "(tool failed and gave no error text)"
#: Content-block key deepagents uses for offloaded media (``deepagents.middleware._blob_offload``); pinned in the contract tests.
OFFLOADED_MEDIA_KEY = "deepagents_blob"
#: What the model sees in place of offloaded media that was not swapped back in.
OFFLOADED_MEDIA_UNAVAILABLE = (
    "[Binary content from an earlier read is no longer available. Re-read the file if you still need it.]"
)


def _find_orphans(messages: list[Any]) -> dict[int, list[str]] | None:
    """Return {message_index: [orphaned_tc_ids]} or None if no orphans exist.

    Two-pass: collect all answered tool_call_ids first (ToolMessage can appear
    before or after its paired AIMessage in edge-case histories), then find
    AIMessages whose tool_calls have no matching ToolMessage anywhere.
    """
    answered: set[str] = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}

    orphans_by_idx: dict[int, list[str]] = {}
    for i, msg in enumerate(messages):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            orphans = [tc["id"] for tc in msg.tool_calls if tc.get("id") and tc["id"] not in answered]
            if orphans:
                orphans_by_idx[i] = orphans

    return orphans_by_idx or None


def _is_blank(content: Any) -> bool:
    """True when *content* carries nothing a provider would accept as a tool result.

    Covers ``""``/whitespace, ``[]`` and a list made only of blank text blocks. A list holding
    any other block (image, file, ...) is real content.
    """
    if isinstance(content, str):
        # ``str.strip()`` would copy a multi-megabyte result on every model call; ``isspace`` stops
        # at the first non-space character.
        return not content or content.isspace()
    if isinstance(content, list):
        return all(_is_blank_text_part(block) for block in content)
    return False


def _is_blank_text_part(part: Any) -> bool:
    if isinstance(part, str):
        return _is_blank(part)
    return isinstance(part, dict) and part.get("type") == "text" and _is_blank(part.get("text") or "")


def _has_blank_text_part(message: Any) -> bool:
    """True when list content holds a blank text part the provider would reject, and a repair can drop it.

    A message that is blank in full has no valid shape to fall back to, unless its tool calls carry it. (A
    blank tool result is replaced by a placeholder instead.)
    """
    content = getattr(message, "content", None)
    if not isinstance(content, list) or not content:
        return False
    blank = [_is_blank_text_part(part) for part in content]
    return any(blank) and (not all(blank) or bool(getattr(message, "tool_calls", None)))


def _without_blank_text_parts(message: Any) -> Any:
    return message.model_copy(update={"content": [p for p in message.content if not _is_blank_text_part(p)]})


def _has_offloaded_media(message: Any) -> bool:
    content = getattr(message, "content", None)
    return isinstance(content, list) and any(isinstance(b, dict) and OFFLOADED_MEDIA_KEY in b for b in content)


def _without_offloaded_media(message: Any) -> Any:
    notice = {"type": "text", "text": OFFLOADED_MEDIA_UNAVAILABLE}
    content = [notice if isinstance(b, dict) and OFFLOADED_MEDIA_KEY in b else b for b in message.content]
    return message.model_copy(update={"content": content})


def repair_tool_messages(messages: list[Any]) -> list[Any] | None:
    """Return a repaired message list, or None if no repair was needed."""
    orphans_by_idx = _find_orphans(messages) or {}
    blank_count = sum(1 for m in messages if isinstance(m, ToolMessage) and _is_blank(m.content))
    has_media_refs = any(_has_offloaded_media(m) for m in messages)
    has_blank_parts = any(_has_blank_text_part(m) for m in messages)
    if not orphans_by_idx and not blank_count and not has_media_refs and not has_blank_parts:
        return None

    if blank_count:
        # Expected, not a fault — and the state keeps the blank result, so this repeats on every
        # later model call of the run.
        logger.debug("[TOOL_MESSAGE_REPAIR] %d blank tool result(s) replaced", blank_count)

    repaired: list[Any] = []
    for i, msg in enumerate(messages):
        # Copy rather than mutate: the same message objects back the graph state and checkpoints.
        if isinstance(msg, ToolMessage) and _is_blank(msg.content):
            placeholder = EMPTY_TOOL_ERROR if msg.status == "error" else EMPTY_TOOL_RESULT
            msg = msg.model_copy(update={"content": placeholder})
        if has_media_refs and _has_offloaded_media(msg):
            msg = _without_offloaded_media(msg)
        if has_blank_parts and _has_blank_text_part(msg):
            msg = _without_blank_text_parts(msg)
        repaired.append(msg)
        if i in orphans_by_idx:
            logger.warning(
                "[TOOL_MESSAGE_REPAIR] %d orphaned tool_call(s) repaired: %s",
                len(orphans_by_idx[i]),
                orphans_by_idx[i],
            )
            for tc_id in orphans_by_idx[i]:
                repaired.append(
                    ToolMessage(
                        content="(tool result unavailable — truncated from context)",
                        tool_call_id=tc_id,
                    )
                )

    return repaired


class ToolMessageRepairMiddleware(AgentMiddleware):
    """Repair orphaned tool_calls, blank tool results and blank reply parts before each model call."""

    @property
    def name(self) -> str:
        return "ToolMessageRepairMiddleware"

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        repaired = repair_tool_messages(request.messages)
        if repaired is not None:
            request = request.override(messages=repaired)
        return handler(request)

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        repaired = repair_tool_messages(request.messages)
        if repaired is not None:
            request = request.override(messages=repaired)
        return await handler(request)
