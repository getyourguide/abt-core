"""Each agent sees exactly the skills its own ``skills:`` lists.

Builds real agents from :class:`AgentNode` s in a real project on disk (``abt.yaml`` with a
custom ``paths.skills`` root), runs the head agent once on a fake model, and reads the skills
off the system prompt it was given -- the leaf (``AbtSkillsMiddleware``) and supervisor
(deepagents ``SkillsMiddleware`` over the backend) paths both end there.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage

from abt.profiles import ProfileTarget
from abt.project import ProjectConfig, clear_abt_yaml_cache
from abt.runtime import create_agent_from_config
from abt.runtime.agent_build.builder import build_agent_config_from_node
from abt.runtime.agent_node import AgentNode
from abt.runtime.base import get_package_root
from abt.runtime_context import reset_runtime, set_runtime

SKILLS = {
    ".agents/skills": ("keep", "other"),
    "team_skills": ("team-a", "team-b"),
    ".abt_packages/pkg/skills": ("pkg-a", "pkg-b"),
}


class _RecordingModel(GenericFakeChatModel):
    seen: list[list[BaseMessage]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _RecordingModel:
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Any:
        self.seen.append(messages)
        return super()._generate(messages, *args, **kwargs)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "proj"
    for skills_root, names in SKILLS.items():
        for name in names:
            skill = root / skills_root / name
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: desc-{name}\n---\n\nBody\n")
    (root / "abt.yaml").write_text("paths:\n  skills:\n    - .agents/skills\n    - team_skills\n")
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(root))
    clear_abt_yaml_cache()
    set_runtime(ProfileTarget.model_validate({"model_id": "anthropic:claude-haiku-4-5"}), ProjectConfig())
    yield root
    reset_runtime()


def _node(root: Path, name: str, skills: list[str] | None, subagents: list[str] | None = None) -> AgentNode:
    kw: dict[str, object] = {
        "name": name,
        "description": name,
        "system_prompt": name,
        "agent_dir": root,
        "source_path": root / f"{name}.md",
        "skills": skills or [],
    }
    if subagents:
        kw["activates"] = [{"name": s} for s in subagents]
    return AgentNode(**kw)


def _visible_skills(root: Path, nodes: list[AgentNode]) -> set[str]:
    rr = root / "target" / "run_results" / "r"
    rr.mkdir(parents=True, exist_ok=True)
    model = _RecordingModel(seen=[], messages=iter([AIMessage(content="done")]))
    with patch("abt.runtime.agent_factory.get_model", return_value=model):
        cfg = asyncio.run(
            build_agent_config_from_node(
                "head",
                nodes[0],
                {n.name: n for n in nodes},
                tools_registry={},
                run_results_dir=rr,
                few_shots_dir=root,
                pre_loaded_few_shots_by_name=None,
                package_root=get_package_root(),
                abt_project_root=root,
                default_run_results_dir=rr,
            )
        )
        agent = create_agent_from_config(cfg, run_results_dir=rr)
        asyncio.run(agent.ainvoke({"messages": [("user", "go")]}))
    prompt = str(model.seen[0][0].content)
    return {n for names in SKILLS.values() for n in names if f"desc-{n}" in prompt}


@pytest.mark.parametrize(
    ("head_skills", "child_skills", "expected"),
    [
        pytest.param(["/.agents/skills/keep"], None, {"keep"}, id="leaf-pick-is-exclusive"),
        pytest.param([".agents/skills"], None, {"keep", "other"}, id="whole-root"),
        pytest.param(["/team_skills/team-a"], None, {"team-a"}, id="custom-root-pick"),
        pytest.param(["/.agents/skills/keep", "/team_skills"], None, {"keep", "team-a", "team-b"}, id="mixed"),
        pytest.param(["/.packages/pkg/skills/pkg-a"], None, {"pkg-a"}, id="package-pick"),
        pytest.param(["keep", "team-b"], None, {"keep", "team-b"}, id="bare-names"),
        pytest.param(None, None, set(), id="no-skills-is-opt-out"),
    ],
)
@pytest.mark.parametrize("supervisor", [False, True], ids=["leaf", "supervisor"])
def test_agent_sees_exactly_its_own_skills(
    project: Path,
    supervisor: bool,
    head_skills: list[str] | None,
    child_skills: list[str] | None,
    expected: set[str],
) -> None:
    child = _node(project, "child", [".agents/skills", "team_skills"])
    head = _node(project, "head", head_skills, ["child"] if supervisor else None)
    assert _visible_skills(project, [head, child]) == expected


@pytest.mark.parametrize(
    ("head_skills", "expected"),
    [
        pytest.param(None, set(), id="no-skills-gets-no-child-picks"),
        pytest.param(["/.agents/skills/keep"], {"keep"}, id="own-pick-not-widened-by-child"),
    ],
)
def test_supervisor_ignores_subagent_skills(project: Path, head_skills: list[str] | None, expected: set[str]) -> None:
    nodes = [
        _node(project, "head", head_skills, ["child"]),
        _node(project, "child", [".agents/skills", "team_skills"]),
    ]
    assert _visible_skills(project, nodes) == expected


@pytest.mark.parametrize("supervisor", [False, True], ids=["leaf", "supervisor"])
def test_paths_skills_root_works_without_an_agents_dir(project: Path, supervisor: bool) -> None:
    """No ``.agents/`` must not resolve skills outside the project (then fall back to ``.agents``)."""
    import shutil

    shutil.rmtree(project / ".agents")
    nodes = [_node(project, "head", ["/team_skills/team-b"], ["child"] if supervisor else None)]
    nodes.append(_node(project, "child", None))
    assert _visible_skills(project, nodes) == {"team-b"}
