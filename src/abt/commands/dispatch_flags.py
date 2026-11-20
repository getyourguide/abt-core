"""Dispatch-only CLI flags shared by Click and :mod:`abt.runner.cli_args`.

Guardrails (timeouts, budgets, loop detection) are **config-only** — not listed here.
"""

from __future__ import annotations

from typing import Any

from abt.template_vars import parse_template_vars


def parse_mock_sources(raw: str | None) -> dict[str, str]:
    """Parse ``--mock-sources`` YAML/JSON dict (source name → literal payload string)."""
    if not raw or not str(raw).strip():
        return {}
    try:
        parsed = parse_template_vars(raw)
    except ValueError as exc:
        msg = str(exc)
        msg = msg.replace("Invalid YAML/JSON for template vars:", "Invalid YAML/JSON for --mock-sources:")
        msg = msg.replace("Template vars must be", "--mock-sources must be")
        raise ValueError(msg) from exc
    out: dict[str, str] = {}
    for key, value in parsed.items():
        name = str(key).strip()
        if not name:
            raise ValueError("mock source names must be non-empty strings")
        if not isinstance(value, str):
            raise ValueError(f"mock source {name!r} must map to a string payload, got {type(value).__name__}")
        out[name] = value
    return out


def validate_mock_sources_for_agent(
    mock_sources: dict[str, str],
    *,
    agent_source_names: set[str],
) -> None:
    """Reject unknown source keys at dispatch time."""
    if not mock_sources:
        return
    unknown = sorted(set(mock_sources) - agent_source_names)
    if unknown:
        known = ", ".join(sorted(agent_source_names)) or "(none)"
        raise ValueError(f"Unknown mock source name(s): {', '.join(unknown)}. Known sources: {known}")


def parse_mock_sources_dict(raw: dict[str, Any]) -> dict[str, str]:
    """Validate a programmatic ``mock_sources`` dict."""
    out: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key).strip()
        if not name:
            raise ValueError("mock source names must be non-empty strings")
        if not isinstance(value, str):
            raise ValueError(f"mock source {name!r} must map to a string payload, got {type(value).__name__}")
        out[name] = value
    return out


__all__ = [
    "parse_mock_sources",
    "parse_mock_sources_dict",
    "validate_mock_sources_for_agent",
]
