"""Shared helpers for the Databricks tools: bounded output and input checks."""

from __future__ import annotations

from collections.abc import Callable

from abt.packages.tool_runtime import run_tool

# About 25k tokens at the ~3 characters per token measured for JSON and SQL results.
_MAX_RESPONSE_CHARS = 75_000


def _cap(text: str) -> str:
    if len(text) <= _MAX_RESPONSE_CHARS:
        return text
    return (
        text[:_MAX_RESPONSE_CHARS]
        + f"\n[NOTE] Output cut at {_MAX_RESPONSE_CHARS} of {len(text)} characters to protect your context; "
        "ask for less (a narrower filter, a smaller limit or fewer columns) and retry."
    )


def run(call: Callable[[], str]) -> str:
    """Run an integration call, map failures to ``[ERROR]`` text and keep the result inside the context budget.

    The cap applies before ``run_tool``'s byte limit so a wide result is not first written to a temp file.
    """
    return run_tool(lambda: _cap(call()))


def blank(name: str, value: str, hint: str) -> str | None:
    """An empty value would reach the API as a confusing 'invalid id'; say what to pass instead."""
    return None if value.strip() else f"[ERROR] {name} must not be empty. {hint}"


def bad_timeout(seconds: float | None) -> str | None:
    """Zero or negative cancels the statement at once and a huge value blocks the agent turn for hours."""
    if seconds is None or 1 <= seconds <= 900:
        return None
    return f"[ERROR] poll_timeout_seconds must be between 1 and 900, got {seconds:g}."


def out_of_range(name: str, value: int, low: int, high: int) -> str | None:
    if low <= value <= high:
        return None
    return f"[ERROR] {name} must be between {low} and {high}, got {value}."
