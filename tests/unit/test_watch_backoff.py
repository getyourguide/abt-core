from __future__ import annotations

from abt.watch.sources._backoff import capped_exponential_backoff


def test_backoff_is_interval_on_no_errors() -> None:
    assert capped_exponential_backoff(5.0, 0) == 5.0


def test_backoff_grows_exponentially_with_errors() -> None:
    assert capped_exponential_backoff(5.0, 1) == 10.0
    assert capped_exponential_backoff(5.0, 2) == 20.0


def test_backoff_caps_at_300s() -> None:
    assert capped_exponential_backoff(5.0, 20) == 300.0


def test_backoff_never_drops_below_interval() -> None:
    assert capped_exponential_backoff(600.0, 0) == 600.0
