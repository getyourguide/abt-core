"""Unit tests for :func:`attach_dep_chain_context` dep-chain footnote/telemetry rollup."""

from __future__ import annotations

from unittest.mock import patch

from abt.contracts.types import RunResult
from abt.core.components.workspace_phase import attach_dep_chain_context
from abt.infra.stream_adapter import FootnoteConfig


def test_no_deps_leaves_result_unchanged() -> None:
    rr = RunResult(ok=True, text="hi", footnote="Tools used: a", tools_used=("a",))
    out = attach_dep_chain_context(rr, dep_results=(), agent_name="head")
    assert out.footnote == "Tools used: a"
    assert out.tools_used == ("a",)
    assert out.agent_name == "head"


def test_merges_tools_and_skills_from_dep_into_head_footnote() -> None:
    """A conditional-edge target (or sequential head) that itself used nothing must still
    surface what its dep/source actually did; this is the case that silently dropped tool/skill history."""
    dep = RunResult(
        ok=True,
        text="",
        footnote="Skills used: triage\nTools used: search_kb\nTokens used: 100 in · 20 out",
        tools_used=("search_kb",),
        skills_used=("triage",),
        input_tokens=100,
        output_tokens=20,
        agent_name="source",
    )
    head = RunResult(ok=True, text="ESCALATED", footnote="", input_tokens=10, output_tokens=5)

    out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.tools_used == ("search_kb",)
    assert out.skills_used == ("triage",)
    assert "Skills used: triage" in out.footnote
    assert "Tools used: search_kb" in out.footnote
    assert "Tokens used: 110 in · 25 out" in out.footnote


def test_merges_agents_used_from_dep_into_head_footnote() -> None:
    """A dep/source that delegated to a subagent (``agents_used``) must surface that
    delegation on the head's rendered footnote — this was silently dropped entirely: unlike
    ``tools_used``/``skills_used``, ``RunResult`` had no ``agents_used`` field or rollup at
    all, so a real subagent call made by a dep never reached the top-level "Agents called:"
    line even though the dep's own single-run footnote had it."""
    dep = RunResult(
        ok=True,
        text="",
        footnote="Agents called: governance\nTokens used: 100 in · 20 out",
        agents_used=("governance",),
        input_tokens=100,
        output_tokens=20,
        agent_name="source",
    )
    head = RunResult(ok=True, text="ANSWER", footnote="", input_tokens=10, output_tokens=5)

    out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.agents_used == ("governance",)
    assert "Agents called: governance" in out.footnote
    assert "Tokens used: 110 in · 25 out" in out.footnote


def test_dedupes_tools_seen_in_both_head_and_dep() -> None:
    dep = RunResult(ok=True, tools_used=("search_kb",), agent_name="source")
    head = RunResult(ok=True, text="x", tools_used=("search_kb", "format_reply"))

    out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.tools_used == ("search_kb", "format_reply")


def test_no_telemetry_yields_empty_footnote() -> None:
    dep = RunResult(ok=True, agent_name="source")
    head = RunResult(ok=True, text="GENERAL")

    out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.footnote == ""
    assert out.tools_used == ()
    assert out.skills_used == ()


def test_dep_tools_precede_head_tools_chronologically() -> None:
    """The dep/source runs before the head/target — the merged list should read in the
    order things actually happened, not head-first."""
    dep = RunResult(ok=True, tools_used=("search_kb",), agent_name="source")
    head = RunResult(ok=True, text="x", tools_used=("format_reply",))

    out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.tools_used == ("search_kb", "format_reply")


def test_disabled_footnote_field_stays_out_of_text_but_not_out_of_tools_used() -> None:
    """``config.footnote.tools.enabled: false`` must still suppress the merged line —
    only the rendered footnote text is config-gated; ``tools_used`` (used for
    run_results.json) always carries the full chain regardless."""
    dep = RunResult(ok=True, tools_used=("search_kb",), agent_name="source")
    head = RunResult(ok=True, text="x", input_tokens=1, output_tokens=1)

    cfg = FootnoteConfig.model_validate({"tools": {"enabled": False}})
    with patch("abt.core.components.workspace_phase._resolve_footnote_config", return_value=cfg):
        out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.tools_used == ("search_kb",)
    assert "Tools used:" not in out.footnote
    assert "Tokens used:" in out.footnote


def test_disabled_agents_footnote_field_stays_out_of_text_but_not_out_of_agents_used() -> None:
    """``config.footnote.agents.enabled: false`` must suppress just the "Agents called:" line —
    ``agents_used`` (used for run_results.json) always carries the full chain regardless,
    same as the existing tools/skills toggle."""
    dep = RunResult(ok=True, agents_used=("governance",), agent_name="source")
    head = RunResult(ok=True, text="x", input_tokens=1, output_tokens=1)

    cfg = FootnoteConfig.model_validate({"agents": {"enabled": False}})
    with patch("abt.core.components.workspace_phase._resolve_footnote_config", return_value=cfg):
        out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.agents_used == ("governance",)
    assert "Agents called:" not in out.footnote
    assert "Tokens used:" in out.footnote


def test_max_items_truncates_the_merged_footnote_line() -> None:
    dep = RunResult(ok=True, tools_used=("a", "b", "c"), agent_name="source")
    head = RunResult(ok=True, text="x", tools_used=("d",))

    cfg = FootnoteConfig.model_validate({"tools": {"max_items": 2}})
    with patch("abt.core.components.workspace_phase._resolve_footnote_config", return_value=cfg):
        out = attach_dep_chain_context(head, dep_results=(dep,), agent_name="router")

    assert out.tools_used == ("a", "b", "c", "d")
    assert "Tools used: a · b, ..." in out.footnote
