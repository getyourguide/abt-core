"""A subagent reference's ``mode:`` is validated at compile time, not silently downgraded at run time."""

from __future__ import annotations

import pytest

from abt.artifacts.compile_workflow.phase_agents import _validated_subagent_mode
from abt.exceptions import CompilationError


@pytest.mark.parametrize(("raw", "expected"), [(None, None), ("sync", "sync"), (" ASYNC ", "async"), ("fork", "fork")])
def test_validated_subagent_mode_accepts_known_modes(raw, expected):
    assert _validated_subagent_mode("sup", "worker", raw) == expected


@pytest.mark.parametrize("raw", ["forked", "handoff", "", 3])
def test_validated_subagent_mode_rejects_unknown_modes(raw):
    with pytest.raises(CompilationError, match="subagent 'worker' has invalid mode") as exc:
        _validated_subagent_mode("sup", "worker", raw)
    assert exc.value.code == "E_INVALID_SUBAGENT_MODE"
