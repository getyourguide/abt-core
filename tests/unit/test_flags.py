"""Tests for abt.yaml ``flags:`` merge choke point."""

from __future__ import annotations

import warnings
from dataclasses import fields
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.cli._flags import prepare_cli_logging
from abt.commands.flags import (
    FLAG_REGISTRY,
    effective_fail_fast,
    effective_lazy_context_for_bootstrap,
    effective_live_compile,
    effective_no_partial_parse,
    invocation_flags_scope,
    read_project_flags,
    registry_specs_for_command,
    resolve_invocation_flags,
    unknown_project_flags_message,
)
from abt.contracts.flags import ProjectFlags
from abt.exceptions import AbtError
from abt.infra.config.settings import reset_settings
from abt.runtime.effective_config import resolve_effective_mcp_settings


def test_prefer_yaml_flags_over_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    monkeypatch.delenv("ABT_STATELESS", raising=False)
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.stateless is True


def test_prefer_env_over_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    monkeypatch.setenv("ABT_STATELESS", "0")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.stateless is False


def test_prefer_cli_over_env_and_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: false\n", encoding="utf-8")
    monkeypatch.setenv("ABT_STATELESS", "0")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={"stateless": True})
    assert flags.stateless is True


def test_cli_no_stateless_overrides_env_and_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test --no-stateless (explicit False) overrides env and yaml (both set to true)."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    monkeypatch.setenv("ABT_STATELESS", "1")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="docs", cli={"stateless": False})
    assert flags.stateless is False


