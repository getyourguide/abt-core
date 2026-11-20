"""Unit tests for abt.cli — argument parsing and command dispatch."""

from __future__ import annotations

import asyncio
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from conftest import stub_manifest as _stub_manifest

from abt.cli import main
from abt.cli._run_common import emit_cli_agent_run_outcome
from abt.cli.docs import _docs_serve
from abt.commands.run import run_project_invocation
from abt.infra.cli_logging import cli_file_log_capture
from abt.runner.core import AbtRunnerResult
from abt.selector import SelectedAgent

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

# ---------------------------------------------------------------------------
# _docs_serve
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_workspace_env(monkeypatch):
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)


def test_docs_serve_returns_1_when_no_index(tmp_path: Path) -> None:
    rc = _docs_serve(str(tmp_path), 8080, target=None, profiles_dir=None)
    assert rc == 1


def test_docs_serve_writes_error_when_no_index(tmp_path: Path, capsys) -> None:
    _docs_serve(str(tmp_path), 8080, target=None, profiles_dir=None)
    assert "abt docs generate" in capsys.readouterr().err


def test_docs_serve_starts_server_then_keyboard_interrupt(tmp_path: Path) -> None:
    docs_dir = tmp_path / "target" / "docs"
    docs_dir.mkdir(parents=True)
    (docs_dir / "index.html").write_text("<html/>")

    with patch("abt.cli.docs.asyncio.run", side_effect=KeyboardInterrupt):
        rc = _docs_serve(str(tmp_path), 9090, target=None, profiles_dir=None)
    assert rc == 0


# ---------------------------------------------------------------------------
# run_project_invocation (execute seam)
# + emit_cli_agent_run_outcome (outcome rendering)
# ---------------------------------------------------------------------------


_MANIFEST = _stub_manifest(["my-agent"])


def _sel(name: str) -> SelectedAgent:
    return SelectedAgent(name=name)


def _invoke_run(sel: SelectedAgent, prompt: str, context_file: str | None = None, **kwargs):
    """Run the agent-execution seam like the runner does for ``abt run``."""
    return asyncio.run(
        run_project_invocation(
            sel,
            prompt,
            context_file,
            ".",
            manifest=_MANIFEST,
            target=None,
            profiles_dir=None,
            workspace=kwargs.pop("workspace", None),
            **kwargs,
        )
    )


def test_run_command_returns_0_on_success() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=fake_result)

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("my-agent"), "hello")
    assert emit_cli_agent_run_outcome(result, final_response=False) == 0


def test_run_command_returns_1_on_failure() -> None:
    fake_result = SimpleNamespace(ok=False, footnote="", error="boom")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=fake_result)

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("my-agent"), "hello")
    assert emit_cli_agent_run_outcome(result, final_response=False) == 1


def test_run_command_writes_footnote_to_stderr(capsys) -> None:
    fake_result = SimpleNamespace(ok=True, footnote="Tools used: x", error="")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=fake_result)

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("my-agent"), "hello")
    emit_cli_agent_run_outcome(result, final_response=False)
    assert "Tools used: x" in capsys.readouterr().err


def test_run_command_final_response_suppresses_footnote_stderr(capsys) -> None:
    fake_result = SimpleNamespace(ok=True, footnote="Tools used: x", error="", text="")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=fake_result)

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("my-agent"), "hello", final_response=True)
    emit_cli_agent_run_outcome(result, final_response=True)
    assert "Tools used: x" not in capsys.readouterr().err


def test_run_command_final_response_prints_text(capsys) -> None:
    factory = MagicMock()
    factory.run_by_name = AsyncMock(
        return_value=SimpleNamespace(ok=True, footnote="", error="", text="Final output"),
    )

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("agent-a"), "hello", final_response=True)
    emit_cli_agent_run_outcome(result, final_response=True)

    captured = capsys.readouterr()
    assert "Final output" in captured.out


def test_run_command_final_response_leaves_plain_text_unformatted_without_schema(capsys) -> None:
    """Regression: pretty-printing must be gated on ``result.structured`` actually being
    set (i.e. an output_schema was configured), not on the text merely looking JSON-shaped —
    an agent with no schema at all must never have its raw text reformatted."""
    factory = MagicMock()
    factory.run_by_name = AsyncMock(
        return_value=SimpleNamespace(ok=True, footnote="", error="", text='{"not": "structured"}'),
    )

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("agent-a"), "hello", final_response=True)
    emit_cli_agent_run_outcome(result, final_response=True)

    captured = capsys.readouterr()
    assert captured.out == '{"not": "structured"}\n'


def test_run_command_final_response_pretty_prints_structured_output(capsys) -> None:
    """Regression: a structured result must render as indented JSON, not the raw
    compact text used internally for contract validation."""
    factory = MagicMock()
    factory.run_by_name = AsyncMock(
        return_value=SimpleNamespace(
            ok=True,
            footnote="",
            error="",
            text='{"answer":"Paris","confidence":0.9}',
            structured={"answer": "Paris", "confidence": 0.9},
        ),
    )

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("agent-a"), "hello", final_response=True)
    emit_cli_agent_run_outcome(result, final_response=True)

    captured = capsys.readouterr()
    assert captured.out == '{\n  "answer": "Paris",\n  "confidence": 0.9\n}\n'


