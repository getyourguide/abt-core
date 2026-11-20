"""Unit tests for :mod:`abt.runner` (AbtRunner Python SDK)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.core.orchestrator import RunResult
from abt.runner import (
    AbtRunner,
    AbtRunnerResult,
    parse_runner_cli_args,
)
from abt.runner.preparation import _DispatchPrep

pytestmark = pytest.mark.usefixtures("abt_project_dirs")


def _write_minimal_profiles_and_abt(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir(parents=True, exist_ok=True)
    (tmp_path / "abt.yaml").write_text("profile: default\n")
    (tmp_path / "profiles.yaml").write_text(
        "default:\n"
        "  target: dev\n"
        "  outputs:\n"
        "    dev:\n"
        "      type: bedrock\n"
        "      model_id: eu.anthropic.claude-sonnet-4-20250514-v1:0\n"
        "      region: eu-central-1\n"
    )


def _minimal_manifest(agent_names: tuple[str, ...] = ("a",)) -> WritableManifest:
    agents = {}
    parent_map: dict[str, list[str]] = {}
    child_map: dict[str, list[str]] = {}
    for name in agent_names:
        agents[name] = AgentResource(
            unique_id=f"agent.p.{name}",
            name=name,
            description="d",
            source_path=f"agents/{name}.md",
            system_prompt="You are helpful.",
        )
        parent_map[name] = []
        child_map[name] = []
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name="p",
        ),
        agents=agents,
        parent_map=parent_map,
        child_map=child_map,
        skills=[],
        mcps=[],
    )


def test_abt_runner_result_success() -> None:
    m = _minimal_manifest()
    r = AbtRunnerResult(success=True, result=m, exception=None)
    assert r.success is True
    assert r.result is m
    assert r.exception is None


def test_abt_runner_result_failure_no_exception() -> None:
    r = AbtRunnerResult(success=False, result=None, exception=None)
    assert r.success is False
    assert r.result is None


def test_abt_runner_result_with_exception() -> None:
    exc = ValueError("boom")
    r = AbtRunnerResult(success=False, result=None, exception=exc)
    assert r.exception is exc


def test_parse_compile_no_args() -> None:
    o = parse_runner_cli_args(["compile"], {})
    assert o.command == "compile"
    assert o.project_root == "."


def test_parse_project_root_long(tmp_path) -> None:
    o = parse_runner_cli_args(["compile", "--project-root", str(tmp_path)], {})
    assert o.project_root == str(tmp_path)


def test_parse_run_select_prompt() -> None:
    o = parse_runner_cli_args(["run", "-s", "my_agent", "-p", "hello"], {})
    assert o.command == "run"
    assert o.select == "my_agent"
    assert o.prompt == "hello"


def test_parse_run_long_flags() -> None:
    o = parse_runner_cli_args(["run", "--select", "x", "--prompt", "y"], {})
    assert o.select == "x"
    assert o.prompt == "y"


def test_parse_test_rejects_select_with_only_agent() -> None:
    with pytest.raises(ValueError, match="Cannot use both"):
        parse_runner_cli_args(["test", "-s", "x", "--only-agent", "wf"], {})


def test_parse_run_and_dispatch_accept_long_select_flag() -> None:
    assert parse_runner_cli_args(["run", "--select", "agent_a"], {}).select == "agent_a"
    assert parse_runner_cli_args(["dispatch", "--select", "flow_b"], {}).select == "flow_b"


def test_parse_run_requires_select() -> None:
    with pytest.raises(ValueError, match="run requires -s/--select"):
        parse_runner_cli_args(["run"], {})


def test_parse_run_rejects_only_agent_flag() -> None:
    """``--only-agent`` only exists on ``test`` — ``run`` has no such selector."""
    with pytest.raises(ValueError, match="only supported for 'test'"):
        parse_runner_cli_args(["run", "-s", "x", "--only-agent", "wf", "-p", "hi"], {})


def test_parse_compile_with_select_flag() -> None:
    o = parse_runner_cli_args(["compile", "-s", "x"], {})
    assert o.select == "x"


def test_unknown_invoke_kwargs_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown AbtRunner.invoke kwargs"):
        parse_runner_cli_args(["run", "-s", "a", "-p", "x"], {"not_a_valid_kwarg": "x"})


def test_kwargs_override_select() -> None:
    o = parse_runner_cli_args(["run", "-s", "old"], {"select": "new"})
    assert o.select == "new"


def test_parse_vars_string() -> None:
    o = parse_runner_cli_args(["compile", "--vars", "{a: 1}"], {})
    assert o.vars_raw == "{a: 1}"


def test_kwargs_vars_dict() -> None:
    o = parse_runner_cli_args(["compile"], {"vars": {"k": "v"}})
    assert o.cli_vars == {"k": "v"}
    assert o.vars_raw is None


def test_parse_runner_profile_kwarg_dict() -> None:
    o = parse_runner_cli_args(
        ["compile"],
        {"profile": {"type": "openai", "model_id": "m"}},
    )
    assert o.profile == {"type": "openai", "model_id": "m"}


def test_parse_runner_profile_kwarg_profile_target() -> None:
    from abt.profiles import ProfileTarget

    pt = ProfileTarget(type="openai", model_id="x", region="", temperature=0.0, max_tokens=1)
    o = parse_runner_cli_args(["compile"], {"profile": pt})
    assert o.profile is pt


def test_parse_runner_profile_kwarg_type_error() -> None:
    with pytest.raises(TypeError, match="profile"):
        parse_runner_cli_args(["compile"], {"profile": "not-a-dict"})


def test_abt_runner_constructor_profile_type_error() -> None:
    with pytest.raises(TypeError, match="AbtRunner keyword 'profile'"):
        AbtRunner(project_root=".", profile="not-a-dict")  # type: ignore[arg-type]


def test_abt_runner_load_dot_env_true_loads_from_project_root() -> None:
    with patch("abt.runner.core._load_dot_env") as mock_load:
        AbtRunner(project_root="/tmp/some-project", load_dot_env=True)
    mock_load.assert_called_once_with("/tmp/some-project")


def test_abt_runner_load_dot_env_false_by_default() -> None:
    with patch("abt.runner.core._load_dot_env") as mock_load:
        AbtRunner(project_root="/tmp/some-project")
    mock_load.assert_not_called()


def test_abt_runner_default_profile_applied() -> None:
    runner = AbtRunner(
        project_root=".",
        profile={"type": "openai", "model_id": "default-m", "max_tokens": 9_000},
    )
    o = parse_runner_cli_args(["compile"], {})
    runner._apply_defaults(o)
    assert o.profile == {"type": "openai", "model_id": "default-m", "max_tokens": 9_000}


def test_abt_runner_kwarg_profile_overrides_constructor_default() -> None:
    runner = AbtRunner(
        project_root=".",
        profile={"type": "openai", "model_id": "from-init", "max_tokens": 9_000},
    )
    o = parse_runner_cli_args(
        ["compile"],
        {"profile": {"type": "openai", "model_id": "from-kw", "max_tokens": 8_000}},
    )
    runner._apply_defaults(o)
    assert o.profile["model_id"] == "from-kw"


def test_parse_fail_fast_test() -> None:
    o = parse_runner_cli_args(["test", "-s", "a", "--fail-fast"], {})
    assert o.fail_fast is True


def test_parse_list_tags() -> None:
    o = parse_runner_cli_args(["list", "--tags"], {})
    assert o.by_tags is True


def test_parse_no_manifest_compile() -> None:
    o = parse_runner_cli_args(["compile", "--no-manifest"], {})
    assert o.no_manifest is True


def test_parse_doctor() -> None:
    o = parse_runner_cli_args(["doctor"], {})
    assert o.command == "doctor"
    assert o.deep is False


def test_parse_doctor_deep_flag() -> None:
    o = parse_runner_cli_args(["doctor", "--deep"], {})
    assert o.command == "doctor"
    assert o.deep is True


def test_parse_doctor_deep_kwarg() -> None:
    o = parse_runner_cli_args(["doctor"], {"deep": True})
    assert o.deep is True


def test_parse_rejects_deep_for_compile() -> None:
    with pytest.raises(ValueError, match="--deep"):
        parse_runner_cli_args(["compile", "--deep"], {})


def test_parse_doctor_tag() -> None:
    o = parse_runner_cli_args(["doctor", "--tag", "infra"], {})
    assert o.filter_tag == "infra"


def test_parse_list_filter_agent_kwarg() -> None:
    o = parse_runner_cli_args(["list"], {"filter_agent": "demo"})
    assert o.filter_agent == "demo"


def test_parse_rejects_tag_for_compile() -> None:
    with pytest.raises(ValueError, match="--tag"):
        parse_runner_cli_args(["compile", "--tag", "x"], {})


def test_parse_rejects_agent_filter_for_run() -> None:
    with pytest.raises(ValueError, match="--agent"):
        parse_runner_cli_args(["run", "-s", "x", "--agent", "demo"], {})


def test_parse_rejects_tags_for_run() -> None:
    with pytest.raises(ValueError, match="--tags"):
        parse_runner_cli_args(["run", "-s", "x", "--tags"], {})


def test_parse_rejects_fail_fast_for_compile() -> None:
    with pytest.raises(ValueError, match="--fail-fast"):
        parse_runner_cli_args(["compile", "--fail-fast"], {})


def test_parse_rejects_workspace_for_list() -> None:
    with pytest.raises(ValueError, match="--workspace"):
        parse_runner_cli_args(["list", "--workspace", "/tmp/w"], {})


def test_parse_test_accepts_test_name() -> None:
    o = parse_runner_cli_args(["test", "-n", "case_one"], {})
    assert o.command == "test"
    assert o.test_name == "case_one"


def test_parse_test_rejects_only_agent_with_test_name() -> None:
    with pytest.raises(ValueError, match="Cannot use both"):
        parse_runner_cli_args(["test", "--only-agent", "demo", "-n", "x"], {})


def test_parse_compile_rejects_test_name() -> None:
    with pytest.raises(ValueError, match="--name"):
        parse_runner_cli_args(["compile", "-n", "x"], {})


def test_parse_empty_args_raises() -> None:
    with pytest.raises(ValueError, match="command"):
        parse_runner_cli_args([], {})


def test_parse_unknown_command_raises() -> None:
    with pytest.raises(ValueError, match="Unknown abt command"):
        parse_runner_cli_args(["nope"], {})


def test_parse_dispatch_select_and_prompt() -> None:
    o = parse_runner_cli_args(["dispatch", "-s", "mywf", "-p", "override first prompt"], {})
    assert o.command == "dispatch"
    assert o.select == "mywf"
    assert o.prompt == "override first prompt"


def test_parse_dispatch_extended_flags() -> None:
    o = parse_runner_cli_args(
        [
            "dispatch",
            "-s",
            "wf",
            "--skip-sources",
            "--skip-exposures",
            "--skip-transformers",
            "--mock-sources",
            '{slack_thread: "MOCK"}',
            "--expose",
            "slack:C1",
        ],
        {},
    )
    assert o.skip_sources is True
    assert o.skip_exposures is True
    assert o.skip_transformers is True
    assert o.mock_sources == {"slack_thread": "MOCK"}
    assert o.expose_raw == "slack:C1"


def test_parse_runner_rejects_guardrail_cli_args() -> None:
    with pytest.raises(ValueError, match="config-only"):
        parse_runner_cli_args(["dispatch", "-s", "wf", "--graceful-timeout", "4.5"], {})
    with pytest.raises(ValueError, match="config-only"):
        parse_runner_cli_args(["dispatch", "-s", "wf"], {"max_model_calls": 7})


def test_parse_runner_mock_sources_kwargs_win_over_raw() -> None:
    opts = parse_runner_cli_args(
        ["dispatch", "-s", "wf", "--mock-sources", '{from_cli: "raw"}'],
        {"mock_sources": {"from_kwargs": "kwargs"}},
    )
    assert opts.mock_sources == {"from_kwargs": "kwargs"}


def test_parse_dispatch_requires_workflow_selector() -> None:
    with pytest.raises(ValueError, match="dispatch requires"):
        parse_runner_cli_args(["dispatch"], {})


def test_parse_dispatch_rejects_only_agent_flag() -> None:
    with pytest.raises(ValueError, match="--only-agent is only supported"):
        parse_runner_cli_args(["dispatch", "-s", "w", "--only-agent", "other"], {})


@pytest.mark.asyncio
async def test_ainvoke_dispatch_success_mocked(tmp_path: Path) -> None:
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    prep = _DispatchPrep(
        root=tmp_path,
        manifest=m,
        merged_template_vars={},
        providers_dir=None,
        workflow_name="a",
        prompt_override=None,
        run_results_dir=tmp_path / "target" / "run_results",
    )
    fake = RunResult(ok=True, text="dispatched")
    with (
        patch("abt.runner.core._sync_prepare_dispatch", return_value=prep),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new_callable=AsyncMock,
            return_value=fake,
        ) as mock_wf,
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(["dispatch", "-s", "a"])
    assert res.success is True
    assert res.result is fake
    mock_wf.assert_awaited_once()
    assert mock_wf.await_args.args[0] == "a"
    assert mock_wf.await_args.kwargs["skip_sources"] is False
    assert mock_wf.await_args.kwargs["skip_exposures"] is False


@pytest.mark.asyncio
async def test_ainvoke_dispatch_forwards_runtime_options(tmp_path: Path) -> None:
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    prep = _DispatchPrep(
        root=tmp_path,
        manifest=m,
        merged_template_vars={},
        providers_dir=None,
        workflow_name="a",
        prompt_override=None,
        run_results_dir=tmp_path / "target" / "run_results",
    )
    fake = RunResult(ok=True, text="dispatched")
    with (
        patch("abt.runner.core._sync_prepare_dispatch", return_value=prep),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new_callable=AsyncMock,
            return_value=fake,
        ) as mock_wf,
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(
            [
                "dispatch",
                "-s",
                "a",
                "--skip-sources",
                "--skip-exposures",
                "--skip-transformers",
                "--mock-sources",
                '{x: "MOCKED"}',
                "--expose",
                "slack:C1",
            ],
        )
    assert res.success is True
    kwargs = mock_wf.await_args.kwargs
    assert kwargs["skip_sources"] is True
    assert kwargs["skip_exposures"] is True
    assert kwargs["skip_transformers"] is True
    assert kwargs["mock_sources"] == {"x": "MOCKED"}
    assert kwargs["expose_raw"] == "slack:C1"


@pytest.mark.asyncio
async def test_ainvoke_dispatch_forwards_checkpoint_flags(tmp_path: Path) -> None:
    """_cmd_dispatch must forward checkpoint_backend and checkpoint_ephemeral to run_manifest_workflow."""
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    prep = _DispatchPrep(
        root=tmp_path,
        manifest=m,
        merged_template_vars={},
        providers_dir=None,
        workflow_name="a",
        prompt_override=None,
        run_results_dir=tmp_path / "target" / "run_results",
    )
    fake = RunResult(ok=True, text="dispatched")
    with (
        patch("abt.runner.core._sync_prepare_dispatch", return_value=prep),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new_callable=AsyncMock,
            return_value=fake,
        ) as mock_wf,
    ):
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(
            ["dispatch", "-s", "a"],
            checkpoint_backend="memory",
            checkpoint_ephemeral=True,
        )
    assert res.success is True
    kwargs = mock_wf.await_args.kwargs
    assert kwargs.get("checkpoint_backend") == "memory"
    assert kwargs.get("checkpoint_ephemeral") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("flags", "expected"), [({}, False), ({"quiet": True}, True), ({"no_progress": True}, True)])
async def test_ainvoke_dispatch_forwards_no_progress(tmp_path: Path, flags: dict, expected: bool) -> None:
    """--quiet/--no-progress must reach the workflow's progress sink (else concurrent runs draw over each other)."""
    _write_minimal_profiles_and_abt(tmp_path)
    prep = _DispatchPrep(
        root=tmp_path,
        manifest=_minimal_manifest(("a",)),
        merged_template_vars={},
        providers_dir=None,
        workflow_name="a",
        prompt_override=None,
        run_results_dir=tmp_path / "target" / "run_results",
    )
    with (
        patch("abt.runner.core._sync_prepare_dispatch", return_value=prep),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new_callable=AsyncMock,
            return_value=RunResult(ok=True, text="dispatched"),
        ) as mock_wf,
    ):
        res = await AbtRunner(project_root=str(tmp_path)).ainvoke(["dispatch", "-s", "a"], **flags)
    assert res.success is True
    assert mock_wf.await_args.kwargs["no_progress"] is expected
    assert mock_wf.await_args.kwargs["output_sink"] is None  # the final answer prints to stdout


