"""Tests for middleware-based timeout resolution and subagent validation."""

from __future__ import annotations

import pytest

from abt.exceptions import TimeoutConfigError
from abt.runtime.agent_build.timeout_resolver import resolve_agent_timeouts, validate_subagent_timeouts
from abt.runtime.effective_config import _DEFAULT_HARD_GRACE_SECONDS


def _rt(graceful: float | None = None, hard: float | None = None) -> list[dict]:
    cfg: dict = {}
    if graceful is not None:
        cfg["graceful_timeout_seconds"] = graceful
    if hard is not None:
        cfg["hard_timeout_seconds"] = hard
    return [{"run_timeout": cfg}] if cfg else []


def test_no_middleware_returns_none_none() -> None:
    assert resolve_agent_timeouts(middleware_declarations=[]) == (None, None)


def test_graceful_only_derives_hard() -> None:
    graceful, hard = resolve_agent_timeouts(middleware_declarations=_rt(graceful=600))
    assert graceful == 600.0
    assert hard == 600.0 + _DEFAULT_HARD_GRACE_SECONDS


def test_explicit_hard_used_when_set() -> None:
    graceful, hard = resolve_agent_timeouts(middleware_declarations=_rt(graceful=600, hard=700))
    assert graceful == 600.0
    assert hard == 700.0


def test_hard_clamped_to_graceful_when_less() -> None:
    _, hard = resolve_agent_timeouts(middleware_declarations=_rt(graceful=600, hard=500))
    assert hard == 600.0


def test_hard_only_without_graceful() -> None:
    graceful, hard = resolve_agent_timeouts(middleware_declarations=_rt(hard=700))
    assert graceful is None
    assert hard == 700.0


def test_invalid_timeout_value_returns_none() -> None:
    graceful, hard = resolve_agent_timeouts(middleware_declarations=[{"run_timeout": {"graceful_timeout_seconds": -1}}])
    assert graceful is None
    assert hard is None


def test_validate_subagent_timeouts_passes_when_parent_unbounded() -> None:
    validate_subagent_timeouts(
        parent_name="head",
        parent_hard_timeout_seconds=None,
        subagent_node_name="leaf",
        subagent_middleware_declarations=_rt(graceful=9999),
    )


def test_validate_subagent_timeouts_rejects_graceful_over_parent_hard() -> None:
    with pytest.raises(TimeoutConfigError, match="graceful_timeout_seconds=700"):
        validate_subagent_timeouts(
            parent_name="head",
            parent_hard_timeout_seconds=600.0,
            subagent_node_name="leaf",
            subagent_middleware_declarations=_rt(graceful=700),
        )


def test_validate_subagent_timeouts_rejects_hard_over_parent_hard() -> None:
    with pytest.raises(TimeoutConfigError, match="hard_timeout_seconds=750"):
        validate_subagent_timeouts(
            parent_name="head",
            parent_hard_timeout_seconds=600.0,
            subagent_node_name="leaf",
            subagent_middleware_declarations=_rt(graceful=500, hard=750),
        )


def test_validate_subagent_timeouts_passes_when_subagent_within_parent() -> None:
    validate_subagent_timeouts(
        parent_name="head",
        parent_hard_timeout_seconds=600.0,
        subagent_node_name="leaf",
        subagent_middleware_declarations=_rt(graceful=300),
    )