def test_run_command_writes_error_to_stderr(capsys) -> None:
    fake_result = SimpleNamespace(ok=False, footnote="", error="Something broke")
    factory = MagicMock()
    factory.run_by_name = AsyncMock(return_value=fake_result)

    with patch("abt.commands.run.AgentBuildTool", return_value=factory):
        result = _invoke_run(_sel("my-agent"), "hello")
    emit_cli_agent_run_outcome(result, final_response=False)
    assert "Something broke" in capsys.readouterr().err


def test_run_command_reads_context_file(tmp_path: Path) -> None:
    ctx = tmp_path / "ctx.txt"
    ctx.write_text("prior context")
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"thread_context": kwargs.get("thread_context")})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("agent"), "q", str(ctx))
    assert calls[0]["thread_context"] == "prior context"


def test_run_command_runs_single_selected_agent() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[str] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append(name)
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        result = _invoke_run(_sel("a"), "hello")
    assert emit_cli_agent_run_outcome(result, final_response=False) == 0
    assert calls == ["a"]


# ---------------------------------------------------------------------------
# main() — argument parsing
# ---------------------------------------------------------------------------


def test_main_load_dot_env_flag_loads_before_subcommand_runs(tmp_path: Path) -> None:
    """``--load-dot-env`` (root group) must load before the dispatched subcommand's body runs."""
    from click.testing import CliRunner

    from abt.cli import _cli

    order: list[str] = []
    with (
        patch("abt.cli.load_dot_env", side_effect=lambda: order.append("load_dot_env")),
        patch("abt.cli.compile._compile_command", side_effect=lambda *a, **kw: order.append("compile") or 0),
    ):
        result = CliRunner().invoke(_cli, ["--load-dot-env", "compile", "--project-root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert order == ["load_dot_env", "compile"]


def test_main_without_load_dot_env_flag_does_not_load(tmp_path: Path) -> None:
    from click.testing import CliRunner

    from abt.cli import _cli

    calls: list[str] = []
    with (
        patch("abt.cli.load_dot_env", side_effect=lambda: calls.append("loaded")),
        patch("abt.cli.compile._compile_command", return_value=0),
    ):
        result = CliRunner().invoke(_cli, ["compile", "--project-root", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert calls == []


def test_main_no_args_exits_1() -> None:
    with patch("sys.argv", ["abt"]):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 1


def test_main_default_configures_non_debug_logging(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "compile", "--project-root", str(tmp_path)]):
        with patch("abt.cli.compile.prepare_cli_logging") as mock_log:
            with patch("abt.cli.compile._compile_command", return_value=0):
                with pytest.raises(SystemExit):
                    main()
    assert mock_log.call_count == 1
    kwargs = mock_log.call_args_list[0].kwargs
    assert kwargs["command"] == "compile"
    assert kwargs["final_response"] is False
    assert "debug" not in kwargs["cli_overrides"]


def test_main_compile_subcommand_accepts_debug_flag(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "compile", "--debug", "--project-root", str(tmp_path)]):
        with patch("abt.cli.compile.prepare_cli_logging") as mock_log:
            with patch("abt.cli.compile._compile_command", return_value=0):
                with pytest.raises(SystemExit):
                    main()
    assert mock_log.call_count == 1
    kwargs = mock_log.call_args_list[0].kwargs
    assert kwargs["cli_overrides"].get("debug") is True
    assert kwargs["final_response"] is False


def test_main_compile_subcommand_accepts_final_response_flag(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "compile", "--final-response", "--project-root", str(tmp_path)]):
        with patch("abt.cli.compile.prepare_cli_logging") as mock_log:
            with patch("abt.cli.compile._compile_command", return_value=0):
                with pytest.raises(SystemExit):
                    main()
    assert mock_log.call_count == 1
    kwargs = mock_log.call_args_list[0].kwargs
    assert kwargs["final_response"] is True


def test_configure_cli_logging_sets_handler_levels() -> None:
    import logging

    from abt.cli._logging import _configure_cli_logging

    _configure_cli_logging(debug=False, final_response=True)
    assert logging.getLogger().level == logging.ERROR
    assert all(h.level == logging.ERROR for h in logging.getLogger().handlers)

    _configure_cli_logging(debug=True, final_response=True)
    assert logging.getLogger().level == logging.DEBUG
    assert all(h.level == logging.ERROR for h in logging.getLogger().handlers)

    _configure_cli_logging(debug=True, final_response=False)
    assert logging.getLogger().level == logging.DEBUG
    assert all(h.level == logging.DEBUG for h in logging.getLogger().handlers)

    _configure_cli_logging(debug=False, final_response=False)
    assert logging.getLogger().level == logging.INFO
    assert all(h.level == logging.ERROR for h in logging.getLogger().handlers)


def test_resolve_workspace_base_prefers_cli_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.cli._logging import _resolve_workspace_base

    cli_ws = tmp_path / "cli_ws"
    env_ws = tmp_path / "env_ws"
    cli_ws.mkdir()
    env_ws.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(env_ws))
    assert _resolve_workspace_base(str(tmp_path), str(cli_ws)) == cli_ws.resolve()


