"""Unit tests for ``abt list`` output (agent names and tags)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.cli.list import _list_command

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")


@pytest.fixture(autouse=True)
def _clear_workspace_env(monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def _write_profiles(root: Path) -> None:
    (root / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: bedrock\n"
        "      model_id: eu.anthropic.claude-sonnet-4-20250514-v1:0\n"
        "      region: eu-central-1\n"
    )


def _minimal_project(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "plain.md").write_text("---\ndescription: Plain\n---\n\nBody\n")
    (tmp_path / "agents" / "tagged.md").write_text(
        "---\nname: tagged\ndescription: Tagged\ntags:\n  - foo\n  - bar\n---\n\nBody\n"
    )
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)


def test_list_command_prints_agents_and_tag_suffixes(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _minimal_project(tmp_path)
    rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=False)
    out = capsys.readouterr().out
    assert rc == 0
    assert "plain\n" in out
    assert "tagged  [foo, bar]\n" in out


def test_list_command_by_tags_groups_and_untagged_bucket(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _minimal_project(tmp_path)
    rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "(untagged): plain\n" in out
    assert "bar: tagged\n" in out
    assert "foo: tagged\n" in out


def test_list_command_accepts_cli_template_vars(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "uses_var.md").write_text("---\ndescription: Uses var\n---\n\n{{ var('ticket_id') }}\n")
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)

    rc = _list_command(
        str(tmp_path),
        target=None,
        profiles_dir=None,
        by_tags=False,
        cli_template_vars={"ticket_id": "DATA-42"},
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "uses_var\n" in out


def test_list_command_by_tags_typeerror_when_list_project_returns_non_dict(
    tmp_path: Path,
) -> None:
    _minimal_project(tmp_path)
    with patch("abt.cli.list.list_project", return_value=[]):
        with pytest.raises(TypeError, match="Expected dict from list_project"):
            _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=True)


def _chain_project(tmp_path: Path) -> None:
    """3-agent chain: alpha (leaf) <- beta <- gamma (terminal)."""
    (tmp_path / "agents").mkdir(parents=True)
    (tmp_path / "agents" / "alpha.md").write_text("---\nname: alpha\ndescription: Alpha\n---\n\nBody\n")
    (tmp_path / "agents" / "beta.md").write_text(
        "---\nname: beta\ndescription: Beta\nsubagents: [alpha]\n---\n\nBody\n"
    )
    (tmp_path / "agents" / "gamma.md").write_text(
        "---\nname: gamma\ndescription: Gamma\nsubagents: [beta]\n---\n\nBody\n"
    )
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    _write_profiles(tmp_path)


def test_list_command_workflow_shows_downstream_consumers(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _chain_project(tmp_path)
    rc = _list_command(
        str(tmp_path),
        target=None,
        profiles_dir=None,
        by_tags=False,
        filter_agent="alpha",
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "downstream consumers" in out
    assert "beta" in out
    assert "gamma" not in out


def test_list_command_workflow_typeerror_when_not_workflow_view(tmp_path: Path) -> None:
    _minimal_project(tmp_path)
    with patch("abt.cli.list.list_project", return_value=["wrong"]):
        with pytest.raises(TypeError, match="Expected AgentWiringView"):
            _list_command(
                str(tmp_path),
                target=None,
                profiles_dir=None,
                by_tags=False,
                filter_agent="any",
            )


def test_list_command_valueerror_from_list_agent_display_rows_returns_exit_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _minimal_project(tmp_path)
    with patch("abt.cli.list.list_agent_display_rows", side_effect=ValueError("bad list")):
        rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=False)
    assert rc == 1
    err = capsys.readouterr().err
    assert "ERROR:" in err
    assert "bad list" in err


def test_list_command_unknown_agent_selector_returns_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from abt.selector import UnknownAgentError

    _minimal_project(tmp_path)
    err = UnknownAgentError("Unknown agent in list selector 'nope'.", code="E_CLI_USAGE")
    with patch("abt.cli.list.list_agent_display_rows", side_effect=err):
        rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=False)
    assert rc == 2
    assert "(E_CLI_USAGE)" in capsys.readouterr().err


def test_list_command_runtimeerror_from_list_agent_display_rows_returns_exit_1(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _minimal_project(tmp_path)
    with patch("abt.cli.list.list_agent_display_rows", side_effect=RuntimeError("boom")):
        rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=False)
    assert rc == 1
    assert "boom" in capsys.readouterr().err


def test_list_json_prints_agents_and_workflows(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _minimal_project(tmp_path)
    rc = _list_command(str(tmp_path), target=None, profiles_dir=None, by_tags=False, as_json=True)
    data = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert [(a["name"], a["tags"]) for a in data["agents"]] == [("plain", []), ("tagged", ["foo", "bar"])]
    assert data["workflows"] == []


def test_list_json_rejects_incompatible_flags(tmp_path: Path) -> None:
    _minimal_project(tmp_path)
    result = CliRunner().invoke(_cli, ["list", "--json", "--tags", "--project-root", str(tmp_path)])
    assert result.exit_code != 0
    assert "--json cannot be combined" in str(result.exception)


@pytest.mark.parametrize(("flags", "quiet"), [([], False), (["-q"], True), (["--quiet"], True)])
def test_list_quiet_reaches_the_cli_reporter(tmp_path: Path, flags: list[str], quiet: bool) -> None:
    """Reporters from earlier tests stay subscribed on the global bus, so assert the wiring, not stderr text."""
    _minimal_project(tmp_path)
    with patch("abt.cli.list.setup_cli_reporter") as setup:
        result = CliRunner().invoke(_cli, ["list", *flags, "--project-root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert setup.call_args.kwargs["quiet"] is quiet
