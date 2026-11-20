"""Unit tests for ``abt.infra.concurrency`` — global runtime concurrency budget (C8)."""

from __future__ import annotations

import logging
import os

import pytest

from abt.infra.concurrency import (
    ABT_THREADS_ENV,
    DEFAULT_THREADS,
    ConcurrencyBudget,
    cap_by_threads_budget,
    get_threads_budget,
    resolve_concurrency_budget,
    resolve_env_budget,
    set_threads_budget,
    threads_budget_override,
)


def test_get_threads_budget_default_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    assert get_threads_budget() == DEFAULT_THREADS


def test_get_threads_budget_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "8")
    assert get_threads_budget() == 8


@pytest.mark.parametrize("bad_value", ["0", "-3", "nope", " "])
def test_get_threads_budget_rejects_invalid_values(monkeypatch: pytest.MonkeyPatch, bad_value: str) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, bad_value)
    assert get_threads_budget() == DEFAULT_THREADS


def test_set_threads_budget_publishes_and_clears(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    set_threads_budget(6)
    assert get_threads_budget() == 6
    set_threads_budget(None)
    assert get_threads_budget() == DEFAULT_THREADS


def test_set_threads_budget_rejects_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    with pytest.raises(ValueError, match=">= 1"):
        set_threads_budget(0)


def test_threads_budget_override_restores_previous(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "2")
    with threads_budget_override(10) as effective:
        assert effective == 10
        assert get_threads_budget() == 10
    assert get_threads_budget() == 2


def test_threads_budget_override_restores_absence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    with threads_budget_override(5):
        assert get_threads_budget() == 5
    assert ABT_THREADS_ENV not in os.environ


def test_cap_by_threads_budget_respects_lower_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "8")
    assert cap_by_threads_budget(3) == 3


def test_cap_by_threads_budget_caps_high_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "4")
    assert cap_by_threads_budget(16) == 4


def test_cap_by_threads_budget_honors_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "1")
    assert cap_by_threads_budget(0, minimum=1) == 1


def test_cli_threads_flag_option_declared_on_group() -> None:
    """``--threads`` must live on the top-level ``abt`` group (dbt-style)."""
    from abt.cli import _cli

    names = {p.name for p in _cli.params}
    assert "threads" in names
    opt = next(p for p in _cli.params if p.name == "threads")
    assert opt.type.min == 1  # type: ignore[attr-defined]


def test_cli_threads_flag_rejects_zero() -> None:
    from click.testing import CliRunner

    from abt.cli import _cli

    runner = CliRunner()
    result = runner.invoke(_cli, ["--threads", "0"])
    assert result.exit_code != 0
    assert "Invalid value" in result.output or "is not in the range" in result.output


def test_resolve_concurrency_budget_reports_default_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    budget = resolve_concurrency_budget()
    assert budget == ConcurrencyBudget(value=DEFAULT_THREADS, source="default")


def test_resolve_concurrency_budget_reports_env_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "6")
    assert resolve_concurrency_budget() == ConcurrencyBudget(value=6, source="env")


def test_concurrency_budget_rejects_non_positive() -> None:
    with pytest.raises(ValueError, match=">= 1"):
        ConcurrencyBudget(value=0, source="env")


def test_resolve_env_budget_prefers_subsystem_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Subsystem env var wins when set to a positive int below the global budget."""
    monkeypatch.setenv(ABT_THREADS_ENV, "16")
    monkeypatch.setenv("ABT_TEST_SUBSYSTEM", "2")
    assert resolve_env_budget("ABT_TEST_SUBSYSTEM") == 2


def test_resolve_env_budget_enforces_global_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Subsystem env must never exceed the global budget (docs promise 'cannot exceed')."""
    monkeypatch.setenv(ABT_THREADS_ENV, "4")
    monkeypatch.setenv("ABT_TEST_SUBSYSTEM", "100")
    assert resolve_env_budget("ABT_TEST_SUBSYSTEM") == 4


def test_resolve_env_budget_falls_back_to_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ABT_THREADS_ENV, "7")
    monkeypatch.delenv("ABT_TEST_SUBSYSTEM", raising=False)
    assert resolve_env_budget("ABT_TEST_SUBSYSTEM") == 7


@pytest.mark.parametrize("bad_value", ["0", "-1", "abc", "  "])
def test_resolve_env_budget_invalid_falls_through(monkeypatch: pytest.MonkeyPatch, bad_value: str) -> None:
    monkeypatch.delenv(ABT_THREADS_ENV, raising=False)
    monkeypatch.setenv("ABT_TEST_SUBSYSTEM", bad_value)
    assert resolve_env_budget("ABT_TEST_SUBSYSTEM") == DEFAULT_THREADS


def test_resolve_env_budget_invalid_falls_through_to_live_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo in the subsystem env must not silently downgrade to DEFAULT — fall through to ABT_THREADS."""
    monkeypatch.setenv(ABT_THREADS_ENV, "11")
    monkeypatch.setenv("ABT_TEST_SUBSYSTEM", "nope")
    assert resolve_env_budget("ABT_TEST_SUBSYSTEM") == 11


def test_invalid_env_emits_warning_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Malformed env vars should log at WARNING so misconfigurations surface in CI logs."""
    monkeypatch.setenv(ABT_THREADS_ENV, "not-an-int")
    with caplog.at_level(logging.WARNING, logger="abt.infra.concurrency"):
        assert get_threads_budget() == DEFAULT_THREADS
    messages = [r.getMessage() for r in caplog.records if r.name == "abt.infra.concurrency"]
    assert any("ABT_THREADS" in m and "not-an-int" in m for m in messages)


@pytest.mark.parametrize("bad_limit", [0, -3])
def test_cap_by_threads_budget_clamps_invalid_limit_to_minimum(monkeypatch: pytest.MonkeyPatch, bad_limit: int) -> None:
    """Misconfigured subsystem values (0/negative) clamp to ``minimum``, not to the full budget.

    Regression guard: it would be surprising if ``mcp_source_max_concurrency: 0`` in
    ``abt.yaml`` *increased* concurrency to the global budget (4 by default).
    """
    monkeypatch.setenv(ABT_THREADS_ENV, "5")
    assert cap_by_threads_budget(bad_limit) == 1
    assert cap_by_threads_budget(bad_limit, minimum=2) == 2