def test_resolve_workspace_base_honors_agent_workspace_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.cli._logging import _resolve_workspace_base

    env_ws = tmp_path / "from_env"
    env_ws.mkdir()
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(env_ws))
    assert _resolve_workspace_base(str(tmp_path), None) == env_ws.resolve()


def test_cli_file_log_capture_skips_debug_when_root_is_info(tmp_path: Path) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture, configure_cli_logging

    configure_cli_logging(debug=False, final_response=False)
    root = logging.getLogger()
    assert root.level == logging.INFO
    assert all(h.level == logging.ERROR for h in root.handlers)

    with cli_file_log_capture(tmp_path):
        logging.getLogger("abt.test.file_capture").debug("phase2-debug-line")
        logging.getLogger("abt.test.file_capture").info("phase2-info-line")
        logging.getLogger("abt.test.file_capture").warning("phase2-warn-line")

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "phase2-debug-line" not in log_text
    assert "phase2-info-line" in log_text
    assert "phase2-warn-line" in log_text
    assert root.level == logging.INFO


def test_cli_file_log_capture_writes_debug_when_debug_enabled(tmp_path: Path) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture, configure_cli_logging

    configure_cli_logging(debug=True, final_response=False)

    with cli_file_log_capture(tmp_path):
        logging.getLogger("abt.test.file_capture").debug("phase2-debug-line")
        logging.getLogger("abt.test.file_capture").info("phase2-info-line")

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "phase2-debug-line" in log_text
    assert "phase2-info-line" in log_text


def test_cli_file_log_capture_drops_only_third_party_debug(tmp_path: Path) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture, configure_cli_logging

    configure_cli_logging(debug=True, final_response=False)

    with cli_file_log_capture(tmp_path, debug=True):
        logging.getLogger("abt.sub.mod").debug("abt-debug-line")
        logging.getLogger("proj.mod").debug("proj-debug-line")
        logging.getLogger("abtx.lookalike").debug("lookalike-debug-line")  # ``abtx`` is not ``abt``
        logging.getLogger("proj.mod").info("proj-info-line")
        logging.getLogger("proj.mod").warning("proj-warn-line")

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "abt-debug-line" in log_text
    assert "proj-info-line" in log_text
    assert "proj-warn-line" in log_text
    assert "proj-debug-line" not in log_text
    assert "lookalike-debug-line" not in log_text


def test_host_configured_root_logging_ignores_abt_console_handler() -> None:
    import logging

    from abt.infra.cli_logging import configure_cli_logging, host_configured_root_logging

    root = logging.getLogger()
    configure_cli_logging(debug=False, final_response=False)
    assert host_configured_root_logging() is False

    host_handler = logging.NullHandler()
    root.addHandler(host_handler)
    try:
        assert host_configured_root_logging() is True
    finally:
        root.removeHandler(host_handler)


@pytest.fixture
def overlapping_captures(monkeypatch: pytest.MonkeyPatch):
    """Enter/leave ``cli_file_log_capture`` contexts in any order; leave any still open, so a failed assert can't leak."""
    import logging
    import os

    env = "ABT_CLI_LOG_HANDLER_ACTIVE"
    monkeypatch.delenv(env, raising=False)
    levels = {name: logging.getLogger(name or None).level for name in ("", "abt")}
    live: list = []

    def enter(capture):
        capture.__enter__()
        live.append(capture)
        return capture

    def leave(capture) -> None:
        live.remove(capture)
        capture.__exit__(None, None, None)

    yield enter, leave
    for capture in list(live):
        leave(capture)
    os.environ.pop(env, None)
    for name, level in levels.items():
        logging.getLogger(name or None).setLevel(level)


@pytest.mark.parametrize("abt_logger_only", [False, True])
def test_cli_file_log_capture_overlapping_runs_restore_global_state(
    tmp_path: Path, overlapping_captures, abt_logger_only: bool
) -> None:
    """Overlapping captures (``abt watch`` dispatches) must not leave the env marker or log level behind."""
    import logging
    import os

    enter, leave = overlapping_captures
    env = "ABT_CLI_LOG_HANDLER_ACTIVE"
    logger = logging.getLogger("abt" if abt_logger_only else None)
    logger.setLevel(logging.WARNING)
    first = enter(cli_file_log_capture(tmp_path / "a", abt_logger_only=abt_logger_only))
    second = enter(cli_file_log_capture(tmp_path / "b", abt_logger_only=abt_logger_only))

    leave(first)
    assert os.environ.get(env) == "1"  # one capture is still running
    leave(second)

    assert env not in os.environ
    assert logger.level == logging.WARNING


def test_cli_file_log_capture_inner_runs_restore_level_under_an_outer_service_capture(
    tmp_path: Path, overlapping_captures
) -> None:
    """``abt watch`` holds one root capture for its whole life; per-dispatch ``abt`` captures overlap inside it."""
    import logging
    import os

    enter, leave = overlapping_captures
    env = "ABT_CLI_LOG_HANDLER_ACTIVE"
    abt_logger = logging.getLogger("abt")
    abt_logger.setLevel(logging.WARNING)
    outer = enter(cli_file_log_capture(tmp_path / "service"))
    first = enter(cli_file_log_capture(tmp_path / "a", abt_logger_only=True))
    second = enter(cli_file_log_capture(tmp_path / "b", abt_logger_only=True))

    leave(first)
    leave(second)

    assert abt_logger.level == logging.WARNING  # restored although the service capture is still live
    assert os.environ.get(env) == "1"
    leave(outer)
    assert env not in os.environ


