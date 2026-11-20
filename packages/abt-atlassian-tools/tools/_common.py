"""Shared helpers for the Atlassian tools: bounded output and input checks."""

from __future__ import annotations

from collections.abc import Callable

from abt.packages.tool_runtime import run_tool

# About 25k tokens at the ~3 characters per token measured for Markdown with links.
_MAX_RESPONSE_CHARS = 75_000


def _cap(text: str) -> str:
    if len(text) <= _MAX_RESPONSE_CHARS:
        return text
    return (
        text[:_MAX_RESPONSE_CHARS]
        + f"\n[NOTE] Output cut at {_MAX_RESPONSE_CHARS} of {len(text)} characters to protect your context; "
        "ask for less (a smaller limit, fewer comments or a narrower filter) and retry."
    )


def run(call: Callable[[], str]) -> str:
    """Run an integration call, map failures to ``[ERROR]`` text and keep the result inside the context budget."""
    return run_tool(lambda: _cap(call()), env_prefix="ABT_ATLASSIAN")


def out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    """Reject instead of clamping: a silently reduced limit looks like the complete answer."""
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."
