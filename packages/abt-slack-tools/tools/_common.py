"""Shared helpers for the Slack tools: bounded output and input checks."""

from __future__ import annotations

from collections.abc import Callable

from abt.packages.tool_runtime import run_tool

# About 25k tokens at the ~3 characters per token measured for chat text with links and mentions.
_MAX_RESPONSE_CHARS = 75_000


_TAIL_MARKERS = ("\n\n[NOTE]", "\n\n[Coverage]")
# The paging cursor and the coverage note are the last block of a result; cutting the end would drop exactly them.
_MAX_TAIL_CHARS = 3_000


def _tail(text: str) -> str:
    start = min((i for m in _TAIL_MARKERS if (i := text.rfind(m)) != -1), default=-1)
    return text[start:] if start != -1 and len(text) - start <= _MAX_TAIL_CHARS else ""


def _cap(text: str) -> str:
    if len(text) <= _MAX_RESPONSE_CHARS:
        return text
    tail = _tail(text)
    note = (
        f"\n[NOTE] Output cut at {_MAX_RESPONSE_CHARS} of {len(text)} characters to protect your context; "
        "ask for fewer messages (a smaller limit or a narrower after/before window) and retry."
    )
    # The note and the tail are part of the budget, so the result never exceeds the advertised size.
    return text[: _MAX_RESPONSE_CHARS - len(note) - len(tail)] + note + tail


def run(call: Callable[[], str]) -> str:
    """Run an integration call, map failures to ``[ERROR]`` text and keep the result inside the context budget."""
    return run_tool(lambda: _cap(call()), env_prefix="ABT_SLACK")


def out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    """Reject instead of clamping: a silently reduced limit looks like the complete answer."""
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."