@pytest.mark.parametrize("inner_exits_first", [True, False])
def test_cli_file_log_capture_nested_captures_keep_the_most_verbose_level_requested(
    tmp_path: Path, overlapping_captures, inner_exits_first: bool
) -> None:
    import logging

    enter, leave = overlapping_captures
    abt_logger = logging.getLogger("abt")
    abt_logger.setLevel(logging.WARNING)
    outer = enter(cli_file_log_capture(tmp_path / "outer", abt_logger_only=True, debug=True))
    inner = enter(cli_file_log_capture(tmp_path / "inner", abt_logger_only=True, debug=False))

    first, second = (inner, outer) if inner_exits_first else (outer, inner)
    leave(first)
    # the capture still live decides: the debug one keeps DEBUG, the info one falls back to INFO
    assert abt_logger.level == (logging.DEBUG if inner_exits_first else logging.INFO)
    leave(second)

    assert abt_logger.level == logging.WARNING


def test_configure_cli_logging_keeps_info_off_console(tmp_path: Path, capsys) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture, configure_cli_logging

    configure_cli_logging(debug=False, final_response=False)
    with cli_file_log_capture(tmp_path):
        quiet_logger = logging.getLogger("abt.test.console_quiet")
        quiet_logger.info("should-not-print-info-on-console")
        quiet_logger.warning("should-not-print-warn-on-console")

    captured = capsys.readouterr()
    assert "should-not-print-info-on-console" not in captured.out
    assert "should-not-print-info-on-console" not in captured.err
    assert "should-not-print-warn-on-console" not in captured.out
    assert "should-not-print-warn-on-console" not in captured.err
    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "should-not-print-info-on-console" in log_text
    assert "should-not-print-warn-on-console" in log_text


def test_cli_file_log_capture_writes_info_when_root_is_warning(tmp_path: Path) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture

    root = logging.getLogger()
    prev_root_level = root.level
    root.setLevel(logging.WARNING)
    try:
        with cli_file_log_capture(tmp_path, debug=False):
            logging.getLogger("abt.test.file_capture").info("root-warning-info-line")
            logging.getLogger("abt.test.file_capture").debug("root-warning-debug-line")
    finally:
        root.setLevel(prev_root_level)

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "root-warning-info-line" in log_text
    assert "root-warning-debug-line" not in log_text
    assert root.level == prev_root_level


def test_cli_file_log_capture_abt_logger_only_when_root_is_warning(tmp_path: Path) -> None:
    import logging

    from abt.infra.cli_logging import cli_file_log_capture

    root = logging.getLogger()
    prev_root_level = root.level
    root.setLevel(logging.WARNING)
    try:
        with cli_file_log_capture(tmp_path, abt_logger_only=True, debug=False):
            logging.getLogger("abt.test.embedded").info("embedded-info-line")
            logging.getLogger("abt.test.embedded").debug("embedded-debug-line")
    finally:
        root.setLevel(prev_root_level)

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "embedded-info-line" in log_text
    assert "embedded-debug-line" not in log_text
    assert logging.getLogger("abt").level == logging.NOTSET


def test_resolve_workspace_base_defaults_to_project_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.cli._logging import _resolve_workspace_base

    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    assert _resolve_workspace_base(str(tmp_path), None) == tmp_path.resolve()


def test_compile_cli_file_log_capture_uses_resolved_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    ws = tmp_path / "custom_workspace"
    ws.mkdir()
    prj = tmp_path / "project"
    prj.mkdir()
    (prj / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(ws))
    with patch("sys.argv", ["abt", "compile", "--project-root", str(prj)]):
        with patch("abt.cli.compile.prepare_cli_logging"):
            with patch("abt.cli.compile._compile_command", return_value=0):
                with patch("abt.cli.compile._cli_file_log_capture") as mock_cap:
                    mock_cap.return_value = nullcontext()
                    with pytest.raises(SystemExit):
                        main()
    mock_cap.assert_called_once()
    assert mock_cap.call_args[0][0] == ws.resolve()


def test_main_docs_no_subcommand_exits_1() -> None:
    with patch("sys.argv", ["abt", "docs"]):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 1


def test_main_docs_generate_calls_docs_generate(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "docs", "generate", "--project-root", str(tmp_path)]):
        with patch("abt.cli.docs._docs_generate", return_value=0) as mock_gen:
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    mock_gen.assert_called_once()


def test_main_docs_serve_calls_docs_serve(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "docs", "serve", "--project-root", str(tmp_path), "--port", "9000"]):
        with patch("abt.cli.docs._docs_serve", return_value=0) as mock_serve:
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    mock_serve.assert_called_once_with(
        str(tmp_path),
        9000,
        host="127.0.0.1",
        target=None,
        profiles_dir=None,
    )


