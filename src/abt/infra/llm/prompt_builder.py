"""Prompt construction helpers for agent invocations."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from langchain_core.messages import BaseMessage, HumanMessage

from abt.log import get_logger

if TYPE_CHECKING:
    from abt.infra.llm.image_support import ImageAttachment

logger = get_logger(__name__)

#: Last-resort user turn when a node has neither its own turn nor any upstream context.
#: The messages API requires at least one user message, and here there is genuinely nothing
#: to say — every instruction already lives in the agent's system prompt. This is the only
#: place abt-core still synthesizes user speech, because it is the only place it must.
_BARE_GO_SIGNAL = "Proceed with your task."


def build_messages(
    prompt: str,
    thread_context: str | None = None,
    few_shots: Sequence[BaseMessage] | None = None,
    images: Sequence[ImageAttachment] | None = None,
) -> list[BaseMessage]:
    """Build the message list: few-shot sequences, then the user turn(s).

    ``thread_context``, when present, becomes its own ``HumanMessage`` verbatim — no wrapper tag,
    no framing label. A node with its own turn (``prompt`` non-empty) gets two ``HumanMessage``s
    — the context, then the real task. The one invariant this function guarantees is narrower:
    whichever messages it emits, the *last* one always carries real, actionable content. It's
    never a content-free filler turn — mirroring how deepagents dispatches a subagent
    (``[HumanMessage(content=description)]``: one message, and its content *is* the task, never
    a task-shaped message plus a separate empty go-signal).

    ``prompt`` is empty when the caller has no turn of its own — a workflow node that declares
    no ``prompts:``/``sources:`` and just acts on its predecessor's output (see
    ``dispatch_run.workflow_phase._entry_prompt``). In that case *thread_context* is not
    background to some other task, it **is** the task, and is the only message emitted.

    Framing this wrong is not cosmetic, and the damage is provider-independent. Emitting a
    "this is not your task" label plus a content-free go-signal says exactly that and then
    supplies no task. Anthropic merely hides it: ``_merge_messages`` collapses consecutive
    ``HumanMessage``s into one self-contradictory turn, whereas OpenAI (no merging) leaves a
    second user message carrying no task at all. A real incident traced to exactly this had a
    formatter agent reply to an end user asking what its own task was, naming an internal agent
    as it did so. Both shapes are pinned in ``tests/unit/test_prompt_builder.py``.
    """
    messages: list[BaseMessage] = list(few_shots) if few_shots else []
    if few_shots:
        logger.info("Prepended %d few-shot messages", len(messages))

    if thread_context:
        messages.append(HumanMessage(content=thread_context))

    if (prompt or "").strip():
        messages.append(HumanMessage(content=prompt))
    elif not thread_context:
        messages.append(HumanMessage(content=_BARE_GO_SIGNAL))

    if images:
        _attach_images(messages, images)

    return messages


def _attach_images(messages: list[BaseMessage], images: Sequence[ImageAttachment]) -> None:
    """Promote the last HumanMessage to multimodal content (text + image/file blocks).

    LangChain accepts ``content`` as either ``str`` or ``list[dict]``. Each
    attachment's standard ``image``/``file`` block (see
    :meth:`ImageAttachment.to_content_block`) is recognized generically across all
    registered providers — LangChain converts it to each provider's native format.
    """
    from abt.infra.llm.image_support import MAX_IMAGES_PER_MESSAGE

    if not messages:
        return
    last = messages[-1]
    if not isinstance(last, HumanMessage):
        logger.warning("Cannot attach images: last message is %s, not HumanMessage", type(last).__name__)
        return

    capped = list(images[:MAX_IMAGES_PER_MESSAGE])
    if len(images) > MAX_IMAGES_PER_MESSAGE:
        logger.warning("Capping images from %d to %d", len(images), MAX_IMAGES_PER_MESSAGE)

    text = last.content if isinstance(last.content, str) else str(last.content)
    blocks: list[dict] = [{"type": "text", "text": text}]
    blocks.extend(img.to_content_block() for img in capped)
    _dedupe_document_names(blocks)
    messages[-1] = HumanMessage(content=blocks)
    logger.info("Attached %d image(s) to user message", len(capped))


def _dedupe_document_names(blocks: list[dict]) -> None:
    """Disambiguate ``file``-block ``name``/``filename`` within one message.

    Bedrock Converse rejects a message containing two documents with the same name
    outright (confirmed live: re-posting the same PDF into a thread twice, then
    re-reading both copies back as context, raised ``ValidationException: Messages
    can't contain duplicate document names``) — two attachments that happen to share a
    filename must still both go through. ``filename`` (the key OpenAI's converter reads)
    is kept in sync so both keys always agree.
    """
    seen: dict[str, int] = {}
    for block in blocks:
        if block.get("type") != "file" or not block.get("name"):
            continue
        name = block["name"]
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            disambiguated = f"{name} ({seen[name]})"
            block["name"] = disambiguated
            if "filename" in block:
                block["filename"] = disambiguated