@pytest.mark.asyncio
async def test_ainvoke_unknown_command() -> None:
    r = await AbtRunner(project_root=".").ainvoke(["unknown_cmd"])
    assert r.success is False
    assert r.exception is not None


@pytest.mark.asyncio
async def test_ainvoke_compile_success_mocked(tmp_path: Path) -> None:
    m = _minimal_manifest()
    with patch("abt.runner.core.compile_project", return_value=m) as mock_compile:
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(["compile"])
    assert res.success is True
    assert res.result is m
    assert mock_compile.call_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_ainvoke_compile_failure_mocked(tmp_path: Path) -> None:
    with patch("abt.runner.core.compile_project", side_effect=ValueError("bad project")):
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(["compile"])
    assert res.success is False
    assert isinstance(res.exception, ValueError)


@pytest.mark.asyncio
async def test_ainvoke_list_success_mocked(tmp_path: Path) -> None:
    with patch("abt.runner.core.list_project", return_value=["hello", "zoo"]) as mock_list:
        runner = AbtRunner(project_root=str(tmp_path))
        res = await runner.ainvoke(["list"])
    assert res.success is True
    assert res.result == ["hello", "zoo"]
    assert mock_list.call_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_ainvoke_run_agent_requires_message_text(tmp_path: Path) -> None:
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    with patch("abt.artifacts.compile_manifest", return_value=m):
        with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
            with patch("abt.artifacts.write_manifest"):
                runner = AbtRunner(project_root=str(tmp_path))
                res = await runner.ainvoke(["run", "-s", "a"])
    assert res.success is False
    assert res.exception is not None
    assert "message" in str(res.exception).lower() or "prompt" in str(res.exception).lower()