def test_main_compile_calls_compile_command(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "compile", "--project-root", str(tmp_path), "--target", "prod"]):
        with patch("abt.cli.compile._compile_command", return_value=0) as mock_compile:
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 0
    mock_compile.assert_called_once()
    call_kwargs = mock_compile.call_args.kwargs
    assert call_kwargs["target"] == "prod"
    assert call_kwargs["stateless"] is False


def test_main_compile_passes_no_manifest_flag(tmp_path: Path) -> None:
    with patch("sys.argv", ["abt", "compile", "--project-root", str(tmp_path), "--no-manifest"]):
        with patch("abt.cli.compile._compile_command", return_value=0) as mock_compile:
            with pytest.raises(SystemExit):
                main()
    assert mock_compile.call_args is not None
    assert mock_compile.call_args.kwargs["no_manifest"] is True


def _fake_run_result(**overrides) -> SimpleNamespace:
    """RunResult-ish object accepted by ``emit_cli_agent_run_outcome`` (exit 0)."""
    base: dict = {"ok": True, "error": None, "text": "", "footnote": None, "workspace_run_id": None}
    base.update(overrides)
    return SimpleNamespace(**base)


def _run_main_with_shim_mock(argv):
    """Run main() with the ``abt run`` runner shim mocked; capture forwarded kwargs."""
    captured: list[tuple[str, dict]] = []

    def _fake_invoke(command, *, project_root, manifest=None, **kwargs):
        captured.append((command, dict(kwargs, project_root=project_root, manifest=manifest)))
        return AbtRunnerResult(success=True, result=_fake_run_result())

    with patch("sys.argv", argv):
        with patch("abt.cli.run.invoke_runner_for_cli", _fake_invoke):
            with pytest.raises(SystemExit) as exc_info:
                main()
    return exc_info.value.code, captured


def test_main_run_subcommand_passes_args() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "-p", "do something", "--target", "prod"],
    )
    assert code == 0
    command, kwargs = captured[0]
    assert command == "run"
    assert kwargs["select"] == "my_agent"
    assert kwargs["prompt"] == "do something"
    assert kwargs["target"] == "prod"


def test_main_run_without_prompt_requires_user_text(tmp_path: Path) -> None:
    """Missing -p/--prompt is a usage error (exit 2) for an agent with no own prompts:/sources:.

    (An agent that *does* declare its own ``prompts:``/
    ``sources:`` composes a default turn instead — see ``test_selector.py``/own-turn coverage.)
    """
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir()
    (agents_dir / "my_agent.md").write_text(
        "---\ndescription: no sources or prompts of its own\n---\n\nDo the task.\n",
        encoding="utf-8",
    )
    with patch("sys.argv", ["abt", "run", "-s", "my_agent", "--project-root", str(tmp_path)]):
        with patch("abt.commands.run.run_project", new_callable=AsyncMock) as mock_run:
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 2
    mock_run.assert_not_called()


def test_main_run_agent_with_extra_argument_errors(capsys) -> None:
    """A second positional token is rejected — one AGENT argument, task text goes in -p/--prompt."""
    argv = ["abt", "run", "-s", "github-investigator", "what was the last PR merged?"]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "unexpected" in err.lower() or "no such option" in err.lower() or "invalid" in err.lower()


def test_main_run_bare_name_forwards_select() -> None:
    """A bare name is forwarded as-is and always runs its
    full upstream delegation closure."""
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "-p", "do something"],
    )
    assert code == 0
    assert captured[0][1]["select"] == "my_agent"
    assert "only" not in captured[0][1]


def test_main_run_selector_resolves_single_agent() -> None:
    """A bare name always wires the agent's full upstream closure — there is no
    sigil grammar or isolation mode on ``abt run``."""
    root = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
    captured: list[SelectedAgent] = []

    async def _fake_run_invocation(sel: SelectedAgent, prompt, context_file, project_root, **kwargs):
        del prompt, context_file, project_root, kwargs
        captured.append(sel)
        return _fake_run_result()

    argv = ["abt", "run", "-s", "stg-with-source", "-p", "ping", "--project-root", str(root)]
    with patch("sys.argv", argv):
        with patch("abt.runner.core.run_project_invocation", _fake_run_invocation):
            with pytest.raises(SystemExit) as exc_info:
                main()

    assert exc_info.value.code == 0
    assert captured == [SelectedAgent("stg-with-source")]


_TYPE_SMOKE_ROOT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"


@pytest.mark.skipif(not _TYPE_SMOKE_ROOT.is_dir(), reason="tests/fixtures/stress_project missing")
def test_main_run_type_smoke_rejects_guardrail_cli_flag() -> None:
    argv = [
        "abt",
        "run",
        "-s",
        "model-leaf",
        "-p",
        "ping",
        "--project-root",
        str(_TYPE_SMOKE_ROOT),
        "--graceful-timeout",
        "9.5",
    ]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code != 0


@pytest.mark.skipif(not _TYPE_SMOKE_ROOT.is_dir(), reason="tests/fixtures/stress_project missing")
def test_main_run_type_smoke_rejects_max_total_tokens_cli_flag() -> None:
    argv = [
        "abt",
        "run",
        "-s",
        "model-leaf",
        "-p",
        "ping",
        "--project-root",
        str(_TYPE_SMOKE_ROOT),
        "--max-total-tokens",
        "5000",
    ]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code != 0


