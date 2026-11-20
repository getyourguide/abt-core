"""Unit tests for abt.sdk.operations — compile / run / dispatch / test wrappers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.profiles.models import ProfileTarget


@pytest.mark.parametrize("name", ["compile", "run", "dispatch", "test", "modify"])
def test_lazy_exports_resolve(name: str) -> None:
    import abt.sdk as sdk

    assert callable(getattr(sdk, name))
    assert name in sdk.__all__


# ---------------------------------------------------------------------------
# compile
# ---------------------------------------------------------------------------


class TestSdkCompile:
    def test_delegates_to_compile_project(self) -> None:
        from abt.sdk.operations import compile

        fake_manifest = MagicMock()
        with patch("abt.commands.compile.compile_project", return_value=fake_manifest) as mock_cp:
            result = compile("/tmp/project", target="prod", selector="my-agent")

        mock_cp.assert_called_once_with(
            "/tmp/project",
            target="prod",
            profiles_dir=None,
            profile=None,
            cli_vars=None,
            compile_selector="my-agent",
            live=False,
            stateless=False,
            write_manifest_file=True,
        )
        assert result is fake_manifest

    def test_live_flag_is_forwarded(self) -> None:
        from abt.sdk.operations import compile

        with patch("abt.commands.compile.compile_project", return_value=MagicMock()) as mock_cp:
            compile("/tmp/project", live=True)

        assert mock_cp.call_args.kwargs["live"] is True

    def test_stateless_flag_forwarded(self) -> None:
        from abt.sdk.operations import compile

        with patch("abt.commands.compile.compile_project", return_value=MagicMock()) as mock_cp:
            compile("/tmp/project", stateless=True, write_manifest_file=False)

        kw = mock_cp.call_args.kwargs
        assert kw["stateless"] is True
        assert kw["write_manifest_file"] is False

    def test_load_dot_env_true_loads_before_compiling(self) -> None:
        from abt.sdk.operations import compile

        with (
            patch("abt.sdk.operations._load_dot_env") as mock_load,
            patch("abt.commands.compile.compile_project", return_value=MagicMock()),
        ):
            compile("/tmp/project", load_dot_env=True)
        mock_load.assert_called_once_with("/tmp/project")

    def test_load_dot_env_false_is_default_and_skips_loading(self) -> None:
        from abt.sdk.operations import compile

        with (
            patch("abt.sdk.operations._load_dot_env") as mock_load,
            patch("abt.commands.compile.compile_project", return_value=MagicMock()),
        ):
            compile("/tmp/project")
        mock_load.assert_not_called()


# ---------------------------------------------------------------------------
# run / build / dispatch — one path through AbtRunner
# ---------------------------------------------------------------------------

_EXAMPLE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"
_PROFILE = ProfileTarget(type="openai", model_id="m", region="", temperature=0.0, max_tokens=10)


class TestSdkRunnerPath:
    @pytest.mark.asyncio
    async def test_run_resolves_a_named_prompt_like_the_cli(self) -> None:
        """``sdk.run`` gets the CLI's prompt resolution: a ``prompts/`` name becomes its
        rendered body, not the raw name."""
        from abt.sdk.operations import run

        fake = MagicMock(ok=True, error=None, workspace_run_id="")
        with patch("abt.commands.run.run_project", new=AsyncMock(return_value=fake)) as mock_run:
            result = await run("model-leaf", "vars_smoke", str(_EXAMPLE), profile=_PROFILE, publish_profile_env=False)

        assert result is fake
        sent_prompt = mock_run.await_args.args[1]
        assert "Value: default_ok" in sent_prompt

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("op", "args", "command", "expected"),
        [
            ("run", ("a", "hi"), "run", {"select": "a", "prompt": "hi", "auto_approve_tools": False}),
            (
                "dispatch",
                ("pipe",),
                "dispatch",
                {"select": "pipe", "prompt": "", "vars": None, "expose_raw": None, "show_llm_output": False},
            ),
        ],
    )
    async def test_operations_invoke_the_runner(self, op: str, args: tuple, command: str, expected: dict) -> None:
        import abt.sdk.operations as ops
        from abt.runner import AbtRunnerResult

        sink = MagicMock()
        with patch(
            "abt.runner.AbtRunner.ainvoke", new=AsyncMock(return_value=AbtRunnerResult(success=True, result="R"))
        ) as mock_invoke:
            out = await getattr(ops, op)(*args, "/tmp/project", output_sink=sink)

        assert out == "R"
        assert mock_invoke.await_args.args == ([command],)
        kwargs = mock_invoke.await_args.kwargs
        assert kwargs["output_sink"] is sink
        assert kwargs["publish_profile_env"] is True
        for key, value in expected.items():
            assert kwargs[key] == value

    @pytest.mark.asyncio
    async def test_runner_exception_is_raised(self) -> None:
        from abt.runner import AbtRunnerResult
        from abt.sdk.operations import dispatch

        boom = ValueError("'a' is an agent, not a workflow")
        with (
            patch("abt.runner.AbtRunner.ainvoke", new=AsyncMock(return_value=AbtRunnerResult(False, exception=boom))),
            pytest.raises(ValueError, match="not a workflow"),
        ):
            await dispatch("a", "/tmp/project")

    @pytest.mark.asyncio
    async def test_manifest_and_dot_env_reach_the_runner(self) -> None:
        from abt.runner import AbtRunnerResult
        from abt.sdk.operations import run

        pre = MagicMock()
        with (
            patch("abt.runner.core._load_dot_env") as mock_load,
            patch(
                "abt.runner.AbtRunner.ainvoke", autospec=True, return_value=AbtRunnerResult(success=True, result="R")
            ) as mock_invoke,
        ):
            await run("a", "hi", "/tmp/project", manifest=pre, load_dot_env=True)

        mock_load.assert_called_once_with("/tmp/project")
        assert mock_invoke.await_args.args[0]._manifest is pre

    @pytest.mark.asyncio
    async def test_sdk_run_leaves_the_host_root_logger_alone(self) -> None:
        """An SDK call must not configure logging for the host — not even when the host has none
        (the CLI does that; an embedding app owns its own root logger)."""
        import logging

        from abt.sdk.operations import run

        root = logging.getLogger()
        saved_handlers, saved_level = list(root.handlers), root.level
        seen_during: list[list[logging.Handler]] = []

        async def _fake_run_project(*_args: object, **_kwargs: object) -> MagicMock:
            seen_during.append(list(root.handlers))
            return MagicMock(ok=True, error=None, workspace_run_id="")

        root.handlers.clear()
        try:
            with patch("abt.commands.run.run_project", new=_fake_run_project):
                await run("model-leaf", "vars_smoke", str(_EXAMPLE), profile=_PROFILE, publish_profile_env=False)
            after_handlers, after_level = list(root.handlers), root.level
        finally:
            root.handlers[:] = saved_handlers
            root.setLevel(saved_level)

        assert seen_during == [[]]
        assert after_handlers == []
        assert after_level == saved_level


# ---------------------------------------------------------------------------
# test
# ---------------------------------------------------------------------------


class TestSdkTest:
    @pytest.mark.asyncio
    async def test_compiles_when_manifest_none(self) -> None:
        from abt.sdk.operations import test

        fake_manifest = MagicMock()

        with (
            patch("abt.sdk.operations.compile", return_value=fake_manifest) as mock_compile,
            patch("abt.commands.test.test_project", new=AsyncMock(return_value=[])),
        ):
            result = await test("/tmp/project")

        mock_compile.assert_called_once()
        assert result == []

    @pytest.mark.asyncio
    async def test_skips_compile_when_manifest_provided(self) -> None:
        from abt.sdk.operations import test

        pre_manifest = MagicMock()

        with (
            patch("abt.sdk.operations.compile") as mock_compile,
            patch("abt.commands.test.test_project", new=AsyncMock(return_value=[])),
        ):
            await test("/tmp/project", manifest=pre_manifest)

        mock_compile.assert_not_called()

    @pytest.mark.asyncio
    async def test_forwards_params_to_test_project(self) -> None:
        from abt.sdk.operations import test

        pre_manifest = MagicMock()

        with (
            patch("abt.sdk.operations.compile"),
            patch("abt.commands.test.test_project", new=AsyncMock(return_value=[])) as mock_test,
        ):
            await test(
                "/tmp/project",
                manifest=pre_manifest,
                agents=["agent-a"],
                test_name="my-test",
                fail_fast=True,
                workspace="ws2",
            )

        kw = mock_test.call_args.kwargs
        assert kw["agent_names"] == ["agent-a"]
        assert kw["test_name"] == "my-test"
        assert kw["fail_fast"] is True
        assert kw["workspace"] == "ws2"


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


class TestSdkCreate:
    @pytest.mark.asyncio
    async def test_delegates_to_create_from_prompt_with_cli_defaults(self) -> None:
        from abt.sdk.operations import create

        fake_result = MagicMock()
        with patch("abt.commands.create.create_from_prompt", new=AsyncMock(return_value=fake_result)) as mock_create:
            result = await create("/tmp/project", "add a greeter agent", auto_approve=True)

        from abt.commands.create import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS

        mock_create.assert_awaited_once_with(
            "/tmp/project",
            "add a greeter agent",
            confirm=None,
            auto_approve=True,
            ask=None,
            target=None,
            profiles_dir=None,
            profile=None,
            max_attempts=DEFAULT_MAX_ATTEMPTS,
            timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
            publish_profile_env=True,
            skip_dirs=frozenset(),
            allow_python=False,
        )
        assert result is fake_result

    @pytest.mark.asyncio
    async def test_forwards_confirm_ask_allow_python_and_skip_dirs(self) -> None:
        from abt.sdk.operations import create

        def _confirm(_summary: str) -> bool:
            return True

        def _ask(_question: str) -> str:
            return "prompts/"

        with patch("abt.commands.create.create_from_prompt", new=AsyncMock(return_value=MagicMock())) as mock_create:
            await create(
                "/tmp/project",
                "add a source",
                confirm=_confirm,
                ask=_ask,
                allow_python=True,
                skip_dirs=frozenset({"tests"}),
            )

        kw = mock_create.call_args.kwargs
        assert kw["confirm"] is _confirm
        assert kw["ask"] is _ask
        assert kw["allow_python"] is True
        assert kw["skip_dirs"] == frozenset({"tests"})
        assert kw["auto_approve"] is False


# ---------------------------------------------------------------------------
# modify
# ---------------------------------------------------------------------------


class TestSdkModify:
    @pytest.mark.asyncio
    async def test_delegates_to_modify_from_prompt_with_cli_defaults(self) -> None:
        from abt.sdk.operations import modify

        fake_result = MagicMock()
        with patch("abt.commands.modify.modify_from_prompt", new=AsyncMock(return_value=fake_result)) as mock_modify:
            result = await modify("/tmp/project", "make it warmer", auto_approve=True)

        from abt.commands.create import DEFAULT_MAX_ATTEMPTS, DEFAULT_TIMEOUT_SECONDS

        mock_modify.assert_awaited_once_with(
            "/tmp/project",
            "make it warmer",
            confirm=None,
            auto_approve=True,
            ask=None,
            target=None,
            profiles_dir=None,
            profile=None,
            max_attempts=DEFAULT_MAX_ATTEMPTS,
            timeout_seconds=DEFAULT_TIMEOUT_SECONDS,
            publish_profile_env=True,
            allow_python=False,
        )
        assert result is fake_result

    @pytest.mark.asyncio
    async def test_forwards_confirm_ask_and_allow_python(self) -> None:
        from abt.sdk.operations import modify

        def _confirm(_summary: str) -> bool:
            return True

        def _ask(_question: str) -> str:
            return "the greeter agent"

        with patch("abt.commands.modify.modify_from_prompt", new=AsyncMock(return_value=MagicMock())) as mock_modify:
            await modify("/tmp/project", "make it warmer", confirm=_confirm, ask=_ask, allow_python=True)

        kw = mock_modify.call_args.kwargs
        assert kw["confirm"] is _confirm
        assert kw["ask"] is _ask
        assert kw["allow_python"] is True
        assert kw["auto_approve"] is False
