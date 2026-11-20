"""Verdict + skip semantics for ``abt debug`` (the exit-code money path)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from abt.commands.debug import CheckState, CheckStatus, DebugReport, run_debug


def test_report_verdict_filters_on_error() -> None:
    report = DebugReport(
        statuses=[
            CheckStatus("env", CheckState.INFO, "0.1"),
            CheckStatus("project", CheckState.OK, "ok"),
            CheckStatus("conn", CheckState.SKIP, "skipped"),  # skip must NOT fail
        ]
    )
    assert report.ok is True
    assert report.failures == []

    report.statuses.append(CheckStatus("conn", CheckState.ERROR, "unreachable", "fix it"))
    assert report.ok is False
    assert [s.label for s in report.failures] == ["conn"]


def test_missing_project_fails_and_skips_connection(tmp_path: Path) -> None:
    # Empty dir: no abt.yaml, no profiles.yaml. Connection must be SKIPPED, not ERROR,
    # and the debug_ping probe must never be called when there is no profile.
    with patch("abt.llm_providers.debug_ping") as ping:
        report = run_debug(tmp_path)
    ping.assert_not_called()

    by_label = {s.label: s for s in report.statuses}
    assert by_label["project (abt.yaml)"].state is CheckState.ERROR
    assert by_label["LLM connection"].state is CheckState.SKIP
    assert report.ok is False


def test_shadowed_env_target_is_surfaced_in_detail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """profiles.yaml wins over ABT_TARGET__*, and `abt debug` says so in its own output.

    `abt debug` wires no log capture and has no --debug flag, so the shadow
    warning `load_profile` logs would otherwise never reach the user.
    """
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump({"dev": {"target": "t1", "outputs": {"t1": {"model_id": "openai:gpt-4o-mini"}}}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ABT_TARGET__T1__MODEL_ID", "openai:should-be-ignored")

    with patch("abt.llm_providers.debug_ping", return_value=None):
        report = run_debug(tmp_path, target="t1", connection_only=True)

    by_label = {s.label: s for s in report.statuses}
    detail = by_label["profile / target"].detail
    assert "openai:gpt-4o-mini" in detail
    assert "ABT_TARGET__T1__* env vars also set but ignored" in detail


def test_profile_check_names_the_resolved_target_when_no_flag_is_given(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text("profile: dev\n", encoding="utf-8")
    (tmp_path / "profiles.yaml").write_text(
        yaml.dump({"dev": {"target": "t1", "outputs": {"t1": {"model_id": "openai:gpt-4o-mini"}}}}),
        encoding="utf-8",
    )

    with patch("abt.llm_providers.debug_ping", return_value=None):
        report = run_debug(tmp_path, connection_only=True)

    detail = {s.label: s for s in report.statuses}["profile / target"].detail
    assert "target t1," in detail