@pytest.mark.asyncio
async def test_ainvoke_run_success_mocked(tmp_path: Path) -> None:
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    rr = RunResult(ok=True, text="done")
    with patch("abt.artifacts.compile_manifest", return_value=m):
        with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
            with patch("abt.artifacts.write_manifest"):
                with patch(
                    "abt.runner.core.run_project_invocation", new_callable=AsyncMock, return_value=rr
                ) as mock_run:
                    runner = AbtRunner(project_root=str(tmp_path))
                    res = await runner.ainvoke(["run", "-s", "a", "-p", "hi"])
    assert res.success is True
    assert res.result is rr
    assert mock_run.await_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_ainvoke_run_agent_failed_mocked(tmp_path: Path) -> None:
    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    rr = RunResult(ok=False, error="model blew up")
    with patch("abt.artifacts.compile_manifest", return_value=m):
        with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
            with patch("abt.artifacts.write_manifest"):
                with patch("abt.runner.core.run_project_invocation", new_callable=AsyncMock, return_value=rr):
                    runner = AbtRunner(project_root=str(tmp_path))
                    res = await runner.ainvoke(["run", "-s", "a", "-p", "hi"])
    assert res.success is False
    assert res.result is rr


@pytest.mark.asyncio
async def test_manifest_cache_skips_compile(tmp_path: Path) -> None:
    m = _minimal_manifest()
    with patch("abt.runner.core.compile_project") as mock_compile:
        runner = AbtRunner(project_root=str(tmp_path), manifest=m)
        res = await runner.ainvoke(["compile"])
    assert res.success is True
    assert res.result is m
    mock_compile.assert_not_called()


