"""Closest-name suggestion for typo'd identifiers in error messages."""

from __future__ import annotations

import difflib
from collections.abc import Iterable


def did_you_mean(name: str, candidates: Iterable[str]) -> str:
    """`` Did you mean 'x'?`` (leading space) for the closest candidate, or an empty string."""
    close = difflib.get_close_matches(name, sorted(candidates), n=1)
    return f" Did you mean {close[0]!r}?" if close else ""
