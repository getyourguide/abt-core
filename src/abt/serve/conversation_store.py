"""File-backed chat conversations under ``<workspace>/target/chat/``."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, TypeVar

import orjson

Role = Literal["user", "assistant"]
Mode = Literal["agent", "docs"]
_T = TypeVar("_T")


@dataclass
class ChatMessage:
    role: Role
    content: str
    timestamp: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class ConversationIndexRow:
    id: str
    agent_name: str
    mode: Mode
    title: str
    created_at: str


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = orjson.dumps(obj, option=orjson.OPT_INDENT_2)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(path)


#: One lock per chat root: the index file is read-modify-written by create/delete/title
#: updates across conversations, and messages files by concurrent turns on one conversation.
_ROOT_LOCKS: dict[Path, asyncio.Lock] = {}


def _root_lock(chat_root: Path) -> asyncio.Lock:
    return _ROOT_LOCKS.setdefault(chat_root.resolve(), asyncio.Lock())


class ConversationStore:
    """JSON index + one file per conversation message list.

    Every public method is a coroutine: read-modify-write sequences run under a per-root
    :class:`asyncio.Lock` and all disk I/O runs in a worker thread, off the event loop.
    """

    def __init__(self, chat_root: Path) -> None:
        self._root = chat_root
        self._index_path = chat_root / "conversations.json"
        self._messages_dir = chat_root / "messages"
        self._lock = _root_lock(chat_root)

    async def _locked(self, fn: Callable[..., _T], *args: Any) -> _T:
        async with self._lock:
            return await asyncio.to_thread(fn, *args)

    async def list_conversations(self) -> list[ConversationIndexRow]:
        return await self._locked(self._list_conversations)

    async def create(self, agent_name: str, *, mode: Mode = "agent", title: str = "New chat") -> ConversationIndexRow:
        return await self._locked(self._create, agent_name, mode, title)

    async def get_row(self, conv_id: str) -> ConversationIndexRow | None:
        return await self._locked(self._get_row, conv_id)

    async def delete(self, conv_id: str) -> bool:
        return await self._locked(self._delete, conv_id)

    async def load_messages(self, conv_id: str) -> list[ChatMessage]:
        return await self._locked(self._load_messages, conv_id)

    async def append_message(self, conv_id: str, msg: ChatMessage) -> None:
        await self._locked(self._append_message, conv_id, msg)

    async def build_thread_context(self, conv_id: str) -> str:
        """All messages except the last user turn (caller passes last user text as *prompt*)."""
        messages = await self.load_messages(conv_id)
        if len(messages) < 2:
            return ""
        parts = [f"{'User' if m.role == 'user' else 'Assistant'}: {m.content}" for m in messages[:-1]]
        return "\n\n".join(parts)

    # -- sync implementations (run in a worker thread, under the root lock) --

    def _load_index(self) -> list[dict[str, Any]]:
        if not self._index_path.is_file():
            return []
        return orjson.loads(self._index_path.read_bytes())

    def _save_index(self, rows: list[dict[str, Any]]) -> None:
        _atomic_write_json(self._index_path, rows)

    def _list_conversations(self) -> list[ConversationIndexRow]:
        return [ConversationIndexRow(**r) for r in self._load_index()]

    def _create(self, agent_name: str, mode: Mode, title: str) -> ConversationIndexRow:
        cid = uuid.uuid4().hex
        row = ConversationIndexRow(
            id=cid,
            agent_name=agent_name.strip(),
            mode=mode,
            title=title,
            created_at=_now_iso(),
        )
        rows = self._load_index()
        rows.append(asdict(row))
        self._save_index(rows)
        _atomic_write_json(self._messages_dir / f"{cid}.json", [])
        return row

    def _get_row(self, conv_id: str) -> ConversationIndexRow | None:
        for r in self._load_index():
            if r["id"] == conv_id:
                return ConversationIndexRow(**r)
        return None

    def _delete(self, conv_id: str) -> bool:
        prev = self._load_index()
        rows = [r for r in prev if r["id"] != conv_id]
        if len(rows) == len(prev):
            return False
        self._save_index(rows)
        mp = self._messages_dir / f"{conv_id}.json"
        if mp.is_file():
            mp.unlink()
        return True

    def _load_messages(self, conv_id: str) -> list[ChatMessage]:
        mp = self._messages_dir / f"{conv_id}.json"
        if not mp.is_file():
            return []
        data = orjson.loads(mp.read_bytes())
        return [ChatMessage(**m) for m in data]

    def _append_message(self, conv_id: str, msg: ChatMessage) -> None:
        messages = self._load_messages(conv_id)
        messages.append(msg)
        _atomic_write_json(self._messages_dir / f"{conv_id}.json", [asdict(m) for m in messages])
        if msg.role == "user" and len(messages) == 1:
            self._set_title(conv_id, msg.content)

    def _set_title(self, conv_id: str, first_user_text: str) -> None:
        title = first_user_text.strip().replace("\n", " ")
        if len(title) > 72:
            title = title[:69] + "…"
        rows = self._load_index()
        for r in rows:
            if r["id"] == conv_id:
                r["title"] = title or "Chat"
                break
        self._save_index(rows)
