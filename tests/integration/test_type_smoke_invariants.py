"""Prompt chaining and standalone invariants for smoke fixture.

Ordering of dependent agents is covered by ``tests/unit/test_workflow_executor.py``.
"""

from __future__ import annotations

import pytest

from abt.core.compose import render_upstream_refs


@pytest.mark.integration
def test_standalone_agent_has_no_sequential_or_delegate_deps(
    _patch_runtime_deps, type_smoke_root, build_type_smoke_config
) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "model-leaf")
    assert cfg.subagents == []


@pytest.mark.integration
def test_standalone_staging_agent_has_no_deps_when_isolated(
    _patch_runtime_deps, type_smoke_root, build_type_smoke_config
) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "stg-simple")
    assert cfg.subagents == []


@pytest.mark.integration
def test_leaf_delegate_has_no_deps_when_isolated(_patch_runtime_deps, type_smoke_root, build_type_smoke_config) -> None:
    cfg = build_type_smoke_config(type_smoke_root, "source-mc")
    assert cfg.subagents == []


@pytest.mark.integration
def test_type_smoke_jira_dp_compose_replaces_source_slot(type_smoke_manifest) -> None:
    """Compiled ``jira-smoke-ticket`` prompt's ``{{ source('jira_ticket') }}`` call resolves
    against the workflow source node's output at dispatch time, the same substitution every
    ``{{ upstream(...) }}`` call goes through (see ``abt.core.compose.render_upstream_refs``)."""
    prompt = type_smoke_manifest.prompts["jira_smoke_roundtrip"]
    assert prompt.compiled_content
    template = prompt.compiled_content
    payload = "MOCK-9999 Example ticket body for smoke"
    body = render_upstream_refs(template, {"jira_ticket": payload})
    assert "{{ source(" not in body
    assert payload in body
