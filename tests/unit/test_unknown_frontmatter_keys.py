"""An agent frontmatter key the agent model does not read fails compile, naming it (with a close match)."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.artifacts.discovery import AgentDiscovery
from abt.exceptions import ManifestError

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

# Every key in docs/build/agents.md "All frontmatter fields", plus the handler keys from docs/build/handlers.md.
_EVERY_DOCUMENTED_KEY = """\
---
name: documented
description: Uses every documented frontmatter key.
tools:
  - read_logs
  - restart_service:
      confirmation_required: true
      approval_timeout: 300
      execution_timeout: 60
skills: [triage]
few_shots: [examples.yaml]
subagents: [helper]
general_purpose_subagent: false
checkpoint:
  backend: memory
approvals:
  use: slack_hitl
retrievers: [ticket]
transformers: [redact]
model_id: "{{ var('model', 'openai:gpt-4.1-mini') }}"
temperature: 0.2
model_kwargs:
  reasoning_effort: low
tags: [ops]
meta:
  team: platform
output_schema: summary.SummaryResponse
middleware:
  - run_timeout:
      graceful_timeout_seconds: 60
recursion_limit: 40
synthesis_model:
  model: openai:gpt-4.1-mini
access: private
group: billing
expose_fs_tools: false
on_success: [NotifyHandler]
on_failure: [AlertHandler]
---

You use every documented key.
"""


def _write_agent(root: Path, filename: str, text: str) -> None:
    (root / "agents").mkdir(parents=True, exist_ok=True)
    (root / "agents" / filename).write_text(text, encoding="utf-8")


def _discover(root: Path) -> AgentDiscovery:
    discovery = AgentDiscovery(agents_dir=root / "agents", base_dir=root)
    discovery.discover()
    return discovery


def test_every_documented_key_compiles(tmp_path: Path) -> None:
    _write_agent(tmp_path, "documented.md", _EVERY_DOCUMENTED_KEY)

    discovery = _discover(tmp_path)

    assert set(discovery.nodes) == {"documented"}
    assert discovery.unknown_keys == []
    assert discovery.skipped_files == []


def test_a_typo_fails_compile_naming_the_key_and_a_close_match(tmp_path: Path) -> None:
    _write_agent(tmp_path, "weather.md", "---\ndescription: Weather.\ntols:\n  - get_weather\n---\n\nAnswer.\n")

    with pytest.raises(ManifestError) as exc:
        compile_manifest(tmp_path, use_partial_parse=False)

    assert "agents/weather.md: unknown frontmatter key 'tols' (did you mean 'tools'?)" in str(exc.value)


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        (
            "output_scheme: summary.SummaryResponse",
            "unknown frontmatter key 'output_scheme' (did you mean 'output_schema'?)",
        ),
        ("owner: data-team", "unknown frontmatter key 'owner'"),
        (
            "approvals:\n  use: slack_hitl\n  allowed_aprovers: {}",
            "unknown approvals block key 'allowed_aprovers' (did you mean 'allowed_approvers'?)",
        ),
        ("approvals:\n  tolerance: 3", "unknown approvals block key 'tolerance'"),
        # Filled from the markdown body, so a frontmatter value is dropped.
        ("system_prompt: Be brief.", "unknown frontmatter key 'system_prompt'"),
        (
            "owner: data-team\nsubagent: [helper]",
            "unknown frontmatter keys 'owner', 'subagent' (did you mean 'subagents'?)",
        ),
    ],
)
def test_unknown_keys_are_named(tmp_path: Path, frontmatter: str, expected: str) -> None:
    _write_agent(tmp_path, "agent.md", f"---\ndescription: An agent.\n{frontmatter}\n---\n\nBody.\n")

    with pytest.raises(ManifestError) as exc:
        _discover(tmp_path)

    assert f"agents/agent.md: {expected}" in str(exc.value)