@pytest.mark.asyncio
async def test_selective_compile_does_not_overwrite_cached_full_manifest(tmp_path: Path) -> None:
    full = _minimal_manifest(("a", "b"))
    selective = _minimal_manifest(("a",))
    with patch("abt.runner.core.compile_project", return_value=selective) as mock_compile:
        runner = AbtRunner(project_root=str(tmp_path), manifest=full)
        sel = await runner.ainvoke(["compile", "-s", "a"])
        full_again = await runner.ainvoke(["compile"])
    assert sel.success is True
    assert sel.result is selective
    assert full_again.success is True
    assert full_again.result is full
    mock_compile.assert_called_once()


def test_invoke_sync_runs_async_path(tmp_path: Path) -> None:
    m = _minimal_manifest()
    with patch("abt.runner.core.compile_project", return_value=m):
        runner = AbtRunner(project_root=str(tmp_path))
        res = runner.invoke(["compile"])
    assert res.success is True
    assert res.result is m


def test_invoke_applies_default_target_and_merges_vars(tmp_path: Path) -> None:
    """Constructor ``target`` / ``vars`` apply when CLI omits them; CLI vars overlay defaults."""
    m = _minimal_manifest()
    with patch("abt.runner.core.compile_project") as mock_cp:
        mock_cp.return_value = m
        runner = AbtRunner(
            project_root=str(tmp_path),
            target="staging",
            vars={"base_k": "base_v"},
        )
        runner.invoke(["compile", "--vars", "{cli_k: 42}"])
    mock_cp.assert_called_once()
    kw = mock_cp.call_args.kwargs
    assert kw.get("target") == "staging"
    merged = kw.get("cli_vars") or {}
    assert merged.get("base_k") == "base_v"
    assert merged.get("cli_k") == 42


