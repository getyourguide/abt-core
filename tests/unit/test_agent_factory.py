from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt import AgentBuildTool
from abt.artifacts import compile_manifest
from abt.runtime import AgentConfig


@pytest.mark.asyncio
async def test_abt_registers_agents(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir(parents=True)
    (agents_dir / "demo.md").write_text("---\nname: demo\ndescription: Demo agent\n---\n\nYou are a test agent.\n")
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

    manifest = compile_manifest(tmp_path)
    factory = AgentBuildTool(project_root=tmp_path, manifest=manifest)
    cfg = await factory.get_config("demo")
    assert cfg.name == "demo"
    assert "test agent" in cfg.system_prompt


@pytest.mark.asyncio
async def test_run_by_name_uses_context_workspace_when_none_provided(tmp_path: Path) -> None:
    factory = AgentBuildTool.__new__(AgentBuildTool)
    default_rr = (tmp_path / "target" / "run_results").resolve()
    factory.context = SimpleNamespace(run_results_dir=default_rr)
    factory._runtime = SimpleNamespace()
    factory.get_config = AsyncMock(return_value=SimpleNamespace(name="demo"))

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=SimpleNamespace(ok=True))) as mock_run:
        await factory.run_by_name("demo", "hello", run_results_dir=None)

    assert factory.get_config.await_args.kwargs["run_results_dir"] == default_rr
    assert mock_run.await_args.kwargs["run_results_dir"] == default_rr


@pytest.mark.asyncio
async def test_run_by_name_prefers_explicit_workspace_override(tmp_path: Path) -> None:
    factory = AgentBuildTool.__new__(AgentBuildTool)
    default_rr = (tmp_path / "target" / "run_results").resolve()
    explicit_rr = (tmp_path / "custom_workspace" / "target" / "run_results").resolve()
    factory.context = SimpleNamespace(run_results_dir=default_rr)
    factory._runtime = SimpleNamespace()
    factory.get_config = AsyncMock(return_value=SimpleNamespace(name="demo"))

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=SimpleNamespace(ok=True))) as mock_run:
        await factory.run_by_name("demo", "hello", run_results_dir=explicit_rr)

    assert factory.get_config.await_args.kwargs["run_results_dir"] == explicit_rr
    assert mock_run.await_args.kwargs["run_results_dir"] == explicit_rr


@pytest.mark.asyncio
async def test_get_config_when_runtime_already_active_skips_contextvar_set(tmp_path: Path) -> None:
    factory = AgentBuildTool.__new__(AgentBuildTool)
    factory._runtime = SimpleNamespace()
    factory.context = SimpleNamespace(run_results_dir=tmp_path)

    with patch("abt._tool.aget_config", new=AsyncMock(return_value=SimpleNamespace())) as ac:
        with patch("abt._tool.project_runtime_var") as var:
            var.get.return_value = factory._runtime
            await AgentBuildTool.get_config(factory, "demo")
    ac.assert_awaited_once()
    var.set.assert_not_called()


@pytest.mark.asyncio
async def test_run_by_name_invalid_cli_budget_overrides_normalized_to_none(tmp_path: Path) -> None:
    cfg = AgentConfig(name="demo", system_prompt="sys")
    factory = AgentBuildTool.__new__(AgentBuildTool)
    factory.context = SimpleNamespace(run_results_dir=tmp_path, project_root=tmp_path)
    factory._runtime = SimpleNamespace()
    factory.get_config = AsyncMock(return_value=cfg)

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=SimpleNamespace(ok=True))) as ra:
        await factory.run_by_name(
            "demo",
            "hi",
            graceful_timeout_seconds="not-a-float",
            max_model_calls="x",
            max_total_tokens=0,
        )
    passed_cfg = ra.await_args[0][0]
    assert passed_cfg.graceful_timeout_seconds is None
    assert not any("model_call_limit" in e for e in passed_cfg.middleware_declarations)
    assert not any("token_budget" in e for e in passed_cfg.middleware_declarations)


def test_with_config_returns_a_copy_not_a_delegating_wrapper() -> None:
    """Canary for an unofficial LangGraph contract agent_factory depends on.

    ``create_agent_from_config`` stamps ``_abt_interrupt_on_names`` /
    ``_abt_tool_confirmations`` / ``_abt_agent_name`` on the graph returned by
    ``with_config(...)``, not on the pre-``with_config`` instance — this only
    works because ``CompiledStateGraph.with_config()`` returns a copy rather
    than a wrapper delegating attribute lookups back to the original object.
    If a future LangGraph version changes this to a delegating wrapper (or
    starts returning the same instance), this test fails loudly here instead
    of confirmation prompts silently losing agent-name/policy context in
    production.
    """
    from typing import TypedDict

    from langgraph.graph import StateGraph

    class _State(TypedDict):
        x: int

    graph = StateGraph(_State)
    graph.add_node("n", lambda s: {"x": s["x"] + 1})
    graph.set_entry_point("n")
    graph.set_finish_point("n")
    compiled = graph.compile()
    compiled._abt_marker = "original"  # type: ignore[attr-defined]

    bound = compiled.with_config({"recursion_limit": 5})

    assert bound is not compiled
    assert not hasattr(bound, "_abt_marker")


