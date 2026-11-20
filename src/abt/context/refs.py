"""Compile-time references to context resources (local files or external providers)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ContextRef:
    """One reference to a context resource from a Jinja call."""

    provider: str
    name: str
    kwargs: dict[str, Any] = field(default_factory=dict)


__all__ = ["ContextRef"]
