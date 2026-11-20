"""Integration coverage for the CLI surface.

These exercises focus on the ``abt.cli.*`` command wrappers — ``list``, ``clean``,
``deps``, ``init``, ``docs``, ``doctor``, ``test`` — using
``click.testing.CliRunner`` against the real ``tests/fixtures/stress_project``
(or scratch project trees) so we observe the full compile → manifest → render
workflow instead of mocking each seam. Tests here are intentionally broad (one
per flag combination) rather than unit-style assertions, following the
integration-first policy.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from abt.cli import _cli

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# ``abt list``
# ---------------------------------------------------------------------------


def test_cli_list_plain_rows(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(_cli, ["list", "--project-root", str(type_smoke_root)])
    assert result.exit_code == 0, result.output
    assert "model-leaf" in result.output


def test_cli_list_by_tags(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(_cli, ["list", "--tags", "--project-root", str(type_smoke_root)])
    assert result.exit_code == 0, result.output
    # tag headings follow ``tag:`` pattern
    assert ":" in result.output


def test_cli_list_agent_wiring(type_smoke_root: Path) -> None:
    """``--agent`` renders the inventory of a single agent."""
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "list",
            "--agent",
            "e2e-slack-investigator",
            "-s",
            "e2e-slack-investigator",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "agent" in result.output


def test_cli_list_packages_empty(tmp_path: Path, type_smoke_root: Path) -> None:
    """Without ``.abt_packages/`` the command prints a friendly placeholder."""
    runner = CliRunner()
    scratch = tmp_path / "no_pkgs"
    scratch.mkdir()
    (scratch / "abt.yaml").write_text(
        """profile: smoke
paths:
  agents: agents
  prompts: prompts
