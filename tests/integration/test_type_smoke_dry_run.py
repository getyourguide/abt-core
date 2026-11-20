"""``abt --dry-run`` matrix on ``tests/fixtures/stress_project`` (compile + plan only, no LLM)."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli import _cli

pytestmark = pytest.mark.integration

_MATRIX_PATH = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project" / "_dry_run_matrix.py"
_spec = importlib.util.spec_from_file_location("abt_type_smoke_dry_run_matrix", _MATRIX_PATH)
_matrix_mod = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_matrix_mod)
DRY_RUN_CASES: list[tuple[list[str], tuple[str, ...]]] = _matrix_mod.DRY_RUN_CASES


def _env() -> dict[str, str]:
    return {**os.environ, "NO_COLOR": "1", "ABT_MOCK_EXTERNAL_CONTEXT": "1"}


@pytest.mark.parametrize(("argv", "needles"), DRY_RUN_CASES)
def test_type_smoke_dry_run_cli_matrix(
    type_smoke_root: Path,
    argv: list[str],
    needles: tuple[str, ...],
) -> None:
    root_s = str(type_smoke_root)
    resolved = [root_s if x == "{root}" else x for x in argv]
    runner = CliRunner()
    result = runner.invoke(_cli, resolved, env=_env())
    assert result.exit_code == 0, result.output
    for needle in needles:
        assert needle in result.output, f"missing {needle!r} in output for {resolved!r}"


def test_type_smoke_dry_run_prompt_stem_via_agent(type_smoke_root: Path) -> None:
    """Ad-hoc run with ``-p`` prompt stem resolves and appears in the dry-run plan.

    Uses ``approval-e2e-smoke``/``approval_e2e_smoke`` (not ``e2e-slack-investigator``/
    ``e2e_slack_roundtrip``) — the latter's prompt contains a workflow-only
    ``{{ source(...) }}`` ref that only resolves through its own workflow.
    """
    root_s = str(type_smoke_root)
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "run",
            "-s",
            "approval-e2e-smoke",
            "-p",
            "approval_e2e_smoke",
            "--project-root",
            root_s,
            "--profiles-dir",
            root_s,
            "--dry-run",
        ],
        env=_env(),
    )
    assert result.exit_code == 0, result.output
    assert "approval_e2e_smoke" in result.output
    assert "approval-e2e-smoke" in result.output
    assert "Prompt stem/raw=" in result.output