def test_default_supervisor_permissions_denies_writes_to_read_only_routes() -> None:
    """Sanity: the default permission list denies writes to the three read-only route globs."""
    from abt.runtime.agent_factory import _READ_ONLY_ROUTE_GLOBS, _default_supervisor_permissions

    perms = _default_supervisor_permissions()
    assert len(perms) == 1
    rule = perms[0]
    assert rule.operations == ["write"]
    assert rule.mode == "deny"
    assert set(rule.paths) == set(_READ_ONLY_ROUTE_GLOBS)


def test_default_supervisor_permissions_accepted_by_create_deep_agent() -> None:
    """Passing the default permissions to create_deep_agent must not raise a type/shape error.

    Protects against upstream signature drift (``permissions=`` was added in deepagents 0.5.2).
    """
    import inspect

    from deepagents import create_deep_agent

    sig = inspect.signature(create_deep_agent)
    assert "permissions" in sig.parameters, (
        "create_deep_agent no longer accepts 'permissions' — deepagents upstream API changed; "
        "revisit agent_factory._default_supervisor_permissions() plumbing."
    )


@pytest.mark.asyncio
async def test_run_by_name_valid_cli_budget_overrides_applied(tmp_path: Path) -> None:
    cfg = AgentConfig(name="demo", system_prompt="sys")
    factory = AgentBuildTool.__new__(AgentBuildTool)
    factory.context = SimpleNamespace(run_results_dir=tmp_path, project_root=tmp_path)
    factory._runtime = SimpleNamespace()
    factory.get_config = AsyncMock(return_value=cfg)

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=SimpleNamespace(ok=True))) as ra:
        await factory.run_by_name(
            "demo",
            "hi",
            max_model_calls="12",
            max_total_tokens="5000",
        )
    passed_cfg = ra.await_args[0][0]
    mmc_entries = [e for e in passed_cfg.middleware_declarations if "model_call_limit" in e]
    mtt_entries = [e for e in passed_cfg.middleware_declarations if "token_budget" in e]
    assert mmc_entries and mmc_entries[0]["model_call_limit"]["max_model_calls"] == 12
    assert mtt_entries and mtt_entries[0]["token_budget"]["max_total_tokens"] == 5000


class TestDuplicateToolNameCheck:
    """Two tools bound to one agent under the same bare name are ambiguous for both the LLM
    and any middleware matching by bare name (e.g. collapse), so it is checked in
    agent_factory._check_no_duplicate_tool_names."""

    def test_passes_with_unique_tool_names(self):
        from abt.runtime.agent_factory import _check_no_duplicate_tool_names

        cfg = AgentConfig(
            name="demo",
            system_prompt="s",
            tools=[SimpleNamespace(name="grep"), SimpleNamespace(name="read_file")],
        )
        _check_no_duplicate_tool_names(cfg)  # must not raise

    def test_passes_with_no_tools(self):
        from abt.runtime.agent_factory import _check_no_duplicate_tool_names

        _check_no_duplicate_tool_names(AgentConfig(name="demo", system_prompt="s"))

    def test_raises_when_two_tools_share_a_bare_name(self):
        """Two different MCP servers (or a local tool and an MCP tool) exposing 'grep'."""
        from abt.exceptions import DuplicateToolNameError
        from abt.runtime.agent_factory import _check_no_duplicate_tool_names

        cfg = AgentConfig(
            name="demo",
            system_prompt="s",
            tools=[
                SimpleNamespace(name="grep", description="local grep"),
                SimpleNamespace(name="grep", description="github MCP grep"),
                SimpleNamespace(name="read_file", description="local read"),
            ],
        )

        with pytest.raises(DuplicateToolNameError) as exc_info:
            _check_no_duplicate_tool_names(cfg)

        assert exc_info.value.code == "E_DUPLICATE_TOOL_NAME"
        assert "demo" in str(exc_info.value)
        assert "grep" in str(exc_info.value)
        assert "local grep" in str(exc_info.value)
        assert "github MCP grep" in str(exc_info.value)

    def test_create_agent_from_config_raises_before_building_anything(self, monkeypatch):
        """The check must fire before middleware/graph construction, not after (fail fast)."""
        from abt.exceptions import DuplicateToolNameError
        from abt.runtime.agent_factory import create_agent_from_config

        def _boom(*args, **kwargs):
            raise AssertionError("build_middleware_stack should not run before the duplicate-tool check")

        monkeypatch.setattr("abt.runtime.middleware_builder.build_middleware_stack", _boom)
        cfg = AgentConfig(
            name="demo",
            system_prompt="s",
            tools=[SimpleNamespace(name="grep"), SimpleNamespace(name="grep")],
        )

        with pytest.raises(DuplicateToolNameError):
            create_agent_from_config(cfg)


