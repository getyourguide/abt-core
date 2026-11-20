"""Supervisor filesystem tools on paths outside every mounted route.

Those paths land on the ephemeral ``StateBackend``, which needs a ``files`` state channel.
deepagents only declares it when it recognises the backend's type, so this builds a real
supervisor graph (fake model, no network) rather than mocking deepagents.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.runnables import RunnableLambda

from abt.runtime import AgentConfig, create_agent_from_config


class _ToolCallingFakeModel(GenericFakeChatModel):
    seen: list[list[BaseMessage]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ToolCallingFakeModel:
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


_TOOL_CALLS = [
    {"name": "ls", "args": {"path": "/tmp"}},
    {"name": "write_file", "args": {"file_path": "/notes.md", "content": "state backend ok"}},
    {"name": "grep", "args": {"pattern": "x", "path": "/"}},
    {"name": "glob", "args": {"pattern": "*.md"}},
    {"name": "ls", "args": {"path": "/.agents/skills/"}},
]


def _package(tmp_path: Path) -> Path:
    package_root = tmp_path / "package"
    for name in ("keep", "hidden"):
        skill = package_root / ".agents" / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} skill\n---\n\nBody\n")
    (tmp_path / "external").mkdir()
    return package_root


def _run_supervisor(tmp_path: Path) -> tuple[Any, dict[str, Any], _ToolCallingFakeModel]:
    package_root = _package(tmp_path)
    model = _ToolCallingFakeModel(
        seen=[],
        messages=iter(
            [
                AIMessage(content="", tool_calls=[{**c, "id": f"call_{i}"} for i, c in enumerate(_TOOL_CALLS)]),
                AIMessage(content="done"),
            ]
        ),
    )
    child = {"name": "child", "description": "child", "runnable": RunnableLambda(lambda _state: {"messages": []})}
    cfg = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[child],
        # What ``skills: [/.agents/skills/keep]`` normalises to.
        skills=["/.agents/skills/"],
        skill_allowlist={"/.agents/skills/": frozenset({"keep"})},
    )
    run_dir = tmp_path / "ws" / "target" / "run_results" / "r1"
    run_dir.mkdir(parents=True)
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=package_root),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        patch("abt.runtime.agent_factory.get_model", return_value=model),
    ):
        agent = create_agent_from_config(cfg, run_results_dir=run_dir)
        result = asyncio.run(agent.ainvoke({"messages": [("user", "go")]}))
    return agent, result, model


def test_supervisor_graph_declares_files_channel(tmp_path: Path) -> None:
    agent, _, _ = _run_supervisor(tmp_path)
    assert "files" in agent.channels


def test_supervisor_fs_tools_succeed_on_state_backend_paths(tmp_path: Path) -> None:
    _, result, _ = _run_supervisor(tmp_path)
    tool_messages = [m for m in result["messages"] if m.type == "tool"]
    assert [m.name for m in tool_messages] == [c["name"] for c in _TOOL_CALLS]
    failures = {m.name: m.content for m in tool_messages if m.status != "success" or "'files'" in str(m.content)}
    assert failures == {}
    assert "/notes.md" in result["files"]


def test_supervisor_skill_discovery_honours_allowlist(tmp_path: Path) -> None:
    _, result, model = _run_supervisor(tmp_path)
    ls_skills = [m for m in result["messages"] if m.type == "tool"][-1]
    assert "/.agents/skills/keep/" in ls_skills.content
    assert "hidden" not in ls_skills.content
    system_prompt = str(model.seen[0][0].content)
    assert "keep skill" in system_prompt
    assert "hidden skill" not in system_prompt
