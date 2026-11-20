"""Shared parsing for ``doctor.disable`` lists (agent frontmatter and ``config.doctor`` in ``abt.yaml``)."""

from __future__ import annotations

from typing import Any


def normalize_rule_ids(value: Any) -> Any:
    """Shape a ``disable`` value for validation: ``None`` is empty, a bare string is a one-item list.

    Strings are stripped, blanks dropped and duplicates removed. Non-string items are kept on purpose so
    pydantic rejects them; dropping them would mute nothing and say nothing.
    """
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return value
    ids: list[Any] = []
    for item in value:
        if isinstance(item, str):
            item = item.strip()
            if not item or item in ids:
                continue
        ids.append(item)
    return ids


__all__ = ["normalize_rule_ids"]