def test_main_run_rejects_max_turns_cli_flag() -> None:
    argv = [
        "abt",
        "run",
        "-s",
        "model-leaf",
        "-p",
        "ping",
        "--project-root",
        str(_TYPE_SMOKE_ROOT),
        "--max-turns",
        "12",
    ]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit):
            main()


@pytest.mark.skipif(not _TYPE_SMOKE_ROOT.is_dir(), reason="tests/fixtures/stress_project missing")
def test_main_compile_type_smoke_exits_zero() -> None:
    argv = ["abt", "compile", "--project-root", str(_TYPE_SMOKE_ROOT)]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 0


@pytest.mark.skipif(not _TYPE_SMOKE_ROOT.is_dir(), reason="tests/fixtures/stress_project missing")
def test_main_doctor_type_smoke_agent_exits_zero() -> None:
    argv = [
        "abt",
        "doctor",
        "-s",
        "e2e-slack-investigator",
        "--project-root",
        str(_TYPE_SMOKE_ROOT),
        "--final-response",
    ]
    with patch("sys.argv", argv):
        with pytest.raises(SystemExit) as exc_info:
            main()
    assert exc_info.value.code == 0


def test_main_dispatch_unknown_workflow_exits_1(tmp_path: Path, capsys) -> None:
    """Workflow passed to abt dispatch must exist on the manifest."""
    (tmp_path / "abt.yaml").write_text("", encoding="utf-8")
    m = _stub_manifest(["agent"])
    with patch("sys.argv", ["abt", "dispatch", "-s", "no_such_wf", "--project-root", str(tmp_path)]):
        with patch("abt.artifacts.compile_manifest", return_value=m):
            with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
                with patch("abt.artifacts.write_manifest"):
                    with pytest.raises(SystemExit) as exc_info:
                        main()
    assert exc_info.value.code == 1
    assert "unknown workflow" in capsys.readouterr().err.lower()


def test_main_run_compile_error_is_reported(capsys, monkeypatch: pytest.MonkeyPatch) -> None:
    # Force a real compile: this test runs at the repo root, and a stale
    # partial-parse cache hit there would skip the patched compile_manifest.
    monkeypatch.setenv("ABT_PARTIAL_PARSE", "0")
    with patch("sys.argv", ["abt", "run", "-s", "agent", "-p", "hello"]):
        with patch("abt.artifacts.compile_manifest", side_effect=ValueError("boom")):
            with pytest.raises(SystemExit) as exc_info:
                main()
    assert exc_info.value.code == 1
    assert "boom" in capsys.readouterr().err


def test_main_run_selector_error_is_reported(capsys) -> None:
    m = _stub_manifest()
    with patch("sys.argv", ["abt", "run", "-s", "bad_selector", "-p", "hello"]):
        with patch("abt.artifacts.compile_manifest", return_value=m):
            with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
                with patch("abt.artifacts.write_manifest"):
                    with patch("abt.runner.preparation.resolve_selection", side_effect=ValueError("boom")):
                        with pytest.raises(SystemExit) as exc_info:
                            main()
    assert exc_info.value.code == 1
    assert "boom" in capsys.readouterr().err


def test_main_run_runtime_error_is_reported(capsys) -> None:
    m = _stub_manifest(["agent"])

    async def _failing_run_invocation(*args, **kwargs):
        del args, kwargs
        raise ValueError("bad runtime config")

    with patch("sys.argv", ["abt", "run", "-s", "agent", "-p", "hello"]):
        with patch("abt.artifacts.compile_manifest", return_value=m):
            with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
                with patch("abt.artifacts.write_manifest"):
                    with patch(
                        "abt.runner.preparation.resolve_selection",
                        return_value=SelectedAgent("agent"),
                    ):
                        with patch("abt.runner.core.run_project_invocation", _failing_run_invocation):
                            with pytest.raises(SystemExit) as exc_info:
                                main()
    assert exc_info.value.code == 1
    assert "bad runtime config" in capsys.readouterr().err


def test_run_command_passes_workspace_override(tmp_path: Path) -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"run_results_dir": kwargs.get("run_results_dir"), "name": name, "prompt": prompt})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("agent"), "q", workspace=str(tmp_path / "custom_ws"))
    assert calls[0]["run_results_dir"] == (tmp_path / "custom_ws" / "target" / "run_results").resolve()


def test_run_command_no_workspace_passes_none() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"run_results_dir": kwargs.get("run_results_dir")})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("a"), "q")
    assert calls[0]["run_results_dir"] is None


def test_run_command_default_shows_llm_terminal_output() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"output_sink": kwargs.get("output_sink")})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("a"), "q")
    sink = calls[0]["output_sink"]
    assert getattr(sink, "_stream_llm_output", None) is True


def test_run_command_show_llm_output_opt_in() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"output_sink": kwargs.get("output_sink")})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("a"), "q", show_llm_output=True)
    sink = calls[0]["output_sink"]
    assert getattr(sink, "_stream_llm_output", None) is True