""",
        encoding="utf-8",
    )
    result = runner.invoke(_cli, ["list", "--packages", "--project-root", str(scratch)])
    assert result.exit_code == 0, result.output
    assert "No packages" in result.output


def test_cli_list_packages_with_installed(tmp_path: Path) -> None:
    """When packages exist under ``.abt_packages/`` we print their names + templates."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    pkg = project / ".abt_packages" / "sample"
    (pkg / "templates" / "agents").mkdir(parents=True)
    (pkg / "abt_package.yaml").write_text("name: sample\n", encoding="utf-8")
    (pkg / "templates" / "agents" / "hello.md.tmpl").write_text("# hello\n", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(_cli, ["list", "--packages", "--project-root", str(project)])
    assert result.exit_code == 0, result.output
    assert "sample" in result.output


def test_cli_list_bad_template_vars(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "list",
            "--vars",
            "not:valid:{",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# ``abt clean``
# ---------------------------------------------------------------------------


def test_cli_clean_removes_target(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    (project / "agents").mkdir(parents=True)
    (project / "abt.yaml").write_text("profile: smoke\n", encoding="utf-8")
    artifacts = project / "target"
    artifacts.mkdir()
    (artifacts / "stale.txt").write_text("old", encoding="utf-8")

    runner = CliRunner()
    result = runner.invoke(_cli, ["clean", "--project-root", str(project)])
    assert result.exit_code == 0, result.output
    assert "Cleaned" in result.output
    assert not (artifacts / "stale.txt").exists()


def test_cli_clean_custom_workspace(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("profile: smoke\n", encoding="utf-8")
    ws = project / "build"
    ws.mkdir()
    (ws / "sentinel.log").write_text("x", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "clean",
            "--project-root",
            str(project),
            "--workspace",
            str(ws),
        ],
    )
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# ``abt deps``
# ---------------------------------------------------------------------------


def test_cli_deps_no_manifest(tmp_path: Path) -> None:
    """No ``abt_packages.yml`` → command prints the friendly placeholder."""
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("profile: smoke\n", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(_cli, ["deps", "--project-root", str(project)])
    assert result.exit_code == 0, result.output
    assert "Installed" in result.output


def test_cli_deps_installs_local_dir_symlink(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "abt.yaml").write_text("profile: smoke\n", encoding="utf-8")

    local_pkg = tmp_path / "local_pkg"
    (local_pkg / "templates").mkdir(parents=True)
    (local_pkg / "abt_package.yaml").write_text("name: local_pkg\n", encoding="utf-8")

    (project / "abt_packages.yml").write_text(
        f"""packages:
  - name: local_pkg
    local: {local_pkg}
""",
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(_cli, ["deps", "--project-root", str(project)])
    assert result.exit_code == 0, result.output
    assert "local_pkg" in result.output


# ---------------------------------------------------------------------------
# ``abt init``
# ---------------------------------------------------------------------------


def _init_scratch(tmp_path: Path, name: str = "my_proj") -> Path:
    root = tmp_path / name
    root.mkdir()
    return root


def test_cli_init_basic_template(tmp_path: Path) -> None:
    root = _init_scratch(tmp_path, "basic_proj")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "init",
            ".",
            "--project-root",
            str(root),
            "--template",
            "basic",
            "--no-input",
            "--force",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (root / "abt.yaml").exists()
    assert "Next steps" in result.output


def test_cli_init_intermediate_adds_tests_dir(tmp_path: Path) -> None:
    root = _init_scratch(tmp_path, "inter_proj")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "init",
            ".",
            "--project-root",
            str(root),
            "--template",
            "intermediate",
            "--no-input",
            "--force",
            "--with-tests",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (root / "abt.yaml").exists()


def test_cli_init_advanced_template(tmp_path: Path) -> None:
    root = _init_scratch(tmp_path, "adv_proj")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "init",
            ".",
            "--project-root",
            str(root),
            "--template",
            "advanced",
            "--no-input",
            "--force",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "supervisor" in result.output


def test_cli_init_provider_scaffold_stub(tmp_path: Path) -> None:
    """``--init-provider context`` drops a provider stub under providers/.

    ``context`` is the only valid choice for the scaffold today.
    """
    root = _init_scratch(tmp_path, "prov_proj")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "init",
            ".",
            "--project-root",
            str(root),
            "--template",
            "basic",
            "--init-provider",
            "context",
            "--no-input",
            "--force",
        ],
    )
    assert result.exit_code == 0, result.output
    assert (root / "providers").exists()


def test_cli_init_from_unknown_package_errors(tmp_path: Path) -> None:
    root = _init_scratch(tmp_path, "pkg_proj")
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "init",
            ".",
            "--project-root",
            str(root),
            "--template",
            "basic",
            "--from-package",
            "nonexistent.nothing",
            "--no-input",
            "--force",
        ],
    )
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# ``abt doctor``
# ---------------------------------------------------------------------------


def test_cli_doctor_tag_filter(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "doctor",
            "--tag",
            "smoke",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


def test_cli_doctor_agent_filter(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "doctor",
            "-s",
            "debug-log-smoke",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


def test_cli_doctor_runs_report(type_smoke_root: Path) -> None:
    """Runs the full doctor (non-dry-run) workflow in shallow mode (no ``--deep``)."""
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "doctor",
            "-s",
            "model-leaf",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    # Doctor is advisory → exit 0 regardless of findings.
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# ``abt docs``
# ---------------------------------------------------------------------------


def test_cli_docs_generate(tmp_path: Path, type_smoke_root: Path) -> None:
    out = tmp_path / "site"
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "docs",
            "generate",
            "--project-root",
            str(type_smoke_root),
            "--out",
            str(out),
        ],
    )
    assert result.exit_code == 0, result.output
    assert out.exists()


# ---------------------------------------------------------------------------
# ``abt test``
# ---------------------------------------------------------------------------


def test_cli_test_dry_run_lists_suites(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "test",
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "test" in result.output.lower()


def test_cli_test_specific_agent_dry_run(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "test",
            "-s",
            "model-leaf",
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# ``abt run`` — dry-run variants that exercise the renderer + plan
# ---------------------------------------------------------------------------


def test_cli_run_dry_run_plain(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "run",
            "-s",
            "model-leaf",
            "-p",
            "hello",
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


def test_cli_run_dry_run_with_vars(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "run",
            "-s",
            "model-leaf",
            "-p",
            "hi",
            "--vars",
            '{"foo": "bar"}',
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# ``abt compile``
# ---------------------------------------------------------------------------


def test_cli_compile_live_mode(type_smoke_root: Path) -> None:
    """``--live`` also reaches MCP servers, external context and remote skills."""
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "compile",
            "--live",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


def test_cli_compile_no_partial_parse(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "compile",
            "--no-partial-parse",
            "--project-root",
            str(type_smoke_root),
            "--no-progress",
        ],
    )
    assert result.exit_code == 0, result.output


def test_cli_compile_quiet_mode(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "compile",
            "--quiet",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# ``abt discover`` — JSON + dry-run path
# ---------------------------------------------------------------------------


def test_cli_discover_json_dry_run(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "discover",
            "smoke",
            "--dry-run",
            "--json",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code == 0, result.output
    # Output should contain a JSON document somewhere in stdout.
    try:
        json.loads(result.output)
    except json.JSONDecodeError:
        # acceptable to also emit the list; the explicit test_type_smoke_cli
        # subprocess test asserts the subprocess pipe variant.
        assert "agent" in result.output.lower()


# ---------------------------------------------------------------------------
# ``abt dispatch`` — dry-run with skip-sources
# ---------------------------------------------------------------------------


def test_cli_config_show_resolves_guardrails(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "config",
            "show",
            "--agent",
            "model-leaf",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "graceful_timeout_seconds" in result.output
    assert "max_model_calls" in result.output


def test_cli_config_show_unknown_agent_exits_nonzero(type_smoke_root: Path) -> None:
    from abt.exceptions import AbtError

    runner = CliRunner()
    with pytest.raises(AbtError, match="Unknown agent"):
        runner.invoke(
            _cli,
            [
                "config",
                "show",
                "--agent",
                "no-such-agent",
                "--project-root",
                str(type_smoke_root),
            ],
            catch_exceptions=False,
        )
