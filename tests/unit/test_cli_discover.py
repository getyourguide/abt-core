"""Tests for ``abt discover`` CLI."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.cli import _cli
from abt.commands.discover import DiscoverKind, DiscoverMatch

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _ar(name: str, description: str = "desc") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description=description,
        source_path=f"agents/{name}.md",
        system_prompt="sys",
    )


def _manifest(*agents: AgentResource) -> WritableManifest:
    names = [a.name for a in agents]
    pm = {n: [] for n in names}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={a.name: a for a in agents},
        parent_map=pm,
        child_map=pm,
        skills=[],
        mcps=[],
    )


def _fake_bootstrap(manifest: WritableManifest):
    @contextmanager
    def _cm(**_kwargs: object):
        yield SimpleNamespace(
            manifest=manifest,
            root=Path("/tmp"),
            project_ctx=MagicMock(),
            merged_template_vars={},
        )

    return _cm


async def _fake_discover_unified(query, manifest, *, top_k=6):
    return [
        DiscoverMatch(name="leaf", kind=DiscoverKind.AGENTS, score=8.0, reason="fits"),
    ]


async def _fake_discover_empty(query, manifest, *, top_k=6):
    return []


def _empty_manifest() -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )


def test_discover_cli_no_mode_flags_needed() -> None:
    m = _manifest(_ar("alpha", "first"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            with patch("abt.cli.discover.discover_unified", _fake_discover_unified):
                result = runner.invoke(_cli, ["discover", "my task", "--project-root", "."])
    assert result.exit_code == 0, result.output
    assert "leaf" in result.output


def test_discover_cli_dry_run_human() -> None:
    m = _manifest(_ar("alpha", "first"), _ar("beta", "second"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            result = runner.invoke(
                _cli,
                ["discover", "x", "--dry-run", "--project-root", "."],
            )
    assert result.exit_code == 0, result.output
    assert "alpha" in result.output
    assert "first" in result.output


def test_discover_cli_dry_run_json() -> None:
    m = _manifest(_ar("gamma", "g desc"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            result = runner.invoke(
                _cli,
                ["discover", "x", "--dry-run", "--json", "--project-root", "."],
            )
    assert result.exit_code == 0, result.output
    assert '"agents"' in result.output
    assert '"name": "gamma"' in result.output


def test_discover_cli_json_after_model() -> None:
    m = _manifest(_ar("leaf", "leaf work"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            with patch("abt.cli.discover.discover_unified", _fake_discover_unified):
                result = runner.invoke(
                    _cli,
                    ["discover", "do leaf", "--json", "--project-root", "."],
                )
    assert result.exit_code == 0, result.output
    assert '"name": "leaf"' in result.output
    assert '"kind": "agents"' in result.output
    assert '"description": "leaf work"' in result.output


def test_discover_cli_human_after_model_shows_type() -> None:
    m = _manifest(_ar("leaf", "leaf work"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            with patch("abt.cli.discover.discover_unified", _fake_discover_unified):
                result = runner.invoke(
                    _cli,
                    ["discover", "do leaf", "--project-root", "."],
                )
    assert result.exit_code == 0, result.output
    assert "leaf" in result.output
    assert "fits" in result.output
    assert "[Agent]" in result.output


def test_discover_cli_empty_matches_shows_hint() -> None:
    m = _manifest(_ar("orphan", "lonely"))
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            with patch("abt.cli.discover.discover_unified", _fake_discover_empty):
                result = runner.invoke(
                    _cli,
                    ["discover", "nothing", "--project-root", "."],
                )
    assert result.exit_code == 0, result.output
    assert "abt list" in result.output


def test_discover_cli_bootstrap_error_exit_1() -> None:
    runner = CliRunner()

    @contextmanager
    def boom(**_k):
        raise ValueError("compile failed")

    with patch("abt.cli.discover.bootstrap_project", boom):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            result = runner.invoke(
                _cli,
                ["discover", "q", "--project-root", "."],
            )
    assert result.exit_code == 1
    assert result.exception is not None
    assert "compile failed" in str(result.exception)


def test_discover_cli_invalid_vars_exit_2() -> None:
    runner = CliRunner()
    with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
        result = runner.invoke(
            _cli,
            ["discover", "q", "--vars", "{{not yaml", "--project-root", "."],
        )
    assert result.exit_code == 1
    assert result.exception is not None
    assert "Invalid YAML/JSON for --vars" in str(result.exception)


def test_discover_cli_model_error_exit_1() -> None:
    m = _manifest(_ar("leaf", "d"))
    runner = CliRunner()

    async def _boom(*_a, **_k):
        raise RuntimeError("llm failed")

    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            with patch("abt.cli.discover.discover_unified", _boom):
                result = runner.invoke(_cli, ["discover", "task", "--project-root", "."])
    assert result.exit_code == 1
    assert "llm failed" in result.output


def test_discover_cli_dry_run_empty_manifest_message() -> None:
    m = _empty_manifest()
    runner = CliRunner()
    with patch("abt.cli.discover.bootstrap_project", _fake_bootstrap(m)):
        with patch("abt.cli.discover._cli_file_log_capture", lambda _w: nullcontext()):
            result = runner.invoke(
                _cli,
                ["discover", "x", "--dry-run", "--project-root", "."],
            )
    assert result.exit_code == 0, result.output
    assert "empty manifest" in result.output