class TestLeafAgentGraphName:
    """The compiled leaf graph must carry the agent name, not LangGraph's default.

    Tracing backends (Braintrust/LangSmith) label the root span with the compiled
    graph's name, so an unnamed leaf agent shows up as an anonymous "LangGraph"
    trace next to the deep-agent supervisor's ``<name>-supervisor`` trace.
    """

    def test_leaf_branch_passes_agent_name_to_create_agent(self, tmp_path: Path) -> None:
        from abt.runtime.agent_factory import create_agent_from_config

        cfg = AgentConfig(name="mock-router", system_prompt="prompt")

        with (
            patch("abt.runtime.agent_factory.get_model", return_value="MODEL"),
            patch("abt.runtime.agent_factory.lc_create_agent", return_value=MagicMock()) as mock_lc,
        ):
            create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=MagicMock())

        assert mock_lc.call_args.kwargs["name"] == "mock-router"

    def test_name_kwarg_actually_names_the_compiled_graph(self) -> None:
        """Guards the upstream contract the fix relies on: name= -> graph.name."""
        from langchain_core.language_models.fake_chat_models import FakeListChatModel

        from abt.runtime.agent_factory import lc_create_agent

        model = FakeListChatModel(responses=["ok"])
        assert lc_create_agent(model=model, tools=[], name="my-agent").name == "my-agent"
        assert lc_create_agent(model=model, tools=[]).name == "LangGraph"


class TestAppendToolNameRepair:
    """The attach gate for ToolNameRepairMiddleware."""

    def _tool(self, name: str):
        from langchain_core.tools import tool

        @tool(name)
        def _t(x: str) -> str:
            """A tool."""
            return x

        return _t

    def _assemble(self, declared: list, tools: list, tmp_path):
        from abt.runtime.agent_factory import _assemble_middleware
        from abt.runtime.config import AgentConfig

        with patch("abt.runtime.middleware_builder.build_middleware_stack", return_value=declared):
            return _assemble_middleware(
                AgentConfig(name="a", system_prompt="s"),
                supervisor=False,
                run_results_dir=tmp_path,
                workspace_routes=[],
                context_root=tmp_path,
                effective_tools=tools,
                interrupt_on_names=frozenset(),
                background_subagents=[],
                model=None,
            )

    def test_attaches_over_declared_and_middleware_tools(self, tmp_path):
        from langchain.agents.middleware import AgentMiddleware

        from abt.infra.llm.tool_name_repair import ToolNameRepairMiddleware

        declared = self._tool("file_read")
        from_middleware = self._tool("write_todos")

        class _Contributes(AgentMiddleware):
            tools = [from_middleware]

        stack = self._assemble([_Contributes()], [declared], tmp_path)

        (attached,) = [m for m in stack if isinstance(m, ToolNameRepairMiddleware)]
        # Both surfaces are repairable, not just the declared one.
        assert attached._index[frozenset({"file", "read"})] is declared
        assert attached._index[frozenset({"write", "todos"})] is from_middleware

    def test_no_tool_wrappers_when_agent_has_no_tools(self, tmp_path):
        """A wrap_tool_call middleware would add a "tools" graph node to a tool-less agent."""
        stack = self._assemble([], [], tmp_path)
        names = [type(m).__name__ for m in stack]
        assert "ToolNameRepairMiddleware" not in names
        assert "ToolErrorMiddleware" not in names


class TestResolveToolConfirmations:
    """MCP tools keep their bare server-reported name, not the ``source__tool`` spec."""

    def test_mcp_spec_name_rekeyed_to_bare_tool_name(self):
        from abt.runtime.agent_factory import _resolve_tool_confirmations

        bare_tool = SimpleNamespace(name="pr_create")
        resolved = _resolve_tool_confirmations({"gh__pr_create": "always"}, [bare_tool])

        assert resolved == {"pr_create": "always"}

    def test_spec_spelled_differently_from_the_server_name_still_gates_the_tool(self):
        from abt.runtime.agent_factory import _resolve_tool_confirmations

        resolved = _resolve_tool_confirmations({"gh__prCreate": "always"}, [SimpleNamespace(name="pr_create")])

        assert resolved == {"pr_create": "always"}

    def test_local_tool_already_bound_under_spec_name_is_unchanged(self):
        from abt.runtime.agent_factory import _resolve_tool_confirmations

        local_tool = SimpleNamespace(name="local__write_file")
        resolved = _resolve_tool_confirmations({"local__write_file": "always"}, [local_tool])

        assert resolved == {"local__write_file": "always"}

    def test_spec_name_without_double_underscore_passes_through(self):
        from abt.runtime.agent_factory import _resolve_tool_confirmations

        resolved = _resolve_tool_confirmations({"pr_create": "always"}, [])

        assert resolved == {"pr_create": "always"}

    def test_unresolvable_bare_name_keeps_original_spec_name(self):
        """Copilot review: don't silently re-key onto a bare name that isn't actually bound —
        that could collide with an unrelated tool sharing the bare name, or gate nothing at all."""
        from abt.runtime.agent_factory import _resolve_tool_confirmations

        other_tool = SimpleNamespace(name="some_other_tool")
        resolved = _resolve_tool_confirmations({"gh__pr_create": "always"}, [other_tool])

        assert resolved == {"gh__pr_create": "always"}


