from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from abt.artifacts.models import AgentResource
from abt.runtime.agent_node import AgentNode, split_tool_specs


def _payload(**overrides):
    base = {
        "name": "agent_a",
        "description": "desc",
        "system_prompt": "prompt",
        "agent_dir": Path("/tmp/agent_a"),
        "source_path": Path("/tmp/agent_a.md"),
    }
    base.update(overrides)
    return base


def test_agent_node_valid_minimal():
    node = AgentNode.model_validate(_payload())
    assert node.name == "agent_a"
    assert node.temperature is None


def test_agent_node_rejects_empty_prompt():
    with pytest.raises(ValidationError):
        AgentNode.model_validate(_payload(system_prompt="  "))


def test_agent_node_rejects_unsafe_name():
    with pytest.raises(ValidationError, match="safe path segment"):
        AgentNode.model_validate(_payload(name="../escape"))


def test_activates_items_normalization():
    node = AgentNode.model_validate(
        _payload(
            activates=[
                "alpha",
                {"beta": {"model_id": "x"}},
            ]
        )
    )
    assert node.iter_activates_items() == [("alpha", {}), ("beta", {"model_id": "x"})]


def test_activates_plain_string_list_round_trips():
    node = AgentNode.model_validate(_payload(activates=["leaf", "helper"]))
    assert node.iter_activates_items() == [("leaf", {}), ("helper", {})]


def test_activates_json_dict_name_only_round_trips():
    """Serialized ``{\"name\": \"leaf\"}`` must not be dropped (single-key dict)."""
    node = AgentNode.model_validate(_payload(activates=[{"name": "leaf"}]))
    assert node.iter_activates_items() == [("leaf", {})]


def test_activates_json_dict_model_id_maps_to_override():
    node = AgentNode.model_validate(
        _payload(activates=[{"name": "leaf", "model_id": "fast"}]),
    )
    assert node.iter_activates_items() == [("leaf", {"model_id": "fast"})]


def test_split_tool_specs(tmp_path):
    py_tools, mcp_tools = split_tool_specs(["extract_airflow_alert", "github__search_code"], project_root=tmp_path)
    assert py_tools == ["extract_airflow_alert"]
    assert mcp_tools == ["github__search_code"]


def test_agent_node_tags_default_empty():
    node = AgentNode.model_validate(_payload())
    assert node.tags == []


def test_agent_node_tags_stripped():
    node = AgentNode.model_validate(_payload(tags=["  a  ", "b"]))
    assert node.tags == ["a", "b"]


def test_agent_node_tags_rejects_empty_string():
    with pytest.raises(ValidationError, match="empty strings"):
        AgentNode.model_validate(_payload(tags=[""]))


def test_agent_node_tags_rejects_non_string():
    with pytest.raises(ValidationError, match="string"):
        AgentNode.model_validate(_payload(tags=[1]))  # type: ignore[arg-type]


def test_model_dump_agent_spec_core_builds_manifest_row():
    """Shared spec dump is the single choke layer for node → AgentResource fields."""
    node = AgentNode.model_validate(
        _payload(
            tags=["x"],
            tools=["t1"],
            skills=["s1"],
            model_id="m",
            temperature=0.5,
        )
    )
    core = node.model_dump_agent_spec_core()
    ar = AgentResource(
        **core,
        unique_id="agent.proj.agent_a",
        source_path="agents/agent_a.md",
        activates=[],
        few_shots=[],
        system_prompt="compiled",
    )
    assert ar.name == node.name
    assert ar.tools == ["t1"]
    assert ar.model_dump_agent_spec_core() == core