def test_artifact_dir_requires_stateless(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    with pytest.raises(AbtError, match="--artifact-dir requires --stateless"):
        resolve_invocation_flags(
            project_root=str(root),
            command="run",
            cli={"artifact_dir": "/tmp/out"},
        )


def test_partial_parse_no_partial_parse_cli(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    flags = resolve_invocation_flags(
        project_root=str(root),
        command="compile",
        cli={"partial_parse": True},
    )
    assert flags.partial_parse is False


def test_registry_includes_stateless_for_compile() -> None:
    names = {spec.name for spec in registry_specs_for_command("compile")}
    assert "stateless" in names
    assert "lazy_context" in names


def test_project_flags_fields_cover_registry() -> None:
    flag_field_names = {f.name for f in fields(ProjectFlags)}
    for spec in FLAG_REGISTRY:
        assert spec.name in flag_field_names, f"missing ProjectFlags field for {spec.name!r}"


def test_yaml_partial_parse_applies_to_test_command(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  partial_parse: false\n", encoding="utf-8")
    with invocation_flags_scope(project_root=str(root), command="test", cli={}):
        assert effective_no_partial_parse(False) is True


def test_yaml_fail_fast_applies_when_cli_omits_flag(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  fail_fast: true\n", encoding="utf-8")
    with invocation_flags_scope(project_root=str(root), command="test", cli={}):
        assert effective_fail_fast(False) is True


def test_yaml_lazy_context_applies_to_bootstrap(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  lazy_context: true\n", encoding="utf-8")
    with invocation_flags_scope(project_root=str(root), command="doctor", cli={}):
        assert effective_lazy_context_for_bootstrap(None) is True


def test_yaml_live_compile_applies_when_cli_omits_flag(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  live_compile: true\n", encoding="utf-8")
    with invocation_flags_scope(project_root=str(root), command="compile", cli={}):
        assert effective_live_compile(None) is True


def test_cli_no_live_overrides_yaml_live_compile_default(tmp_path: Path) -> None:
    """``--no-live`` must force an offline compile even when the project default is live."""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  live_compile: true\n", encoding="utf-8")
    with invocation_flags_scope(project_root=str(root), command="compile", cli={"live_compile": False}):
        assert effective_live_compile(None) is False


def test_effective_sanitize_mcp_schemas_reads_flags_yaml_without_scope(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  sanitize_mcp_schemas: false\n", encoding="utf-8")
    settings = resolve_effective_mcp_settings(project_root=root)
    assert settings.sanitize_schemas is False


def test_unknown_flag_is_ignored_and_close_match_suggested(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateles: true\n  stateless: true\n", encoding="utf-8")
    assert read_project_flags(root).stateless is True
    message = unknown_project_flags_message(root)
    assert message is not None
    assert "'stateles'" in message
    assert "Did you mean 'stateless'?" in message


def test_unknown_flag_without_close_match_lists_valid_flags(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  zzzzzz: true\n", encoding="utf-8")
    message = unknown_project_flags_message(root)
    assert message is not None
    assert "Valid flags:" in message
    assert all(spec.name in message for spec in FLAG_REGISTRY)


def test_known_flags_yield_no_unknown_message(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateless: true\n", encoding="utf-8")
    assert unknown_project_flags_message(root) is None


def test_prepare_cli_logging_prints_one_styled_warning_for_unknown_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateles: true\n", encoding="utf-8")
    with patch("abt.cli._flags._configure_cli_logging"), warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        prepare_cli_logging(project_root=str(root), command="compile", final_response=False, cli_overrides={})
    err = capsys.readouterr().err
    assert err.count("Warning:") == 1
    assert "Did you mean 'stateless'?" in err
    assert ".py" not in err
    assert not caught


def test_prepare_cli_logging_debug_prints_one_unknown_flag_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--debug mirrors logger warnings on the console, so later flag reads must not repeat the styled line."""
    import logging

    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateles: true\n", encoding="utf-8")
    try:
        prepare_cli_logging(
            project_root=str(root), command="compile", final_response=False, cli_overrides={"debug": True}
        )
        read_project_flags(root)
        read_project_flags(root)
    finally:
        for h in list(root_logger.handlers):
            root_logger.removeHandler(h)
        for h in handlers:
            root_logger.addHandler(h)
        root_logger.setLevel(level)
    assert capsys.readouterr().err.count("unknown flag 'stateles'") == 1


def test_read_project_flags_logs_unknown_flag_once_per_project(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  stateles: true\n", encoding="utf-8")
    with caplog.at_level("WARNING"):
        for _ in range(3):
            read_project_flags(root)
    assert sum("unknown flag 'stateles'" in r.getMessage() for r in caplog.records) == 1


def test_cli_overrides_from_params_registry_parity() -> None:
    from abt.commands.flags import cli_overrides_from_params

    cli = cli_overrides_from_params(
        "run",
        {
            "stateless": True,
            "artifact_dir": "/tmp/out",
            "lazy": True,
            "no_partial_parse": True,
            "live_compile": True,
            "debug": True,
        },
    )
    assert cli == {
        "stateless": True,
        "artifact_dir": "/tmp/out",
        "lazy": True,
        "partial_parse": True,
        "live_compile": True,
        "debug": True,
    }
    assert cli_overrides_from_params("test", {"fail_fast": True}) == {"fail_fast": True}
    assert cli_overrides_from_params("run", {"lazy": False, "no_lazy": True}) == {"lazy": False}
    assert cli_overrides_from_params("run", {"debug": False}) == {"debug": False}


def test_debug_flag_yaml_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  debug: true\n", encoding="utf-8")
    monkeypatch.delenv("ABT_DEBUG", raising=False)
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.debug is True
    monkeypatch.setenv("ABT_DEBUG", "0")
    reset_settings()
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={})
    assert flags.debug is False
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli={"debug": True})
    assert flags.debug is True


def test_parse_runner_cli_args_rejects_guardrail_kwargs() -> None:
    from abt.runner.cli_args import parse_runner_cli_args

    with pytest.raises(ValueError, match="config-only"):
        parse_runner_cli_args(["dispatch", "-s", "wf"], {"graceful_timeout_seconds": 42.0})
    with pytest.raises(ValueError, match="config-only"):
        parse_runner_cli_args(["dispatch", "-s", "wf"], {"max_model_calls": 7})


def test_runner_debug_false_overrides_yaml_true(tmp_path: Path) -> None:
    from abt.commands.flags import cli_overrides_from_runner_opts
    from abt.runner.cli_args import RunnerInvokeOptions

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  debug: true\n", encoding="utf-8")
    opts = RunnerInvokeOptions(command="run", project_root=str(root), debug=False)
    cli = cli_overrides_from_runner_opts(opts)
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli=cli)
    assert flags.debug is False


def test_runner_debug_unset_uses_yaml_true(tmp_path: Path) -> None:
    from abt.commands.flags import cli_overrides_from_runner_opts
    from abt.runner.cli_args import RunnerInvokeOptions

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text("flags:\n  debug: true\n", encoding="utf-8")
    opts = RunnerInvokeOptions(command="run", project_root=str(root))
    cli = cli_overrides_from_runner_opts(opts)
    assert "debug" not in cli
    flags = resolve_invocation_flags(project_root=str(root), command="run", cli=cli)
    assert flags.debug is True


def test_project_flags_drive_every_effective_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.commands.flags import (
        cli_overrides_from_params,
        effective_debug,
        effective_lazy_context,
        effective_stateless,
        partial_parse_cache_enabled,
        require_invocation_flags,
    )

    root = tmp_path / "proj"
    root.mkdir()
    (root / "abt.yaml").write_text(
        "flags:\n"
        "  lazy_context: true\n"
        "  partial_parse: false\n"
        "  debug: true\n"
        "  sanitize_mcp_schemas: false\n"
        "  strict_tools: true\n"
        "  fail_fast: true\n"
        "  live_compile: true\n",
        encoding="utf-8",
    )
    with invocation_flags_scope(project_root=root, command="compile", cli={}):
        assert effective_lazy_context() is True
        assert effective_no_partial_parse() is True
        assert partial_parse_cache_enabled() is False
        assert effective_debug() is True
        assert effective_live_compile() is True
    with invocation_flags_scope(project_root=root, command="test", cli={}):
        assert effective_fail_fast() is True

    monkeypatch.delenv("ABT_LAZY_CONTEXT", raising=False)
    assert effective_lazy_context(cli_lazy=True) is True
    assert effective_lazy_context_for_bootstrap(cli_lazy=False) is False
    assert effective_stateless(cli_stateless=True) is True
    assert effective_debug(cli_debug=False) is False

    (root / "abt.yaml").write_text("flags:\n  partial_parse: false\n", encoding="utf-8")
    monkeypatch.setenv("ABT_PARTIAL_PARSE", "1")
    reset_settings()
    assert resolve_invocation_flags(project_root=str(root), command="compile", cli={}).partial_parse is True
    monkeypatch.setenv("ABT_STATELESS", "0")
    reset_settings()
    assert resolve_invocation_flags(project_root=str(root), command="run", cli={}).stateless is False

    with pytest.raises(RuntimeError, match="Invocation flags are not active"):
        require_invocation_flags()
    assert cli_overrides_from_params("compile", {"lazy": True}) == {"lazy": True}
    with pytest.raises(AbtError, match="only supported for 'run'"):
        resolve_invocation_flags(
            project_root=str(root),
            command="compile",
            cli={"artifact_dir": "/tmp/out", "stateless": True},
        )


def test_sdk_compile_project_honours_abt_yaml_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``flags: {partial_parse: false}`` applies to an SDK compile too (no CLI scope bound)."""
    from abt.commands.compile import compile_project

    monkeypatch.delenv("ABT_PARTIAL_PARSE", raising=False)
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text("---\ndescription: d\n---\nhi\n", encoding="utf-8")
    (tmp_path / "abt.yaml").write_text("name: p\nflags:\n  partial_parse: false\n", encoding="utf-8")
    first = compile_project(tmp_path, write_manifest_file=False)
    second = compile_project(tmp_path, write_manifest_file=False)
    assert first.metadata.invocation_id != second.metadata.invocation_id
