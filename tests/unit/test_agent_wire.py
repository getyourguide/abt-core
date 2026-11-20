"""Unit tests for :mod:`abt.artifacts.agent_wire` — agent-grain ref validation.

Gherkin (plain-English first, per the quality bar — written before these fixtures):

    Given an agent whose ``retrievers:`` references a name not in the discovered retrievers
    When the manifest is wired
    Then compilation fails with ``E_UNKNOWN_RESOURCE_REF`` naming the dangling ref.

    Given an agent field (not a trigger binding) whose ``vars:`` value contains ``{{ event.* }}``
    When the manifest is wired
    Then compilation fails with ``E_EVENT_SCOPE`` — that token is only legal inside a workflow
    trigger binding's own ``vars:``.
"""

from __future__ import annotations

import pytest

from abt.artifacts.agent_wire import wire_agent_io, wire_workflow_triggers
from abt.artifacts.models import AgentResource
from abt.exceptions import CompilationError
from abt.retrievers.discovery import RetrieverResource
from abt.runtime.agent_spec import ResourceRef
from abt.transformers.discovery import TransformerResource
from abt.triggers import TriggerResource
from abt.workflows import WorkflowResource


def _agent(name: str = "a", **kwargs: object) -> AgentResource:
    defaults: dict[str, object] = {
        "unique_id": f"agent.t.{name}",
        "name": name,
        "description": "d",
        "source_path": f"agents/{name}.md",
        "system_prompt": "You are a test agent.",
    }
    defaults.update(kwargs)
    return AgentResource(**defaults)  # type: ignore[arg-type]


def _retriever(name: str = "web_context") -> RetrieverResource:
    return RetrieverResource(
        unique_id=f"retriever.t.{name}",
        name=name,
        type="web_search",
        credentials_ns="none",
        source_path=f"retrievers/{name}.yaml",
    )


def _transformer(name: str = "redact") -> TransformerResource:
    return TransformerResource(
        unique_id=f"transformer.t.{name}",
        name=name,
        type="llm_guard",
        credentials_ns="none",
        source_path=f"transformers/{name}.yaml",
    )


def _trigger(name: str = "support_event") -> TriggerResource:
    return TriggerResource(
        unique_id=f"trigger.t.{name}",
        name=name,
        type="webhook",
        credentials_ns="none",
        source_path=f"triggers/{name}.yaml",
    )


def _wire(
    agents: dict[str, AgentResource],
    *,
    retrievers: dict[str, RetrieverResource] | None = None,
    transformers: dict[str, TransformerResource] | None = None,
):
    return wire_agent_io(
        agents,
        retriever_resources=retrievers or {},
        transformer_resources=transformers or {},
    )


def test_dangling_retriever_ref_raises_e_unknown_resource_ref() -> None:
    agent = _agent(retrievers=[ResourceRef(ref="missing_retriever")])
    with pytest.raises(CompilationError) as exc:
        _wire({"a": agent})
    assert exc.value.code == "E_UNKNOWN_RESOURCE_REF"


def test_dangling_transformer_ref_raises_e_unknown_resource_ref() -> None:
    agent = _agent(transformers=[ResourceRef(ref="missing_transformer")])
    with pytest.raises(CompilationError) as exc:
        _wire({"a": agent})
    assert exc.value.code == "E_UNKNOWN_RESOURCE_REF"


def test_dangling_ref_error_suggests_closest_match() -> None:
    agent = _agent(retrievers=[ResourceRef(ref="web_contxt")])
    with pytest.raises(CompilationError) as exc:
        _wire({"a": agent}, retrievers={"web_context": _retriever()})
    assert "Did you mean 'web_context'?" in str(exc.value)


def test_valid_refs_resolve_without_error() -> None:
    agent = _agent(
        retrievers=[ResourceRef(ref="web_context")],
        transformers=[ResourceRef(ref="redact")],
    )
    out_agents = _wire(
        {"a": agent},
        retrievers={"web_context": _retriever()},
        transformers={"redact": _transformer()},
    )
    assert "a" in out_agents


@pytest.mark.parametrize("field_name", ["retrievers", "transformers"])
def test_event_token_on_non_trigger_field_raises_e_event_scope(field_name: str) -> None:
    ref = ResourceRef(ref="x", vars={"ticket_id": "{{ event.ticket_id }}"})
    known: dict[str, object] = {
        "retrievers": {"x": _retriever("x")},
        "transformers": {"x": _transformer("x")},
    }
    agent = _agent(**{field_name: [ref]})
    with pytest.raises(CompilationError) as exc:
        _wire({"a": agent}, **{field_name: known[field_name]})
    assert exc.value.code == "E_EVENT_SCOPE"


def test_event_token_without_dot_prefix_is_allowed() -> None:
    """Only the literal ``event.`` token is scoped — an unrelated var named ``events`` (e.g.
    plain text mentioning "event" with no dot-access) must not false-positive."""
    ref = ResourceRef(ref="x", vars={"label": "the daily event roundup"})
    agent = _agent(retrievers=[ref])
    out_agents = _wire({"a": agent}, retrievers={"x": _retriever("x")})
    assert out_agents["a"].retrievers[0].vars == {"label": "the daily event roundup"}


def test_workflow_trigger_ref_missing_raises_e_trigger_ref_missing() -> None:
    # Workflows bind triggers too; an unknown name must fail compile, not pass through silently.
    workflow = WorkflowResource(
        unique_id="workflow.t.p",
        name="p",
        source_path="workflows/p.yaml",
        trigger=ResourceRef(ref="no_such_trigger"),
    )
    with pytest.raises(CompilationError) as exc:
        wire_workflow_triggers({"p": workflow}, trigger_resources={"support_event": _trigger()})
    assert exc.value.code == "E_TRIGGER_REF_MISSING"
    assert "Workflow 'p'" in str(exc.value)
