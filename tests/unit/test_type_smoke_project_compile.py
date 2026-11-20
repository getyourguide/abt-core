"""Compile ``tests/fixtures/stress_project`` and assert agent-grain invariants (no LLM / network).

Every ``workflows/*.yaml`` fixture uses agent-owned ``sources:``/``exposures:``/``retrievers:``/``transformers:``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_TYPE_SMOKE = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "stress_project"

_skip_if_missing = pytest.mark.skipif(not _TYPE_SMOKE.is_dir(), reason="tests/fixtures/stress_project missing")


@_skip_if_missing
def test_type_smoke_compiles_with_agent_io() -> None:
    m = compile_manifest(_TYPE_SMOKE)
    assert "e2e-slack-investigator" in m.agents
    assert "retriever-smoke" in m.agents
    assert "slack_reply" in m.exposures
    rs = m.agents["retriever-smoke"]
    assert {r.ref for r in rs.retrievers} == {"retriever_smoke_web_context"}
    assert m.retrievers["retriever_smoke_web_context"].type == "web_search"


@_skip_if_missing
def test_type_smoke_compiles_transform_smoke_agent() -> None:
    m = compile_manifest(_TYPE_SMOKE)
    ts = m.agents["transform-smoke"]
    ref = next(r.ref for r in ts.retrievers)
    wc = m.retrievers[ref]
    assert wc.type == "web_search"
    assert wc.prompt_transform == ("llm_rewrite",)
    assert wc.prompt_transform_config == {}


@_skip_if_missing
def test_type_smoke_compiles_transformer_smoke_agent() -> None:
    m = compile_manifest(_TYPE_SMOKE)
    agent = m.agents["transformer-smoke"]
    refs = {r.ref for r in agent.transformers}
    assert refs == {"transformer_smoke_check_ok", "transformer_smoke_rewrite"}
    check_ok = m.transformers["transformer_smoke_check_ok"]
    assert check_ok.type == "assert"
    rewrite = m.transformers["transformer_smoke_rewrite"]
    assert rewrite.type == "llm_rewrite"
    assert rewrite.prompt_ref == "transformer_rewrite_smoke"
    prompt = m.prompts["transformer_rewrite_smoke"]
    assert prompt.compiled_content
    assert "square brackets" in prompt.compiled_content
    assert rewrite.temperature == 0.0


@_skip_if_missing
def test_type_smoke_compiles_transformer_builtin_smoke_agents() -> None:
    m = compile_manifest(_TYPE_SMOKE)
    for name in (
        "transformer-regex-smoke",
        "transformer-pii-smoke",
        "transformer-json-smoke",
        "transformer-llm-guard-smoke",
        "transformer-output-smoke",
    ):
        assert name in m.agents, f"missing {name}"
        assert m.agents[name].transformers, f"{name} has no transformers"


@_skip_if_missing
def test_inline_output_schema_agent_compiles() -> None:
    """Agent with inline output_schema dict compiles and round-trips the dict through the manifest."""
    m = compile_manifest(_TYPE_SMOKE)
    assert "inline-schema-smoke" in m.agents, f"inline-schema-smoke not found; agents: {list(m.agents)}"
    agent = m.agents["inline-schema-smoke"]
    assert isinstance(agent.output_schema, dict), f"expected dict, got {type(agent.output_schema)}"
    assert "message" in agent.output_schema.get("properties", {})
    assert "score" in agent.output_schema.get("properties", {})
