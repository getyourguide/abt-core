"""Pure message parsing helpers for loop-detection detectors."""

from __future__ import annotations

import hashlib
import json
from typing import Any

# Tool name keywords that imply polling behaviour (heuristic, same as PraisonAI).
_POLLING_KEYWORDS = frozenset(("status", "poll", "check", "wait", "ping", "health"))


def is_polling_tool_name(name: str) -> bool:
    """Return True when *name* contains a polling-like keyword."""
    lower = name.lower()
    return any(kw in lower for kw in _POLLING_KEYWORDS)


# Error-content prefixes that reliably indicate a tool failure.
_ERROR_PREFIXES = ("[ERROR]", "Recursion limit", "GraphRecursionError")


def hash_args(args: Any) -> str:
    """Stable hash for tool arguments — handles non-serialisable values gracefully."""
    try:
        return hashlib.md5(json.dumps(args, sort_keys=True, default=str).encode(), usedforsecurity=False).hexdigest()
    except (TypeError, ValueError):
        return hashlib.md5(str(args).encode(), usedforsecurity=False).hexdigest()


def extract_tool_calls(messages: list[Any]) -> list[tuple[str, str]]:
    """Return ``[(tool_name, args_hash), ...]`` from the most recent continuous
    tool-use window (stops at the first non-tool-call AI message going backwards)."""
    pairs: list[tuple[str, str]] = []
    for msg in reversed(messages):
        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            if getattr(msg, "type", "") == "ai":
                break
            continue
        for tc in tool_calls:
            if isinstance(tc, dict):
                name = tc.get("name", "")
                args = tc.get("args", {})
            else:
                name = getattr(tc, "name", "")
                args = getattr(tc, "args", {})
            pairs.append((name, hash_args(args)))
    return list(reversed(pairs))


def extract_tool_results(messages: list[Any]) -> list[tuple[str, str]]:
    """Return ``[(tool_name, output_hash), ...]`` for all ToolMessages in *messages*."""
    results = []
    for msg in messages:
        if getattr(msg, "type", "") != "tool":
            continue
        name = getattr(msg, "name", "") or ""
        content = getattr(msg, "content", "") or ""
        results.append((name, hash_args(content)))
    return results


def is_tool_error(msg: Any) -> bool:
    """Return ``True`` when a ToolMessage looks like an error."""
    status = getattr(msg, "status", None)
    if status == "error":
        return True
    content = getattr(msg, "content", "") or ""
    if isinstance(content, list):
        content = " ".join(str(c) for c in content)
    return any(content.startswith(p) for p in _ERROR_PREFIXES)


def is_tool_empty(msg: Any) -> bool:
    """Return ``True`` when a ToolMessage has no meaningful content (non-error)."""
    if is_tool_error(msg):
        return False
    content = getattr(msg, "content", "") or ""
    if isinstance(content, list):
        content = " ".join(str(c) for c in content)
    return not str(content).strip()


def extract_all_tool_call_names(messages: list[Any]) -> list[str]:
    """Return tool names from *all* AI messages (not just the recent window)."""
    names: list[str] = []
    for msg in messages:
        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            continue
        for tc in tool_calls:
            name = tc.get("name", "") if isinstance(tc, dict) else getattr(tc, "name", "")
            if name:
                names.append(name)
    return names


# Attachments reach the model as a fixed token cost, not as text; their base64 payload is not
# thread volume and must not be counted as characters.
_BINARY_BLOCK_TYPES = frozenset(("image", "image_url", "file", "document", "audio", "video"))


def _is_binary_part(part: Any) -> bool:
    return isinstance(part, dict) and (part.get("type") in _BINARY_BLOCK_TYPES or "base64" in part)


def total_message_chars(messages: list[Any]) -> int:
    """Sum character lengths of all message contents in *messages*, skipping binary blocks."""
    total = 0
    for msg in messages:
        content = getattr(msg, "content", "") or ""
        if isinstance(content, list):
            total += sum(0 if _is_binary_part(part) else len(str(part)) for part in content)
        else:
            total += len(str(content))
    return total


def count_tail_same_name(names: list[str]) -> int:
    """Count consecutive tail occurrences of the last tool name."""
    if not names:
        return 0
    target = names[-1]
    count = 0
    for name in reversed(names):
        if name == target:
            count += 1
        else:
            break
    return count


def extract_tail_same_name_hashes(messages: list[Any]) -> list[str]:
    """Return args hashes for the consecutive tail of the same tool name.

    Scans backward from the end and stops at the first non-matching tool name.
    Used by same_tool_repeat to distinguish fan-out (diverse args) from a stuck loop.
    """
    target_name: str | None = None
    hashes: list[str] = []
    for msg in reversed(messages):
        tool_calls = getattr(msg, "tool_calls", None)
        if not tool_calls:
            continue
        for tc in reversed(tool_calls):
            name = tc.get("name", "") if isinstance(tc, dict) else getattr(tc, "name", "")
            if target_name is None:
                target_name = name
            if name != target_name:
                return hashes
            args = tc.get("args", {}) if isinstance(tc, dict) else getattr(tc, "args", {})
            hashes.append(hash_args(args))
    return hashes


def count_tail_consecutive(pairs: list[tuple[str, str]], target: tuple[str, str]) -> int:
    """Count how many times *target* appears consecutively at the tail of *pairs*."""
    count = 0
    for pair in reversed(pairs):
        if pair == target:
            count += 1
        else:
            break
    return count


def count_ping_pong_tail(names: list[str]) -> int:
    """Return the length of the alternating A,B tail in *names* (0 if no alternation)."""
    if len(names) < 2:
        return 0
    b, a = names[-1], names[-2]
    if a == b:
        return 0
    count = 0
    for i in range(len(names) - 1, -1, -1):
        expected = b if (len(names) - 1 - i) % 2 == 0 else a
        if names[i] != expected:
            break
        count += 1
    return count
