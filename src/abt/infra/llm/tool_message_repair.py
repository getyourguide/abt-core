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
* **Altered thinking blocks.** Anthropic rejects a replayed assistant turn whose thinking blocks differ from what it
  returned. A turn that thinks twice before calling a tool is stored without stream index 1 and always fails this way.
  The repair is reactive: on that error, retry with fewer thinking blocks (:func:`thinking_replay_fallbacks`).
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

import re
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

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


#: Provider message for a replayed assistant turn whose thinking blocks were altered or reordered.
_THINKING_REPLAY_ERROR = re.compile(
    r"thinking.{0,40}blocks in the latest assistant message cannot be modified", re.I | re.S
)
_THINKING_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def is_thinking_replay_error(exc: BaseException) -> bool:
    """True for Anthropic's 400 on a replayed assistant turn whose thinking blocks no longer match the response."""
    status = getattr(exc, "status_code", None)
    return status in (None, 400) and _THINKING_REPLAY_ERROR.search(str(exc)) is not None


def _is_thinking_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") in _THINKING_BLOCK_TYPES


def _with_thinking_blocks(messages: list[Any], keep: Callable[[list[Any]], list[Any]]) -> list[Any] | None:
    """Rewrite the thinking blocks of the trailing tool loop (the AI messages after the last human turn).

    Anthropic only checks the latest assistant turn, which is the whole loop of AI/tool messages since the last
    human message; older turns are left alone. *keep* maps one message's thinking blocks to the ones to keep.
    Returns None when no message changes.
    """
    last_human = max((i for i, m in enumerate(messages) if isinstance(m, HumanMessage)), default=-1)
    changed = False
    rewritten: list[Any] = []
    for i, msg in enumerate(messages):
        content = getattr(msg, "content", None)
        if i > last_human and isinstance(msg, AIMessage) and isinstance(content, list):
            thinking = [b for b in content if _is_thinking_block(b)]
            kept = keep(thinking)
            if len(kept) != len(thinking):
                kept_ids = {id(b) for b in kept}
                msg = msg.model_copy(
                    update={"content": [b for b in content if not _is_thinking_block(b) or id(b) in kept_ids]}
                )
                changed = True
        rewritten.append(msg)
    return rewritten if changed else None


def thinking_replay_fallbacks(messages: list[Any]) -> Iterator[tuple[str, list[Any]]]:
    """Yield ``(label, messages)`` retries for :func:`is_thinking_replay_error`, least lossy first.

    1. ``first_thinking_only``: each AI message of the trailing tool loop keeps its first thinking block, which is
       the shape of a turn that thought once and replays fine.
    2. ``no_thinking``: the loop keeps none.

    A rung that would not change the messages is skipped, so a loop without extra thinking yields nothing.
    """
    first_only = _with_thinking_blocks(messages, lambda blocks: blocks[:1])
    if first_only is not None:
        yield "first_thinking_only", first_only
    none = _with_thinking_blocks(messages, lambda blocks: [])
    if none is not None:
        yield "no_thinking", none


class ToolMessageRepairMiddleware(AgentMiddleware):
    """Repair orphaned tool_calls, blank tool results and blank reply parts before each model call.

    Also recovers a model call the provider rejected for altered thinking blocks, by retrying it with the trailing
    tool loop's thinking blocks reduced (see :func:`thinking_replay_fallbacks`).
    """

    @property
    def name(self) -> str:
        return "ToolMessageRepairMiddleware"

    @staticmethod
    def _repaired(request: Any) -> Any:
        repaired = repair_tool_messages(request.messages)
        return request if repaired is None else request.override(messages=repaired)

    @staticmethod
    def _log_recovery(label: str, exc: BaseException) -> None:
        logger.warning("[THINKING_REPLAY_RECOVERY] retrying the model call with %s after: %s", label, exc)

    def wrap_model_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        request = self._repaired(request)
        try:
            return handler(request)
        except Exception as exc:
            if not is_thinking_replay_error(exc):
                raise
            for label, messages in thinking_replay_fallbacks(request.messages):
                self._log_recovery(label, exc)
                try:
                    return handler(request.override(messages=messages))
                except Exception as retry_exc:
                    if not is_thinking_replay_error(retry_exc):
                        raise
            raise

    async def awrap_model_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        request = self._repaired(request)
        try:
            return await handler(request)
        except Exception as exc:
            if not is_thinking_replay_error(exc):
                raise
            for label, messages in thinking_replay_fallbacks(request.messages):
                self._log_recovery(label, exc)
                try:
                    return await handler(request.override(messages=messages))
                except Exception as retry_exc:
                    if not is_thinking_replay_error(retry_exc):
                        raise
            raise
