"""``abt compile --show-request``: the request is assembled by the real runtime path with a recording model."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.commands.compile import compile_project
from abt.commands.show_request import build_model_request, render_model_request

_PROFILE = """\
default:
  target: dev
  outputs:
    dev:
      model_id: anthropic:claude-sonnet-4-6
      credentials:
        anthropic:
          api_key: sk-test-not-real
"""


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    (tmp_path / "profiles.yaml").write_text(_PROFILE)
    (tmp_path / "abt.yaml").write_text("profile: default\nconfig:\n  middleware:\n    - tool_retry: {max_retries: 1}\n")
    agents = tmp_path / "agents"
    agents.mkdir()
    (agents / "formatter.md").write_text("---\ndescription: Formats.\n---\n\nFormat it.\n<!-- maintainer note -->\n")
    (agents / "sup.md").write_text("---\ndescription: Sup.\nsubagents: [formatter]\n---\n\nDelegate.\n")
    return tmp_path


def _preview(project: Path, agent: str):
    manifest = compile_project(project, write_manifest_file=False, write_compiled=False)
    return asyncio.run(build_model_request(manifest, agent, project_root=project))


def test_tool_less_agent_request_carries_only_its_prompt(project: Path) -> None:
    preview = _preview(project, "formatter")

    assert [t["name"] for t in preview.tools] == []
    assert "".join(b["text"] for b in preview.system_blocks) == "Format it."
    assert [m["text"] for m in preview.messages] == ["<your prompt>"]


def test_supervisor_request_lists_runtime_tools_and_middleware_sources(project: Path) -> None:
    preview = _preview(project, "sup")

    names = {t["name"] for t in preview.tools}
    assert {"task", "read_file"} <= names
    assert [(m.name, m.source) for m in preview.middleware] == [
        ("steering", "framework default"),
        ("tool_retry", "abt.yaml"),
    ]
    assert "IdempotentToolRetryMiddleware" in preview.stack
    text = render_model_request(preview)
    assert "== Tools ==" in text
    assert "== human message" in text


def test_cli_prints_request_and_rejects_unknown_agent(project: Path) -> None:
    runner = CliRunner()
    ok = runner.invoke(_cli, ["compile", "--project-root", str(project), "--show-request", "formatter"])
    assert ok.exit_code == 0, ok.output
    assert "Model request for agent 'formatter'" in ok.output

    bad = runner.invoke(_cli, ["compile", "--project-root", str(project), "--show-request", "nope"])
    assert bad.exit_code == 1
    assert "Unknown agent 'nope'" in bad.output


def test_supervisor_skills_block_is_abts_short_prompt(project: Path) -> None:
    skill = project / ".agents" / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill.\n---\n\nSteps.\n")
    (project / "abt.yaml").write_text((project / "abt.yaml").read_text() + "paths:\n  skills:\n    - .agents/skills\n")
    (project / "agents" / "sup.md").write_text(
        "---\ndescription: Sup.\nsubagents: [formatter]\nskills: [demo]\n---\n\nDelegate.\n"
    )

    system = "".join(b["text"] for b in _preview(project, "sup").system_blocks)

    assert "**demo**" in system
    assert "quantum" not in system
    assert "Progressive Disclosure" not in system


def _overlay_project(project: Path, agent: str) -> None:
    (project / "abt.yaml").write_text(
        "profile: default\n"
        "agents:\n"
        f"  {agent}:\n"
        "    config:\n"
        "      middleware:\n"
        "        - tool_retry: {max_retries: 1}\n"
    )


def test_agent_overlay_middleware_is_labelled_with_its_layer(project: Path) -> None:
    _overlay_project(project, "sup")

    preview = _preview(project, "sup")

    assert [(m.name, m.source) for m in preview.middleware] == [
        ("steering", "framework default"),
        ("tool_retry", "abt.yaml"),
    ]


def test_preview_does_not_reroute_models_built_by_other_tasks(project: Path) -> None:
    import abt.runtime.agent_factory as agent_factory

    manifest = compile_project(project, write_manifest_file=False, write_compiled=False)
    seen: list[str] = []

    async def probe(build: asyncio.Task[Any]) -> None:
        while not build.done():
            try:
                seen.append(type(agent_factory.get_model("anthropic:claude-sonnet-4-6")).__name__)
            except Exception:
                seen.append("unavailable")
            await asyncio.sleep(0)

    async def main() -> None:
        build = asyncio.ensure_future(build_model_request(manifest, "sup", project_root=project))
        await asyncio.gather(build, probe(build))

    asyncio.run(main())

    assert seen
    assert "RecordingChatModel" not in seen


_REMOTE_SKILL = "github(org/repo/skills/demo/SKILL.md@main)"


@pytest.fixture
def remote_skill_project(project: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(
        "abt.skills.remote_fetch.fetch_remote_skill_directory",
        lambda ref: {"SKILL.md": "---\nname: demo\ndescription: Remote demo skill.\n---\n\nSteps.\n"},
    )
    return project


@pytest.mark.parametrize("subagents", ["", "subagents: [formatter]\n"], ids=["leaf", "supervisor"])
def test_remote_skills_are_listed_in_the_request(remote_skill_project: Path, subagents: str) -> None:
    (remote_skill_project / "agents" / "sup.md").write_text(
        f"---\ndescription: Sup.\n{subagents}skills:\n  - {_REMOTE_SKILL}\n---\n\nUse the skill.\n"
    )

    preview = _preview(remote_skill_project, "sup")

    system = "".join(b["text"] for b in preview.system_blocks)
    assert "**demo**" in system
    if not subagents:
        assert {"read_skill", "read_skill_file"} <= {t["name"] for t in preview.tools}
    assert not (remote_skill_project / "target" / "run_results").exists()
