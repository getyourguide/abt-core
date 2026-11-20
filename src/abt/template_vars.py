"""Parse ``--vars`` / template variable YAML for agents and prompts (neutral layer)."""

from __future__ import annotations

from typing import Any

import yaml


def parse_template_vars(raw: str | None) -> dict[str, Any]:
    """Parse a YAML/JSON object string into a dict.

    Returns an empty dict when *raw* is missing or blank. Raises :class:`ValueError` if the
    payload is invalid YAML/JSON or not a mapping.
    """
    if not raw or not str(raw).strip():
        return {}
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML/JSON for template vars: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Template vars must be a YAML/JSON dictionary")
    return dict(parsed)