def test_invoke_raises_when_event_loop_running() -> None:
    async def _inner() -> None:
        runner = AbtRunner(project_root=".")
        with pytest.raises(RuntimeError, match="ainvoke"):
            runner.invoke(["compile"])

    asyncio.run(_inner())


@pytest.mark.asyncio
async def test_callbacks_invoked_on_compile(tmp_path: Path) -> None:
    m = _minimal_manifest()
    phases: list[str] = []

    def cb(phase: str, _data: object = None) -> None:
        phases.append(phase)

    with patch("abt.runner.core.compile_project", return_value=m):
        runner = AbtRunner(project_root=str(tmp_path), callbacks=[cb])
        await runner.ainvoke(["compile"])
    assert "before:compile" in phases
    assert "after:compile" in phases


@pytest.mark.asyncio
async def test_test_command_all_pass_mocked(tmp_path: Path) -> None:
    from abt.testing.models import AssertionResult, TestCaseResult

    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    results = [
        TestCaseResult(
            agent="a",
            test_name="t1",
            passed=True,
            assertions=[AssertionResult(type="says", passed=True, reason="ok")],
        )
    ]
    with patch("abt.artifacts.compile_manifest", return_value=m):
        with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
            with patch("abt.artifacts.write_manifest"):
                with patch("abt.runner.core.test_project", new_callable=AsyncMock, return_value=results) as mock_test:
                    runner = AbtRunner(project_root=str(tmp_path))
                    res = await runner.ainvoke(["test"])
    assert res.success is True
    assert res.result == results
    assert mock_test.await_args.kwargs["publish_profile_env"] is False


