"""Parse human-authored few-shot YAML strings into LangChain messages.

Each list item has exactly one of ``human``, ``tool``, or ``agent``. A ``tool`` step expands to
an ``ai`` tool-call turn plus matching tool replies (ids assigned automatically). Omit ``args`` when
empty. ``result`` is the tool message body (string or JSON-able).
"""

from __future__ import annotations

from collections import deque

import orjson
import yaml
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage


def _stringify_content(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return orjson.dumps(value).decode()


def _expand_tool_to_role_messages(tool_val: object, msg_index: int) -> list[dict]:
    """Turn a ``tool:`` shorthand value into one ``ai`` message (tool_calls) and following ``tool`` messages."""
    if isinstance(tool_val, dict):
        steps = [tool_val]
    elif isinstance(tool_val, list):
        steps = tool_val
    else:
        msg = f"few-shot message {msg_index}: tool: must be a mapping or list, got {type(tool_val).__name__}"
        raise TypeError(msg)
    if not steps:
        raise ValueError(f"few-shot message {msg_index}: tool: must be non-empty")

    tool_calls: list[dict] = []
    tool_rows: list[dict] = []
    for j, step in enumerate(steps):
        if not isinstance(step, dict):
            msg = f"few-shot message {msg_index} tool[{j}] must be a mapping, got {type(step).__name__}"
            raise TypeError(msg)
        name = step.get("name")
        if not name:
            raise ValueError(f"few-shot message {msg_index} tool[{j}]: missing name")
        args = step.get("args")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise TypeError(f"few-shot message {msg_index} tool[{j}]: args must be a mapping")
        raw_result = step.get("result", step.get("response"))
        if raw_result is None:
            raise ValueError(f"few-shot message {msg_index} tool[{j}]: missing result")
        tool_calls.append({"name": name, "args": args})
        tool_rows.append(
            {
                "role": "tool",
                "name": name,
                "content": _stringify_content(raw_result),
            }
        )
    ai_row = {"role": "ai", "content": "", "tool_calls": tool_calls}
    return [ai_row, *tool_rows]


def _expand_shorthand_items(items: list) -> list[dict]:
    """Expand each shorthand item (``human`` / ``tool`` / ``agent``) into role-keyed message dicts."""
    out: list[dict] = []
    for i, raw in enumerate(items):
        if not isinstance(raw, dict):
            msg = f"few-shot message {i} must be a mapping, got {type(raw).__name__}"
            raise TypeError(msg)
        keys = [k for k in raw if k in ("human", "agent", "tool")]
        if len(keys) != 1:
            raise ValueError(
                f"few-shot message {i}: expected exactly one of human|agent|tool, got keys {sorted(raw.keys())!r}"
            )
        key = keys[0]
        if key == "human":
            out.append({"role": "human", "content": _stringify_content(raw["human"])})
        elif key == "agent":
            out.append({"role": "ai", "content": _stringify_content(raw["agent"])})
        else:
            out.extend(_expand_tool_to_role_messages(raw["tool"], i))
    return out


def _normalize_conversation(items: list) -> list[dict]:
    """Validate shape, assign missing ``tool_call_id`` / ``id``, ensure tool_call ``type``."""
    if not isinstance(items, list):
        msg = f"few-shot root must be a YAML list, got {type(items).__name__}"
        raise TypeError(msg)

    items = _expand_shorthand_items(items)

    counter = 0
    pending_ids: deque[str] = deque()

    def alloc_id() -> str:
        nonlocal counter
        counter += 1
        return f"fs_tc_{counter}"

    out: list[dict] = []
    for i, raw in enumerate(items):
        if not isinstance(raw, dict):
            msg = f"few-shot message {i} must be a mapping, got {type(raw).__name__}"
            raise TypeError(msg)
        role = raw.get("role")
        if role not in ("human", "ai", "tool"):
            raise ValueError(f"few-shot message {i}: role must be human|ai|tool, got {role!r}")

        if role == "human":
            out.append({"role": "human", "content": _stringify_content(raw.get("content"))})
            continue

        if role == "ai":
            content = _stringify_content(raw.get("content", ""))
            tool_calls = raw.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise TypeError(f"few-shot message {i}: tool_calls must be a list")
            norm_calls: list[dict] = []
            for j, tc in enumerate(tool_calls):
                if not isinstance(tc, dict):
                    raise TypeError(f"few-shot message {i} tool_calls[{j}] must be a mapping")
                name = tc.get("name")
                if not name:
                    raise ValueError(f"few-shot message {i} tool_calls[{j}]: missing name")
                args = tc.get("args", {})
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    raise TypeError(f"few-shot message {i} tool_calls[{j}]: args must be a mapping")
                tid = tc.get("id") or alloc_id()
                pending_ids.append(tid)
                norm_calls.append({"name": name, "args": args, "id": tid, "type": "tool_call"})
            out.append({"role": "ai", "content": content, "tool_calls": norm_calls})
            continue

        # tool
        tname = raw.get("name") or ""
        tcontent = _stringify_content(raw.get("content"))
        tid = raw.get("tool_call_id")
        if not tid:
            if not pending_ids:
                raise ValueError(
                    f"few-shot message {i}: tool message missing tool_call_id and no pending AI tool_calls"
                )
            tid = pending_ids.popleft()
        else:
            if pending_ids and pending_ids[0] == tid:
                pending_ids.popleft()
            elif tid in pending_ids:
                pending_ids.remove(tid)
        out.append({"role": "tool", "name": tname, "content": tcontent, "tool_call_id": tid})

    if pending_ids:
        raise ValueError(
            f"few-shot conversation incomplete: {len(pending_ids)} tool reply(s) missing after AI tool_calls"
        )
    return out


def _to_lc_message(msg: dict) -> BaseMessage:
    match msg["role"]:
        case "human":
            return HumanMessage(content=msg["content"])
        case "ai":
            return AIMessage(content=msg.get("content", ""), tool_calls=msg.get("tool_calls", []))
        case "tool":
            return ToolMessage(
                content=msg["content"],
                tool_call_id=msg["tool_call_id"],
                name=msg.get("name", ""),
            )
        case _:
            raise ValueError(f"Unknown role: {msg['role']!r}")


def parse_few_shot_yaml_block(raw_yaml: str) -> list[BaseMessage]:
    """Parse one few-shot file body (YAML list) into LangChain messages."""
    text = raw_yaml.strip()
    if not text:
        return []
    loaded = yaml.safe_load(text)
    if loaded is None:
        return []
    normalized = _normalize_conversation(loaded)
    return [_to_lc_message(m) for m in normalized]


def parse_agent_few_shots(blocks: list[str] | None) -> list[BaseMessage]:
    """Concatenate messages from each few-shot YAML string (in order)."""
    if not blocks:
        return []
    out: list[BaseMessage] = []
    for idx, raw in enumerate(blocks):
        if not isinstance(raw, str):
            raise TypeError(f"few_shots[{idx}] must be a string, got {type(raw).__name__}")
        if not raw.strip():
            continue
        out.extend(parse_few_shot_yaml_block(raw))
    return out
