"""Tests for :func:`abt.commands.invocation_prep.resolve_agent_prompt_for_run`."""

from __future__ import annotations

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, PromptResource, WritableManifest
from abt.commands.invocation_prep import resolve_agent_prompt_for_run
from abt.exceptions import AbtError
from abt.selector import SelectedAgent
from abt.sources import SourceResource


def _agent(*, name: str = "agent1") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are a test agent.",
    )


def _manifest(
    *,
    sources: dict[str, SourceResource],
    agent: AgentResource | None = None,
) -> WritableManifest:
    ag = agent or _agent()
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={ag.name: ag},
        parent_map={ag.name: []},
        child_map={ag.name: []},
        skills=[],
        mcps=[],
        sources=sources,
    )


def test_resolve_empty_prompt_raises() -> None:
    m = _manifest(sources={})
    sel = SelectedAgent(name="agent1")
    with pytest.raises(AbtError, match="user message"):
        resolve_agent_prompt_for_run(
            manifest=m,
            selected=sel,
            prompt="",
            merged_template_vars={},
        )


def test_prompt_as_literal_same_as_plain_inline() -> None:
    m = _manifest(sources={})
    sel = SelectedAgent(name="agent1")
    out = resolve_agent_prompt_for_run(
        manifest=m,
        selected=sel,
        prompt="smoke-seq",
        merged_template_vars={},
        prompt_as_literal=True,
    )
    assert out == "smoke-seq"


def test_named_prompt_with_source_ref_rejected_for_bare_run() -> None:
    """A named prompt's ``{{ source(...) }}``/``{{ upstream(...) }}`` calls resolve only
    once a real predecessor workflow node has run (see
    `abt.core.compose.render_upstream_refs`) — a bare ``abt run -p <name>`` has no workflow
    context, so it must raise loudly instead of sending the literal Jinja text to the model."""
    pr = PromptResource(
        unique_id="prompt.p.e2e",
        name="e2e_slack_roundtrip",
        source_path="prompts/e2e_slack_roundtrip.md",
        content="Task {{ source('slack_thread') }}",
        compiled_content="Task {{ source('slack_thread') }}",
        description="",
        tags=[],
    )
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={"agent1": _agent()},
        parent_map={"agent1": []},
        child_map={"agent1": []},
        skills=[],
        mcps=[],
        sources={},
        prompts={"e2e_slack_roundtrip": pr},
    )
    sel = SelectedAgent(name="agent1")
    with pytest.raises(AbtError, match="still contains") as exc_info:
        resolve_agent_prompt_for_run(
            manifest=m,
            selected=sel,
            prompt="e2e_slack_roundtrip",
            merged_template_vars={},
        )
    assert exc_info.value.code == "E_PROMPT_UNRESOLVED_WORKFLOW_REF"


def test_empty_prompt_with_no_compiled_prompts_raises() -> None:
    """A bare agent with no explicit ``-p`` still raises ``E_CLI_USAGE`` — an agent no
    longer owns its own default turn; same as :func:`test_resolve_empty_prompt_raises`."""
    agent = AgentResource(
        unique_id="agent.t.agent1",
        name="agent1",
        description="d",
        source_path="agents/agent1.md",
        system_prompt="Resolve the ticket.",
    )
    m = _manifest(sources={}, agent=agent)
    sel = SelectedAgent(name="agent1")
    with pytest.raises(AbtError, match="user message"):
        resolve_agent_prompt_for_run(
            manifest=m,
            selected=sel,
            prompt="",
            merged_template_vars={},
        )