def test_run_command_final_response_forces_hidden_llm_terminal_output() -> None:
    fake_result = SimpleNamespace(ok=True, footnote="", error="")
    calls: list[dict] = []

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            calls.append({"output_sink": kwargs.get("output_sink")})
            return fake_result

    with patch("abt.commands.run.AgentBuildTool", _FakeFactory):
        _invoke_run(_sel("a"), "q", final_response=True)
    sink = calls[0]["output_sink"]
    assert getattr(sink, "_stream_llm_output", None) is False


def test_main_run_subcommand_passes_workspace_arg() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "--workspace", "/tmp/custom", "-p", "do something"],
    )
    assert code == 0
    assert captured[0][1]["workspace"] == "/tmp/custom"


def test_main_run_subcommand_passes_final_response_flag() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "-fr", "-p", "do something"],
    )
    assert code == 0
    assert captured[0][1]["final_response"] is True


def test_main_run_subcommand_passes_final_response_flag_after_command() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "--final-response", "-p", "do something"],
    )
    assert code == 0
    assert captured[0][1]["final_response"] is True


def test_main_run_subcommand_passes_show_llm_output_flag() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "--show-llm-output", "-p", "do something"],
    )
    assert code == 0
    assert captured[0][1]["show_llm_output"] is True


def test_main_run_subcommand_accepts_debug_after_command() -> None:
    code, captured = _run_main_with_shim_mock(
        ["abt", "run", "-s", "my_agent", "--debug", "-p", "do something"],
    )
    assert code == 0
    # debug is consumed at CLI layer (logging config), but command must parse successfully.
    assert captured[0][1]["select"] == "my_agent"


def test_main_run_workspace_overrides_manifest_output_path() -> None:
    m = _stub_manifest(["my_agent"])

    async def _fake_run_invocation(sel: SelectedAgent, prompt, context_file, project_root, **kwargs):
        del sel, prompt, context_file, project_root, kwargs
        return _fake_run_result()

    with patch("sys.argv", ["abt", "run", "-s", "my_agent", "--workspace", "/tmp/custom", "-p", "hello"]):
        with patch("abt.artifacts.compile_manifest", return_value=m):
            with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
                with patch("abt.artifacts.write_manifest") as write_manifest_mock:
                    with patch(
                        "abt.runner.preparation.resolve_selection",
                        return_value=SelectedAgent("my_agent"),
                    ):
                        with patch("abt.runner.core.run_project_invocation", _fake_run_invocation):
                            with pytest.raises(SystemExit) as exc_info:
                                main()

    assert exc_info.value.code == 0
    assert write_manifest_mock.call_args is not None
    assert write_manifest_mock.call_args.args[1] == Path("/tmp/custom").resolve() / "target" / "manifest.json"


def test_main_run_manifest_flag_skips_bootstrap(tmp_path: Path) -> None:
    """abt run --manifest <path> bypasses bootstrap and loads the manifest from the given file."""
    from click.testing import CliRunner

    from abt.cli import _cli

    m = _stub_manifest(["my_agent"])
    mf = tmp_path / "manifest.json"
    mf.write_text(m.model_dump_json(), encoding="utf-8")
    captured: list[tuple] = []

    def _fake_invoke(command, *, project_root, manifest=None, **kw):
        captured.append((manifest, kw.get("prompt")))
        return AbtRunnerResult(success=True, result=_fake_run_result())

    runner = CliRunner()
    with patch("abt.cli.run.invoke_runner_for_cli", _fake_invoke):
        with patch("abt.cli.run.prepare_cli_logging"):
            result = runner.invoke(
                _cli,
                [
                    "run",
                    "--manifest",
                    str(mf),
                    "-s",
                    "my_agent",
                    "-p",
                    "hello from manifest",
                    "--project-root",
                    str(tmp_path),
                ],
                catch_exceptions=False,
            )
    assert result.exit_code == 0, result.output
    loaded_manifest, prompt = captured[0]
    assert prompt == "hello from manifest"
    # The manifest loaded from --manifest is handed to the runner (bootstrap bypassed).
    assert loaded_manifest is not None
    assert "my_agent" in loaded_manifest.agents


def test_main_run_manifest_flag_forwards_cli_vars_to_loader(tmp_path: Path) -> None:
    """``abt run --manifest … --vars '{…}'`` must pass parsed CLI vars into ``load_manifest_file``.

    Regression: the ``--manifest`` path was silently dropping ``--vars``, so
    source/retriever templating fell back to ``abt.yaml`` only and diverged
    from the bootstrap path.
    """
    from click.testing import CliRunner

    from abt.cli import _cli

    m = _stub_manifest(["my_agent"])
    mf = tmp_path / "manifest.json"
    mf.write_text(m.model_dump_json(), encoding="utf-8")

    seen: dict[str, object] = {}

    def _fake_loader(manifest_file, project_root, *, target, profiles_dir, cli_vars=None):
        seen["cli_vars"] = cli_vars
        return m, Path(project_root).resolve(), cli_vars or {}, None

    def _fake_invoke(command, *, project_root, manifest=None, **kw):
        return AbtRunnerResult(success=True, result=_fake_run_result())

    runner = CliRunner()
    with (
        patch("abt.commands.manifest_file.load_manifest_file", _fake_loader),
        patch("abt.cli.run.invoke_runner_for_cli", _fake_invoke),
        patch("abt.cli.run.prepare_cli_logging"),
    ):
        result = runner.invoke(
            _cli,
            [
                "run",
                "--manifest",
                str(mf),
                "-s",
                "my_agent",
                "-p",
                "hi",
                "--project-root",
                str(tmp_path),
                "--vars",
                '{"shared": "from_cli", "only_cli": "c"}',
            ],
            catch_exceptions=False,
        )

    assert result.exit_code == 0, result.output
    assert seen.get("cli_vars") == {"shared": "from_cli", "only_cli": "c"}, (
        f"abt run must forward parsed --vars into load_manifest_file; got {seen!r}"
    )