class TestBindSubagentCheckpointer:
    """Subagent graphs are compiled before a checkpointer exists, so ``interrupt()``
    inside a delegated subagent raises ``GraphInterrupt`` instead of pausing."""

    def test_noop_when_checkpointer_is_none(self):
        from abt.runtime.agent_factory import _bind_subagent_checkpointer

        runnable = SimpleNamespace(checkpointer=None)
        subagents = [{"name": "sub", "runnable": runnable}]

        _bind_subagent_checkpointer(subagents, None)

        assert runnable.checkpointer is None

    def test_binds_checkpointer_onto_each_subagent_runnable(self):
        from abt.runtime.agent_factory import _bind_subagent_checkpointer

        runnable_a = SimpleNamespace(checkpointer=None)
        runnable_b = SimpleNamespace(checkpointer=None)
        subagents = [
            {"name": "a", "runnable": runnable_a},
            {"name": "b", "runnable": runnable_b},
        ]
        saver = MagicMock()

        _bind_subagent_checkpointer(subagents, saver)

        assert runnable_a.checkpointer is saver
        assert runnable_b.checkpointer is saver

    def test_skips_entries_without_a_checkpointer_attribute(self):
        """A non-Pregel runnable (or a malformed entry) must not raise."""
        from abt.runtime.agent_factory import _bind_subagent_checkpointer

        subagents = [{"name": "sub", "runnable": object()}]

        _bind_subagent_checkpointer(subagents, MagicMock())  # must not raise

    def test_create_agent_from_config_rebinds_checkpointer_onto_background_subagents_too(self, tmp_path: Path) -> None:
        """Regression for the Copilot-flagged gap: only sync_subagents got rebound, so a
        BackgroundSubagentMiddleware-dispatched subagent still raised GraphInterrupt on
        interrupt() instead of pausing."""
        from deepagents.backends import StateBackend

        from abt.runtime.agent_build.background_subagent import BackgroundSubagent
        from abt.runtime.agent_factory import create_agent_from_config

        bg_runnable = SimpleNamespace(checkpointer=None)
        cfg = AgentConfig(
            name="supervisor",
            system_prompt="s",
            subagents=[BackgroundSubagent(compiled={"name": "bg", "description": "d", "runnable": bg_runnable})],
        )
        saver = MagicMock()

        with (
            patch("abt.runtime.agent_factory.get_model", return_value="MODEL"),
            patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()),
            patch("abt.runtime.agent_factory._backend", return_value=StateBackend()),
        ):
            create_agent_from_config(cfg, run_results_dir=tmp_path, checkpointer=saver)

        assert bg_runnable.checkpointer is saver


@pytest.mark.parametrize(
    ("agent_model", "profile_model", "expected"),
    [
        ("anthropic:claude-sonnet-5-5", "bedrock_converse:profile-default", "model=anthropic:claude-sonnet-5-5,"),
        (None, "bedrock_converse:profile-default", "model=bedrock_converse:profile-default,"),
    ],
    ids=["agent-model", "profile-default"],
)
def test_creating_agent_log_names_the_agents_own_model(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, agent_model: str | None, profile_model: str, expected: str
) -> None:
    import logging

    from deepagents.backends import StateBackend

    from abt.runtime.agent_factory import create_agent_from_config

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    cfg = AgentConfig(name="solo", system_prompt="p", model_id=agent_model)
    with (
        patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()),
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory._backend", return_value=StateBackend()),
        patch("abt.runtime.middleware_builder.get_profile", return_value=SimpleNamespace(model_id=profile_model)),
        caplog.at_level(logging.INFO, logger="abt.runtime.agent_factory"),
    ):
        create_agent_from_config(cfg, run_results_dir=run_dir)

    creating = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Creating agent 'solo'")]
    assert len(creating) == 1
    assert expected in creating[0]
