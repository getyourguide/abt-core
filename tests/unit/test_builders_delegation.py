"""Tests for delegation-depth helpers in ``agent_build.delegation_graph``."""

from __future__ import annotations

import pytest


def test_max_delegation_depth_invalid_env_raises(monkeypatch) -> None:
    from pydantic import ValidationError

    from abt.infra.config.settings import reset_settings

    monkeypatch.setenv("ABT_MAX_DELEGATION_DEPTH", "not-an-int")
    reset_settings()
    from abt.runtime.agent_build.delegation_graph import max_delegation_depth

    with pytest.raises(ValidationError):
        max_delegation_depth()


@pytest.mark.parametrize("raw", ["0", "-1"])
def test_max_delegation_depth_non_positive_env_raises(monkeypatch, raw: str) -> None:
    from pydantic import ValidationError

    from abt.infra.config.settings import reset_settings

    monkeypatch.setenv("ABT_MAX_DELEGATION_DEPTH", raw)
    reset_settings()
    from abt.runtime.agent_build.delegation_graph import max_delegation_depth

    with pytest.raises(ValidationError):
        max_delegation_depth()
