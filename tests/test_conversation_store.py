"""Unit tests for file-backed chat conversation storage."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from abt.serve.conversation_store import ChatMessage, ConversationStore, _now_iso


@pytest.fixture
def store(tmp_path: Path) -> ConversationStore:
    return ConversationStore(tmp_path / "chat")


async def test_create_list_delete(store: ConversationStore) -> None:
    row = await store.create("my-agent", mode="agent")
    assert row.agent_name == "my-agent"
    assert row.mode == "agent"
    listed = await store.list_conversations()
    assert len(listed) == 1
    assert listed[0].id == row.id
    assert await store.delete(row.id) is True
    assert await store.delete(row.id) is False
    assert await store.list_conversations() == []


async def test_append_and_thread_context(store: ConversationStore) -> None:
    row = await store.create("a", mode="agent")
    cid = row.id
    await store.append_message(cid, ChatMessage(role="user", content="hi", timestamp=_now_iso()))
    await store.append_message(cid, ChatMessage(role="assistant", content="hello", timestamp=_now_iso()))
    await store.append_message(cid, ChatMessage(role="user", content="second", timestamp=_now_iso()))

    ctx = await store.build_thread_context(cid)
    assert "User: hi" in ctx
    assert "Assistant: hello" in ctx
    assert "second" not in ctx

    msgs = await store.load_messages(cid)
    assert len(msgs) == 3
    assert msgs[-1].content == "second"


async def test_title_from_first_user_message(store: ConversationStore) -> None:
    row = await store.create("a", mode="agent")
    long_text = "x" * 100
    await store.append_message(row.id, ChatMessage(role="user", content=long_text, timestamp=_now_iso()))
    updated = await store.get_row(row.id)
    assert updated is not None
    assert updated.title.endswith("…")
    assert len(updated.title) <= 72


async def test_concurrent_appends_and_creates_are_not_lost(tmp_path: Path) -> None:
    """Read-modify-write on the index and messages files must not drop concurrent updates,
    even across separate store instances (routes build one per request)."""
    root = tmp_path / "chat"
    row = await ConversationStore(root).create("a", mode="agent")

    await asyncio.gather(
        *(
            ConversationStore(root).append_message(
                row.id, ChatMessage(role="assistant", content=str(i), timestamp=_now_iso())
            )
            for i in range(20)
        ),
        *(ConversationStore(root).create(f"agent-{i}", mode="agent") for i in range(10)),
    )

    assert len(await ConversationStore(root).load_messages(row.id)) == 20
    assert len(await ConversationStore(root).list_conversations()) == 11
