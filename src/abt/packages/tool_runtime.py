"""Shared runtime helpers for integration package @tool functions."""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar

from abt.integrations._resilience import format_integration_error
from abt.packages.tool_output import truncate_tool_output

T = TypeVar("T")


def run_tool(fn: Callable[[], T], *, env_prefix: str = "ABT_DATABRICKS") -> str:
    """Execute integration call; map errors to unified ``[ERROR]`` contract."""
    try:
        out = fn()
    except ValueError as exc:
        return f"[ERROR] {exc}"
    except Exception as exc:
        return format_integration_error(exc)
    return truncate_tool_output(str(out), env_prefix=env_prefix)


__all__ = ["run_tool"]
