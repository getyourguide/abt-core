"""``ResourceRef`` normalization — the one binding syntax shared by every agent-grain
ref field (``retrievers:``/``transformers:``), including the
``AgentNode`` -> ``AgentResource`` round-trip via ``model_dump_agent_spec_core()``
(regression: ``model_dump()`` serializes a nested ``ResourceRef`` to
``{"ref": ..., "vars": {...}}``, which must NOT be mistaken for the user-facing single-key
binding mapping).

Note: ``sources:``/``exposures:`` are workflow nodes, not agent-level ref fields, so ``retrievers:`` stands in
as the representative list-of-refs field below."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.models import AgentResource
from abt.runtime.agent_node import AgentNode
from abt.runtime.agent_spec import ResourceRef


def _make_node(**overrides: object) -> AgentNode:
    data: dict[str, object] = {
        "name": "x",
        "description": "d",
        "system_prompt": "body",
        "agent_dir": Path("."),
        "source_path": Path("agents/x.md"),
    }
    data.update(overrides)
    return AgentNode.model_validate(data)


def test_bare_string_normalizes_to_ref_with_no_vars() -> None:
    node = _make_node(retrievers=["ticket"])
    assert node.retrievers == [ResourceRef(ref="ticket")]


def test_single_key_mapping_binds_vars_at_the_ref_site() -> None:
    node = _make_node(retrievers=[{"ticket": {"id": "{{ var('ticket_id') }}"}}])
    assert node.retrievers == [ResourceRef(ref="ticket", vars={"id": "{{ var('ticket_id') }}"})]


def test_multi_key_mapping_is_rejected() -> None:
    with pytest.raises(ValueError, match="single-key mapping"):
        _make_node(retrievers=[{"a": {}, "b": {}}])


@pytest.mark.parametrize("field", ["retrievers", "transformers"])
def test_agent_node_to_resource_round_trip_preserves_refs(field: str) -> None:
    """``model_dump_agent_spec_core()`` dumps ``ResourceRef`` to ``{"ref": ..., "vars": {}}`` —
    the exact shape ``AgentResource(**spec_data)`` must accept back without erroring."""
    node = _make_node(**{field: [{"my_res": {"k": "v"}}]})
    spec_data = node.model_dump_agent_spec_core()
    assert spec_data[field] == [{"ref": "my_res", "vars": {"k": "v"}}]

    resource = AgentResource(
        **spec_data,
        unique_id="agent.p.x",
        source_path="agents/x.md",
        system_prompt="body",
    )
    assert getattr(resource, field) == [ResourceRef(ref="my_res", vars={"k": "v"})]
