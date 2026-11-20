"""End-to-end wiring check for `mode: async` subagents.

Every layer between frontmatter and the compiled graph has its own silent-drop failure
mode, and each was hit for real during this feature's development: `ActivatesEntry`
losing `mode:`, the compiled-manifest round trip losing `mode_override`, `abt.yaml`'s
`config.subagents` never being read, and the `agent_factory` partition. Unit tests at
any single layer pass while the feature is dead end-to-end, so this test runs the real
compile → `AgentBuildTool.get_config` → `create_agent_from_config` chain against
`tests/fixtures/workflow_project/agents/manager-async-demo.md` (`sub-b` marked `mode: async`,
`sub-a` left sync) and asserts on the wiring both branches produce.

Only `create_deep_agent` is stubbed — to capture what it was handed rather than to
substitute for the build.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from abt import AgentBuildTool
from abt.artifacts import compile_manifest
from abt.profiles.models import ProfileTarget
from abt.runtime.agent_build.background_subagent import BackgroundSubagent
from abt.runtime.agent_build.background_subagent_middleware import BackgroundSubagentMiddleware

_WORKFLOW_PROJECT = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "workflow_project"
_PROFILE = ProfileTarget(
    type="anthropic",
    model_id="anthropic:claude-haiku-4-5-20251001",
    region="",
    temperature=0.0,
    max_tokens=100,
    credentials={"anthropic": {"api_key": "sk-test-dummy-not-a-real-key"}},
)


@pytest.mark.asyncio
async def test_async_subagent_reaches_the_background_middleware_and_not_create_deep_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ABT_SUBAGENTS_MODE", raising=False)
    manifest = compile_manifest(_WORKFLOW_PROJECT)
    tool = AgentBuildTool(
        _WORKFLOW_PROJECT,
        manifest=manifest,
        profile=_PROFILE,
        publish_profile_env=False,
    )
    config = await tool.get_config("manager-async-demo", run_results_dir=tmp_path)

    # The marker survives compile + config resolution for the async entry only.
    marked = {s.compiled["name"] for s in config.subagents if isinstance(s, BackgroundSubagent)}
    plain = {s["name"] for s in config.subagents if not isinstance(s, BackgroundSubagent)}
    assert marked == {"sub-b"}
    assert plain == {"sub-a"}

    captured: dict[str, Any] = {}

    def _fake_create_deep_agent(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return MagicMock()

    with patch("abt.runtime.agent_factory.create_deep_agent", side_effect=_fake_create_deep_agent):
        from abt.runtime.agent_factory import create_agent_from_config

        create_agent_from_config(config, run_results_dir=tmp_path)

    background = [m for m in captured["middleware"] if isinstance(m, BackgroundSubagentMiddleware)]
    assert len(background) == 1
    assert set(background[0]._subagents_by_name) == {"sub-b"}
    # ...and the async entry must NOT also be reachable through deepagents' `task` tool
    # (which also carries abt's own general-purpose spec).
    assert [s["name"] for s in captured["subagents"]] == ["general-purpose", "sub-a"]
