"""Project commands refuse a directory without ``abt.yaml`` and leave it untouched."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from abt.cli import main
from abt.exceptions import AbtError
from abt.project_root import require_project_root


def test_require_project_root_walks_up_to_abt_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    nested = tmp_path / "agents"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert require_project_root(".") == tmp_path


def test_dot_slash_walks_up_like_dot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    nested = tmp_path / "agents"
    nested.mkdir()
    monkeypatch.chdir(nested)
    assert require_project_root("./") == tmp_path


def test_require_project_root_names_the_missing_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(AbtError, match="No abt.yaml found") as exc:
        require_project_root(".")
    assert exc.value.code == "E_NO_PROJECT"


@pytest.mark.parametrize(
    "args",
    [
        ["compile"],
        ["clean"],
        ["list"],
        ["graph", "wf"],
        ["watch", "list"],
        ["run", "-s", "agent", "-p", "hi"],
        ["dispatch", "-s", "wf"],
        ["test"],
        ["doctor"],
        ["docs", "serve"],
        ["docs", "package", "shorthand"],
        ["config", "resolve"],
        ["approvals", "list"],
    ],
)
def test_command_outside_a_project_fails_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    with patch("sys.argv", ["abt", *args]), pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    assert "No abt.yaml found" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
