"""Config parsing shared by built-in adapters."""

from __future__ import annotations

from typing import Any

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", ""})


def parse_bool(value: Any, *, field_name: str, owner: str) -> bool:
    """Parse a YAML/vars-rendered boolean (``true``/``"yes"``/``"0"``…) for ``<owner> config.<field_name>``."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _TRUE_VALUES:
            return True
        if normalized in _FALSE_VALUES:
            return False
    raise ValueError(f"{owner} config.{field_name} must be a boolean or one of {sorted(_TRUE_VALUES | _FALSE_VALUES)}")


__all__ = ["parse_bool"]