@pytest.mark.asyncio
async def test_ainvoke_test_fails_when_case_fails_mocked(tmp_path: Path) -> None:
    from abt.testing.models import AssertionResult, TestCaseResult

    _write_minimal_profiles_and_abt(tmp_path)
    m = _minimal_manifest(("a",))
    results = [
        TestCaseResult(
            agent="a",
            test_name="t1",
            passed=False,
            assertions=[AssertionResult(type="says", passed=False, reason="no")],
        )
    ]
    with patch("abt.artifacts.compile_manifest", return_value=m):
        with patch("abt.artifacts.enrich_manifest_for_docs", side_effect=lambda mm, r, **kw: mm):
            with patch("abt.artifacts.write_manifest"):
                with patch("abt.runner.core.test_project", new_callable=AsyncMock, return_value=results):
                    runner = AbtRunner(project_root=str(tmp_path))
                    res = await runner.ainvoke(["test"])
    assert res.success is False
    assert res.result == results


def test_no_progress_drops_workflow_progress_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """``--quiet``/``--no-progress`` reach the workflow's progress sink; the final answer still prints
    (it goes to stdout when no ``output_sink`` is passed, so the runner keeps passing ``None``)."""
    from abt.output import sink as sink_mod

    monkeypatch.setattr(sink_mod, "stderr_tty_for_rich_progress", lambda: True)
    default = sink_mod.create_default_run_output_sink(final_response=False, show_llm_output=False)
    quiet = sink_mod.create_default_run_output_sink(final_response=False, show_llm_output=False, no_progress=True)
    assert isinstance(default, sink_mod.RichProgressSink)
    assert isinstance(quiet, sink_mod.ConsoleOutputSink) and not quiet._stream_progress


