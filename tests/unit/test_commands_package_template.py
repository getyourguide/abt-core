"""Tests for ``abt.commands.package_template``."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.commands.package_template import copy_package_agent_template


def test_copy_package_agent_template_bad_ref() -> None:
    with pytest.raises(ValueError, match="pkg_id.template_name"):
        copy_package_agent_template(Path("."), "nodot")


def test_copy_package_agent_template_copies_agent_and_few_shots(tmp_path: Path) -> None:
    pkg = tmp_path / ".abt_packages" / "p" / "templates" / "t1"
    pkg.mkdir(parents=True)
    (tmp_path / ".abt_packages" / "p" / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
    (pkg / "agent.md").write_text("body", encoding="utf-8")
    fs = pkg / "few_shots"
    fs.mkdir()
    (fs / "one.yaml").write_text("x: 1\n", encoding="utf-8")

    written = copy_package_agent_template(tmp_path, "mypkg.t1")
    agents = tmp_path / "agents" / "t1.md"
    few = tmp_path / "few_shots" / "one.yaml"
    assert agents in written
    assert few in written
    assert agents.read_text() == "body"


def test_copy_package_agent_template_file_exists(tmp_path: Path) -> None:
    pkg = tmp_path / ".abt_packages" / "p" / "templates" / "t1"
    pkg.mkdir(parents=True)
    (tmp_path / ".abt_packages" / "p" / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
    (pkg / "agent.md").write_text("body", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "t1.md").write_text("old", encoding="utf-8")
    with pytest.raises(FileExistsError):
        copy_package_agent_template(tmp_path, "mypkg.t1")


def test_copy_package_agent_template_force_overwrites(tmp_path: Path) -> None:
    pkg = tmp_path / ".abt_packages" / "p" / "templates" / "t1"
    pkg.mkdir(parents=True)
    (tmp_path / ".abt_packages" / "p" / "abt_package.yaml").write_text("name: mypkg\n", encoding="utf-8")
    (pkg / "agent.md").write_text("new", encoding="utf-8")
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "t1.md").write_text("old", encoding="utf-8")
    copy_package_agent_template(tmp_path, "mypkg.t1", force=True)
    assert (tmp_path / "agents" / "t1.md").read_text() == "new"


def test_copy_package_agent_template_missing(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="No template"):
        copy_package_agent_template(tmp_path, "mypkg.t1")
