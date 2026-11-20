"""Integration regressions for CLI final-response/debug and terminal streaming behavior."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from conftest import stub_manifest as _stub_manifest

from abt.cli import main
from abt.selector import SelectedAgent


def _patch_run_path(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    tmp_path: Path,
    *,
    emit_log: bool = False,
    emit_pre_log: bool = False,
):
    monkeypatch.delenv("ABT_CLI_LOG_HANDLER_ACTIVE", raising=False)
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "abt.yaml").write_text(
        "profile: stub\npaths:\n  agents: agents\n  prompts: prompts\n",
        encoding="utf-8",
    )
    profiles = {
        "stub": {
            "target": "dev",
            "outputs": {
                "dev": {
                    "type": "openai",
                    "model_id": "gpt-4o-mini",
                    "temperature": 0.0,
                    "credentials": {"openai": {"api_key": "sk-stub-cli-regression"}},
                }
            },
        }
    }
    (tmp_path / "profiles.yaml").write_text(yaml.safe_dump(profiles, sort_keys=False), encoding="utf-8")
    m = _stub_manifest(["my_agent"])

    class _FakeFactory:
        def __init__(self, **_kw):
            pass

        async def run_by_name(self, name, prompt, **kwargs):
            del name, prompt
            sink = kwargs["output_sink"]
            if emit_log:
                logging.getLogger("abt.runtime").info("FINAL_RESPONSE_REGRESSION_INFO")
            sink.append_supervisor_token("Paris")
            sink.stop_stream()
            return SimpleNamespace(ok=True, footnote="", error="", text="Paris")

    monkeypatch.setattr("sys.argv", [*argv, "--project-root", str(tmp_path)])

    def _compile_manifest(*_a, **_k):
        if emit_pre_log:
            logging.getLogger("abt.preflight").debug("PRE_RUN_DEBUG_MARKER")
        return m

    monkeypatch.setattr("abt.artifacts.compile_manifest", _compile_manifest)
    monkeypatch.setattr("abt.artifacts.enrich_manifest_for_docs", lambda mm, _r, **kw: mm)
    monkeypatch.setattr("abt.artifacts.write_manifest", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "abt.selector.select_from_manifest",
        lambda *_a, **_k: SelectedAgent("my_agent", 0),
    )
    monkeypatch.setattr("abt.commands.run.AgentBuildTool", _FakeFactory)


@pytest.mark.integration
def test_run_default_streams_llm_output(capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france"],
        tmp_path,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "Paris" in capsys.readouterr().out


@pytest.mark.integration
def test_run_final_response_prints_only_final_text(capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france", "--final-response"],
        tmp_path,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "Paris" in capsys.readouterr().out


@pytest.mark.integration
def test_run_debug_shows_info_logs(capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france", "--debug"],
        tmp_path,
        emit_log=True,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "FINAL_RESPONSE_REGRESSION_INFO" in capsys.readouterr().err


@pytest.mark.integration
def test_run_debug_after_command_shows_info_logs(capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france", "--debug"],
        tmp_path,
        emit_log=True,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "FINAL_RESPONSE_REGRESSION_INFO" in capsys.readouterr().err


@pytest.mark.integration
def test_run_final_response_overrides_debug_for_info_logs(
    capsys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france", "--debug", "--final-response"],
        tmp_path,
        emit_log=True,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    assert "FINAL_RESPONSE_REGRESSION_INFO" not in capsys.readouterr().err


@pytest.mark.integration
def test_run_debug_writes_pre_run_debug_logs_to_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_run_path(
        monkeypatch,
        ["abt", "run", "-s", "my_agent", "-p", "capital of france", "--debug"],
        tmp_path,
        emit_pre_log=True,
    )
    with pytest.raises(SystemExit) as exc_info:
        main()
    assert exc_info.value.code == 0
    log_content = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "PRE_RUN_DEBUG_MARKER" in log_content