# ---------------------------------------------------------------------------
# Logging: the runner owns console setup and the abt.log capture scope
# ---------------------------------------------------------------------------


@pytest.fixture
def _restore_root_logging():
    """``configure_cli_logging`` rewrites the process-global root logger; put it back."""
    import logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield root
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        root.addHandler(h)
    root.setLevel(level)


def _console_state(root) -> list[tuple[int, int]]:
    return [(id(h), h.level) for h in root.handlers]


@pytest.mark.parametrize(
    ("debug", "final_response"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_runner_file_capture_keeps_project_logger_warnings(
    tmp_path: Path, _restore_root_logging, debug: bool, final_response: bool
) -> None:
    """Loggers outside ``abt.*`` (project middlewares/tools) reach abt.log under the CLI's own console handler."""
    import logging

    from abt.infra.cli_logging import configure_cli_logging
    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import _runner_file_log_capture

    configure_cli_logging(debug=debug, final_response=final_response)
    opts = RunnerInvokeOptions(command="run", project_root=str(tmp_path), workspace=str(tmp_path))

    with _runner_file_log_capture(opts, debug=debug, configure_logging=True):
        logging.getLogger("middlewares.write_claim_guard").warning("project-warn-line")
        logging.getLogger("middlewares.write_claim_guard").info("project-info-line")
        logging.getLogger("abt.probe").debug("abt-debug-line")
        # Root capture sees every library; --debug must not persist their wire-level dumps (botocore
        # logs the signed request, session token included, at DEBUG).
        logging.getLogger("botocore.endpoint").debug("third-party-debug-line")

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "project-warn-line" in log_text
    assert "project-info-line" in log_text
    assert ("abt-debug-line" in log_text) is debug
    assert "third-party-debug-line" not in log_text


@pytest.mark.parametrize("host_handler", [True, False], ids=["host-root-handler", "configure_logging=False"])
def test_runner_file_capture_stays_on_abt_logger_when_host_owns_logging(
    tmp_path: Path, _restore_root_logging, host_handler: bool
) -> None:
    """An embedding host's root logger is not reconfigured: only ``abt.*`` is captured, no handler lands on root."""
    import logging

    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import _runner_file_log_capture

    root = _restore_root_logging
    for h in list(root.handlers):
        root.removeHandler(h)
    if host_handler:
        root.addHandler(logging.NullHandler())
    before = list(root.handlers)
    opts = RunnerInvokeOptions(command="run", project_root=str(tmp_path), workspace=str(tmp_path))

    with _runner_file_log_capture(opts, debug=False, configure_logging=host_handler):
        assert root.handlers == before
        logging.getLogger("abt.sdk.probe").warning("abt-warn-line")
        logging.getLogger("host_pkg.probe").warning("host-warn-line")

    log_text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "abt-warn-line" in log_text
    assert "host-warn-line" not in log_text


def test_runner_file_capture_leaves_abt_log_alone_while_another_capture_owns_it(
    tmp_path: Path, _restore_root_logging
) -> None:
    """A dispatch inside a service (or an overlapping run) must not reopen the ``abt.log`` another capture holds."""
    from abt.infra.cli_logging import cli_file_log_capture
    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import _runner_file_log_capture

    opts = RunnerInvokeOptions(command="run", project_root=str(tmp_path), workspace=str(tmp_path))
    log_file = tmp_path / "logs" / "abt.log"

    with cli_file_log_capture(tmp_path):
        logging.getLogger("abt.watch").warning("service-started")
        before = list(_restore_root_logging.handlers)
        with _runner_file_log_capture(opts, debug=False, configure_logging=True) as base:
            assert base == tmp_path
            assert _restore_root_logging.handlers == before
        logging.getLogger("abt.watch").warning("service-still-up")

    text = log_file.read_text(encoding="utf-8")
    assert "service-started" in text
    assert "service-still-up" in text


def test_runner_file_capture_opens_abt_log_when_nothing_owns_it(tmp_path: Path, _restore_root_logging) -> None:
    from abt.infra.cli_logging import file_capture_active
    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import _runner_file_log_capture

    opts = RunnerInvokeOptions(command="run", project_root=str(tmp_path), workspace=str(tmp_path))

    with _runner_file_log_capture(opts, debug=False, configure_logging=True):
        assert file_capture_active(tmp_path)
    assert not file_capture_active(tmp_path)


@pytest.mark.asyncio
async def test_ainvoke_keeps_watch_console_level(tmp_path: Path, _restore_root_logging) -> None:
    """``abt watch`` installs its console at INFO; a runner dispatch must not rebuild it down to ERROR."""
    import logging

    from abt.infra.cli_logging import configure_cli_logging

    _write_minimal_profiles_and_abt(tmp_path)
    configure_cli_logging(debug=False, final_response=False, console_level=logging.INFO)
    root = _restore_root_logging
    before = _console_state(root)
    assert [lvl for _, lvl in before] == [logging.INFO]

    with patch(
        "abt.runner.core._RunnerCommandDispatcher.adispatch",
        new_callable=AsyncMock,
        return_value=AbtRunnerResult(success=True, result=None),
    ):
        res = await AbtRunner(project_root=str(tmp_path)).ainvoke(["dispatch", "-s", "a"])

    assert res.success is True
    assert _console_state(root) == before  # same handler object, same level: nothing was rebuilt


@pytest.mark.asyncio
async def test_ainvoke_keeps_final_response_console_quiet_under_debug(tmp_path: Path, _restore_root_logging) -> None:
    """``--auto`` compiles via the runner with ``debug`` but not ``final_response``; that must not unmute the console."""
    import logging

    from abt.infra.cli_logging import configure_cli_logging

    _write_minimal_profiles_and_abt(tmp_path)
    configure_cli_logging(debug=True, final_response=True)
    root = _restore_root_logging
    before = _console_state(root)
    assert [lvl for _, lvl in before] == [logging.ERROR]

    with patch(
        "abt.runner.core._RunnerCommandDispatcher.adispatch",
        new_callable=AsyncMock,
        return_value=AbtRunnerResult(success=True, result=None),
    ):
        await AbtRunner(project_root=str(tmp_path)).ainvoke(["compile"], debug=True)

    assert _console_state(root) == before


@pytest.mark.asyncio
async def test_ainvoke_configures_console_when_nothing_is_configured(tmp_path: Path, _restore_root_logging) -> None:
    """SDK/CLI entry with no root handler at all still gets abt's console setup (ERROR+ unless debug)."""
    import logging

    _write_minimal_profiles_and_abt(tmp_path)
    root = _restore_root_logging
    for h in list(root.handlers):
        root.removeHandler(h)

    with patch(
        "abt.runner.core._RunnerCommandDispatcher.adispatch",
        new_callable=AsyncMock,
        return_value=AbtRunnerResult(success=True, result=None),
    ):
        await AbtRunner(project_root=str(tmp_path)).ainvoke(["dispatch", "-s", "a"])

    assert [h.get_name() for h in root.handlers] == ["abt-cli-console"]
    assert [h.level for h in root.handlers] == [logging.ERROR]


@pytest.mark.asyncio
async def test_isolated_tool_environments_outlive_the_background_subagents_drained_at_the_end(tmp_path: Path) -> None:
    """A background subagent still running when the command returns is drained last, and still needs its environment."""
    from abt.contracts.tools import current_isolated_run

    _write_minimal_profiles_and_abt(tmp_path)
    seen: dict[str, object] = {}

    async def drain(run_id: str | None = None) -> None:
        scope = current_isolated_run.get()
        seen["open_while_draining"] = scope is not None and scope.directory().exists()

    with (
        patch(
            "abt.runner.core._RunnerCommandDispatcher.adispatch",
            new_callable=AsyncMock,
            return_value=AbtRunnerResult(success=True, result=None),
        ),
        patch("abt.runtime.agent_build.background_subagent_middleware.drain_live_tasks", new=drain),
    ):
        await AbtRunner(project_root=str(tmp_path)).ainvoke(["dispatch", "-s", "a"])

    assert seen == {"open_while_draining": True}
    assert current_isolated_run.get() is None