def test_main_run_manifest_flag_missing_file_exits_nonzero(tmp_path: Path) -> None:
    """abt run --manifest <non-existent> raises AbtError."""
    from click.testing import CliRunner

    from abt.cli import _cli
    from abt.exceptions import AbtError

    runner = CliRunner()
    with pytest.raises(AbtError, match="not found"):
        runner.invoke(
            _cli,
            [
                "run",
                "--manifest",
                str(tmp_path / "no_such.json"),
                "-s",
                "my_agent",
                "-p",
                "ping",
            ],
            catch_exceptions=False,
        )


def test_file_capture_active_tracks_live_captures_per_log_file(tmp_path: Path, overlapping_captures) -> None:
    from abt.infra.cli_logging import file_capture_active

    enter, leave = overlapping_captures
    assert not file_capture_active(tmp_path / "a")

    first = enter(cli_file_log_capture(tmp_path / "a"))
    second = enter(cli_file_log_capture(tmp_path / "a", abt_logger_only=True))
    assert file_capture_active(tmp_path / "a")
    assert not file_capture_active(tmp_path / "b")

    leave(first)
    assert file_capture_active(tmp_path / "a")  # the other capture still writes it
    leave(second)
    assert not file_capture_active(tmp_path / "a")


def test_service_file_log_capture_does_not_reopen_a_log_an_enclosing_capture_owns(
    tmp_path: Path, overlapping_captures
) -> None:
    import logging

    from abt.infra.cli_logging import service_file_log_capture

    enter, leave = overlapping_captures
    outer = enter(cli_file_log_capture(tmp_path))
    logging.getLogger("abt.watch").warning("written-by-the-cli-service")
    before = list(logging.getLogger("abt").handlers), list(logging.getLogger().handlers)

    with service_file_log_capture(tmp_path):
        assert (list(logging.getLogger("abt").handlers), list(logging.getLogger().handlers)) == before
    leave(outer)

    assert "written-by-the-cli-service" in (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")


def test_service_file_log_capture_owns_the_log_when_no_capture_does(tmp_path: Path, overlapping_captures) -> None:
    """An SDK host calling ``WatchRunner(...).run()`` has no CLI wrapper, yet its dispatches still need abt.log."""
    import logging

    from abt.infra.cli_logging import file_capture_active, service_file_log_capture

    root_handlers = list(logging.getLogger().handlers)

    with service_file_log_capture(tmp_path):
        assert file_capture_active(tmp_path)
        logging.getLogger("abt.watch").warning("sdk-service-line")
        assert list(logging.getLogger().handlers) == root_handlers  # the host's root logger is left alone

    assert not file_capture_active(tmp_path)
    assert "sdk-service-line" in (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")


def test_join_file_capture_is_false_when_nothing_owns_the_log(tmp_path: Path) -> None:
    from abt.infra.cli_logging import join_file_capture

    with join_file_capture(tmp_path) as joined:
        assert joined is False


def test_a_joined_run_keeps_logging_after_the_owning_capture_ends(tmp_path: Path, overlapping_captures) -> None:
    """Overlapping runs share one ``abt.log``; whichever finishes first must not close it under the other."""
    import logging

    from abt.infra.cli_logging import file_capture_active, join_file_capture

    enter, leave = overlapping_captures
    owner = enter(cli_file_log_capture(tmp_path))

    with join_file_capture(tmp_path) as joined:
        assert joined is True
        leave(owner)
        assert file_capture_active(tmp_path)
        logging.getLogger("abt.probe").warning("after-the-owner-left")

    assert not file_capture_active(tmp_path)
    assert "after-the-owner-left" in (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")


def test_the_last_user_of_abt_log_restores_the_logger_state(tmp_path: Path, overlapping_captures) -> None:
    import logging

    from abt.infra.cli_logging import join_file_capture

    enter, leave = overlapping_captures
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    owner = enter(cli_file_log_capture(tmp_path))

    with join_file_capture(tmp_path):
        leave(owner)
        assert len(root.handlers) == len(handlers) + 1  # still attached for the joined run

    assert list(root.handlers) == handlers
    assert root.level == level


def test_sigterm_unwinds_like_ctrl_c() -> None:
    before = signal.getsignal(signal.SIGTERM)
    try:
        with patch("abt.cli._cli.main", return_value=0), pytest.raises(SystemExit):
            main()
        assert signal.getsignal(signal.SIGTERM) is signal.default_int_handler
    finally:
        signal.signal(signal.SIGTERM, before)
