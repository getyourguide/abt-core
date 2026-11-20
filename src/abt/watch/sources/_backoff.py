"""Shared capped-exponential backoff for polling event sources."""

from __future__ import annotations


def capped_exponential_backoff(
    interval: float,
    consecutive_errors: int,
    *,
    cap: float = 300.0,
    base: int = 2,
    max_exponent: int = 6,
) -> float:
    """Return the next poll delay: *interval* on success, growing exponentially per error.

    Never below *interval* (the configured poll cadence) and never above *cap*.
    """
    return max(interval, min(interval * (base ** min(consecutive_errors, max_exponent)), cap))
