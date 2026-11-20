"""CLI integration: compile fails when a catalog exposure is unreachable."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from abt.cli import _cli


@pytest.fixture(autouse=True)
def _clear_agent_workspace_dir_between_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def _write_agent(root: Path, filename: str, *, name: str, body: str = "You are x.") -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm = {"description": "d", "name": name}
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body
    (agents_dir / filename).write_text(text, encoding="utf-8")


@pytest.mark.integration
def test_cli_compile_unreachable_output_nonzero_exit(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  exposures: exposures\n",
        encoding="utf-8",
    )
    _write_agent(tmp_path, "solo.md", name="solo", body="You.")
    (tmp_path / "exposures").mkdir()
    (tmp_path / "exposures" / "orphan.yaml").write_text(
        "name: orphan\ntype: slack\ncredentials: slack\nconfig:\n  channel_id: C1\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    result = runner.invoke(_cli, ["compile", "--project-root", str(tmp_path)])
    combined = (result.output or "") + (result.stderr or "")
    assert result.exit_code != 0, combined
    assert "unreachable" in combined.lower()
