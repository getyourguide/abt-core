"""Agent frontmatter ``{{ var() }}`` extraction and compile-time rendering."""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2.exceptions import UndefinedError
from pydantic import ValidationError

from abt.artifacts.compile_workflow.phase_agents import _coerce_spec_field, _node_to_resource
from abt.context import VarCallable
from abt.exceptions import CompilationError
from abt.runtime.agent_node import AgentNode
from abt.runtime.agent_spec import AGENT_SPEC_CORE_FIELDS, AgentSpecCore


def test_agent_spec_extracts_raw_var_templates_from_frontmatter() -> None:
    node = AgentNode.model_validate(
        {
            "name": "x",
            "description": "d",
            "system_prompt": "body",
            "agent_dir": Path("."),
            "source_path": Path("agents/x.md"),
            "model_id": "{{ var('mid') }}",
            "temperature": "{{ var('temp') }}",
        }
    )
    assert node.raw_var_templates == {
        "model_id": "{{ var('mid') }}",
        "temperature": "{{ var('temp') }}",
    }
    assert node.model_id is None
    assert node.temperature is None


def test_coerce_spec_field_numeric() -> None:
    assert _coerce_spec_field("temperature", "0.5") == 0.5
    assert _coerce_spec_field("recursion_limit", "10") == 10


def test_coerce_spec_field_string_optional() -> None:
    assert _coerce_spec_field("model_id", "  m  ") == "m"
    assert _coerce_spec_field("model_id", "   ") is None


def test_coerce_spec_field_bad_number() -> None:
    with pytest.raises(CompilationError, match="cannot convert"):
        _coerce_spec_field("temperature", "not-a-float")


def test_node_to_resource_renders_frontmatter_vars(tmp_path: Path) -> None:
    node = AgentNode.model_validate(
        {
            "name": "rend",
            "description": "d",
            "system_prompt": "p",
            "raw_system_prompt": "p",
            "agent_dir": tmp_path,
            "source_path": tmp_path / "rend.md",
            "model_id": "{{ var('m') }}",
        }
    )
    res = _node_to_resource(
        node,
        project_name="proj",
        project_root=tmp_path,
        few_shots_dir=tmp_path,
        context_cache={},
        var_callable=VarCallable({"m": "model-from-var"}),
        compile_fully=False,
    )
    assert res.model_id == "model-from-var"


def test_node_to_resource_strict_undefined_on_missing_frontmatter_var(tmp_path: Path) -> None:
    node = AgentNode.model_validate(
        {
            "name": "miss",
            "description": "d",
            "system_prompt": "p",
            "raw_system_prompt": "p",
            "agent_dir": tmp_path,
            "source_path": tmp_path / "miss.md",
            "model_id": "{{ var('not_defined') }}",
        }
    )
    with pytest.raises(UndefinedError):
        _node_to_resource(
            node,
            project_name="proj",
            project_root=tmp_path,
            few_shots_dir=tmp_path,
            context_cache={},
            var_callable=VarCallable({}),
            compile_fully=False,
        )


def test_agent_spec_core_meta_defaults_to_empty_dict() -> None:
    spec = AgentSpecCore(name="a", description="d")
    assert spec.meta == {}


def test_agent_spec_core_meta_accepts_dict() -> None:
    spec = AgentSpecCore(name="a", description="d", meta={"team": "growth", "owner": "jsmith"})
    assert spec.meta == {"team": "growth", "owner": "jsmith"}


@pytest.mark.parametrize("value", [True, False])
def test_agent_spec_core_recursion_limit_rejects_booleans(value: bool) -> None:
    with pytest.raises(ValidationError, match="not a boolean"):
        AgentSpecCore(name="a", description="d", recursion_limit=value)


def test_meta_is_a_recognized_spec_core_field() -> None:
    assert "meta" in AGENT_SPEC_CORE_FIELDS
