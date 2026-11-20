"""abt never offers deepagents' ``execute`` tool: no abt backend can run commands.

The supervisor test drives a real graph with a fake model that names ``execute`` anyway, so it
covers the tool node as well as the model request.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from abt.runtime import AgentConfig, create_agent_from_config


class _BindRecordingModel(GenericFakeChatModel):
    bound: list[set[str]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _BindRecordingModel:
        self.bound.append({t.name for t in tools})
        return self


def _fs_tool_names(middleware: list[Any]) -> set[str]:
    return {t.name for mw in middleware if isinstance(mw, FilesystemMiddleware) for t in mw.tools}


def _setup(tmp_path: Path) -> tuple[Path, Path]:
    package_root = tmp_path / "package"
    (package_root / ".agents").mkdir(parents=True)
    (tmp_path / "external").mkdir()
    run_dir = tmp_path / "ws" / "target" / "run_results" / "r1"
    run_dir.mkdir(parents=True)
    return package_root, run_dir


def test_supervisor_model_is_not_offered_execute_and_cannot_run_it(tmp_path: Path) -> None:
    package_root, run_dir = _setup(tmp_path)
    model = _BindRecordingModel(
        bound=[],
        messages=iter(
            [
                AIMessage(
                    content="",
                    tool_calls=[{"name": "execute", "args": {"command": "git log -1"}, "id": "call_0"}],
                ),
                AIMessage(content="done"),
            ]
        ),
    )
    child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _s: {"messages": []})}
    cfg = AgentConfig(name="sup", system_prompt="sys", subagents=[child])
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=package_root),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        patch("abt.runtime.agent_factory.get_model", return_value=model),
    ):
        agent = create_agent_from_config(cfg, run_results_dir=run_dir)
        result = asyncio.run(agent.ainvoke({"messages": [("user", "show the last commit")]}))

    assert model.bound
    assert all("execute" not in names for names in model.bound)
    tool_message = next(m for m in result["messages"] if m.type == "tool")
    assert tool_message.status == "error"
    assert "Execution not available" not in str(tool_message.content)


def test_general_purpose_subagent_filesystem_has_no_execute(tmp_path: Path) -> None:
    package_root, run_dir = _setup(tmp_path)
    child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _s: {"messages": []})}
    cfg = AgentConfig(name="sup", system_prompt="sys", subagents=[child])
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=package_root),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        patch("abt.runtime.agent_factory.get_model", return_value=GenericFakeChatModel(messages=iter([]))),
        patch("abt.runtime.agent_factory.create_deep_agent") as create_deep_agent,
    ):
        create_deep_agent.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_dir)

    kwargs = create_deep_agent.call_args.kwargs
    general_purpose = next(s for s in kwargs["subagents"] if s["name"] == "general-purpose")
    for fs_tools in (_fs_tool_names(kwargs["middleware"]), _fs_tool_names(general_purpose["middleware"])):
        assert "read_file" in fs_tools
        assert "execute" not in fs_tools


def test_leaf_filesystem_middleware_has_no_execute(tmp_path: Path) -> None:
    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    pkg = tmp_path / ".abt_packages" / "git-tools"
    pkg.mkdir(parents=True)
    (pkg / "workspace_routes.py").write_text(
        "from abt.packages.workspace_routes import WorkspaceRoute\n"
        "def get_routes(workspace_dir):\n"
        "    return [WorkspaceRoute(virtual_prefix='/workspace/repos/', "
        "disk_path=workspace_dir / 'target' / 'repos', promoting_tools=frozenset({'clone_repo'}))]\n",
        encoding="utf-8",
    )
    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)
    clone_tool = MagicMock()
    clone_tool.name = "clone_repo"
    cfg = AgentConfig(
        name="leaf",
        system_prompt="test",
        tools=[clone_tool],
        model_id="openai:gpt-4o-mini",
        expose_fs_tools=True,
    )
    with (
        patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}),
        patch("abt.runtime.agent_factory.get_model", return_value=MagicMock()),
        patch("abt.runtime.agent_factory.lc_create_agent") as lc_create_agent,
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        lc_create_agent.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_results)

    leaf_fs = _fs_tool_names(lc_create_agent.call_args.kwargs["middleware"])
    assert "read_file" in leaf_fs
    assert "execute" not in leaf_fs


def test_allowlist_covers_every_deepagents_filesystem_tool_but_execute() -> None:
    """A tool deepagents adds later must be offered or excluded on purpose, not dropped silently."""
    from typing import get_args

    from deepagents.middleware.filesystem import FsToolName

    from abt.runtime.agent_factory import _FS_TOOLS_WITHOUT_EXECUTE

    assert set(_FS_TOOLS_WITHOUT_EXECUTE) == set(get_args(FsToolName)) - {"execute"}


def test_read_file_truncation_notice_does_not_point_at_execute() -> None:
    import deepagents.middleware.filesystem as deepagents_filesystem

    import abt.runtime.agent_factory  # noqa: F401  (installs the notice)

    notice = deepagents_filesystem.READ_FILE_TRUNCATION_MSG.format(file_path="/big.json")
    assert "execute" not in notice
    assert "/big.json" in notice
