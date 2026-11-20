"""Tests for :mod:`abt.commands.discover`."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.commands.discover import (
    UNIFIED_DISCOVER_SYSTEM_PROMPT,
    DiscoverItemLLM,
    DiscoverKind,
    DiscoverMatch,
    UnifiedDiscoverLLMResponse,
    build_agent_catalog,
    build_unified_catalog,
    discover_matches_for_json,
    discover_output_description,
    discover_unified,
    dry_run_catalog_json_all,
    normalize_unified_discover_matches,
)


def _ar(name: str, description: str = "desc") -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description=description,
        source_path=f"agents/{name}.md",
        system_prompt="sys",
    )


def _manifest(*, agents: dict[str, AgentResource] | None = None) -> WritableManifest:
    ag = agents or {"a1": _ar("a1")}
    pm_agents = {n: [] for n in ag}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents=ag,
        parent_map=pm_agents,
        child_map=pm_agents,
        skills=[],
        mcps=[],
    )


def test_unified_system_prompt_mentions_agents() -> None:
    p = UNIFIED_DISCOVER_SYSTEM_PROMPT.format(top_k=5).lower()
    assert "agent" in p


def test_build_agent_catalog_sorted_and_truncation() -> None:
    long_d = "x" * 500
    m = _manifest(agents={"zebra": _ar("zebra", "z"), "alpha": _ar("alpha", long_d)})
    cat = build_agent_catalog(m)
    lines = cat.splitlines()
    assert lines[0].startswith("1. alpha --")
    assert lines[1].startswith("2. zebra --")
    assert "..." in lines[0]


def test_build_unified_catalog_includes_agents() -> None:
    m = _manifest(agents={"only": _ar("only")})
    u = build_unified_catalog(m)
    assert "## Agents" in u
    assert "only --" in u


def test_build_unified_catalog_empty_manifest() -> None:
    m = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    assert build_unified_catalog(m) == ""


def test_normalize_unified_filters_unknown_and_low_score_and_top_k() -> None:
    m = _manifest(agents={"a": _ar("a"), "b": _ar("b"), "c": _ar("c")})
    items = [
        {"kind": "agent", "name": "ghost", "score": 9, "reason": "x"},
        {"kind": "agent", "name": "a", "score": 4, "reason": "low"},
        {"kind": "agent", "name": "b", "score": 8, "reason": "good"},
        {"kind": "agent", "name": "c", "score": 7, "reason": "ok"},
    ]
    out = normalize_unified_discover_matches(items, m, top_k=2)
    assert [x.name for x in out] == ["b", "c"]


def test_normalize_unified_skips_invalid_kind() -> None:
    m = _manifest(agents={"a": _ar("a")})
    items = [{"kind": "nope", "name": "a", "score": 9, "reason": "x"}]
    assert normalize_unified_discover_matches(items, m, top_k=5) == []


def test_normalize_unified_plural_kind_aliases() -> None:
    m = _manifest(agents={"a": _ar("a")})
    items = [{"kind": "agents", "name": "a", "score": 8, "reason": "ok"}]
    out = normalize_unified_discover_matches(items, m, top_k=5)
    assert len(out) == 1 and out[0].kind is DiscoverKind.AGENTS


def test_normalize_unified_skips_invalid_score() -> None:
    m = _manifest(agents={"a": _ar("a")})
    items = [
        {"kind": "agent", "name": "a", "score": "nan", "reason": "x"},
        {"kind": "agent", "name": "a", "score": float("inf"), "reason": "x"},
        {"kind": "agent", "name": "a", "score": None, "reason": "x"},
        {"kind": "agent", "name": "a", "score": {}, "reason": "x"},
    ]
    assert normalize_unified_discover_matches(items, m, top_k=5) == []


def test_normalize_unified_skips_non_dict_rows() -> None:
    m = _manifest(agents={"a": _ar("a")})
    items: list = ["not-a-dict", {"kind": "agent", "name": "a", "score": 8, "reason": "ok"}]
    out = normalize_unified_discover_matches(items, m, top_k=5)
    assert len(out) == 1


def test_normalize_unified_reason_defaults_when_not_string() -> None:
    m = _manifest(agents={"a": _ar("a")})
    items = [{"kind": "agent", "name": "a", "score": 8, "reason": 123}]
    out = normalize_unified_discover_matches(items, m, top_k=5)
    assert out[0].reason == "(no reason given)"


def test_discover_output_description_empty_for_unknown_name() -> None:
    m = _manifest(agents={"a1": _ar("a1")})
    match = DiscoverMatch(name="missing", kind=DiscoverKind.AGENTS, score=8.0, reason="r")
    assert discover_output_description(match, m) == ""


def test_discover_matches_for_json_includes_kind() -> None:
    m = _manifest(agents={"a1": _ar("a1", "adesc")})
    matches = [
        DiscoverMatch(name="a1", kind=DiscoverKind.AGENTS, score=8.0, reason="r"),
    ]
    rows = discover_matches_for_json(matches, m)
    assert rows[0]["kind"] == "agents"
    assert rows[0]["description"] == "adesc"


def test_discover_output_description_truncates_long_text() -> None:
    long_d = "x" * 250
    m = _manifest(agents={"a1": _ar("a1", long_d)})
    match = DiscoverMatch(name="a1", kind=DiscoverKind.AGENTS, score=8.0, reason="r")
    out = discover_output_description(match, m)
    assert out.endswith("...")
    assert len(out) == 200


def test_discover_matches_for_json_truncates_description() -> None:
    long_d = "y" * 300
    m = _manifest(agents={"a1": _ar("a1", long_d)})
    rows = discover_matches_for_json(
        [DiscoverMatch(name="a1", kind=DiscoverKind.AGENTS, score=7.0, reason="ok")],
        m,
    )
    assert rows[0]["description"].endswith("...")
    assert len(rows[0]["description"]) == 200


def test_dry_run_catalog_json_all() -> None:
    m = _manifest(agents={"a1": _ar("a1", "d1")})
    payload = dry_run_catalog_json_all(m)
    assert "agents" in payload
    assert payload["agents"][0]["name"] == "a1"
    assert payload["prompts"] == []


def test_dry_run_catalog_json_all_truncates_long_agent_description() -> None:
    long_d = "z" * 250
    m = _manifest(agents={"huge": _ar("huge", long_d)})
    payload = dry_run_catalog_json_all(m)
    assert payload["agents"][0]["description"].endswith("...")
    assert len(payload["agents"][0]["description"]) == 200


@pytest.mark.asyncio
async def test_discover_unified_propagates_model_errors() -> None:
    m = _manifest(agents={"leaf": _ar("leaf")})
    structured = MagicMock()
    structured.ainvoke = AsyncMock(side_effect=RuntimeError("model down"))
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    prof = MagicMock()
    with patch("abt.commands.discover.get_profile", return_value=prof):
        with patch("abt.commands.discover.create_model", return_value=model):
            with pytest.raises(RuntimeError, match="model down"):
                await discover_unified("task", m, top_k=3)


@pytest.mark.asyncio
async def test_discover_unified_structured_output_path() -> None:
    """Structured binding returns validated rows (no raw message parsing)."""
    m = _manifest(agents={"leaf": _ar("leaf")})
    structured = MagicMock()
    structured.ainvoke = AsyncMock(
        return_value=UnifiedDiscoverLLMResponse(
            matches=[DiscoverItemLLM(kind="agent", name="leaf", score=8.0, reason="ok")],
        )
    )
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    prof = MagicMock()
    with patch("abt.commands.discover.get_profile", return_value=prof):
        with patch("abt.commands.discover.create_model", return_value=model):
            out = await discover_unified("task", m, top_k=3)
    assert len(out) == 1 and out[0].name == "leaf"
    model.with_structured_output.assert_called_once()


@pytest.mark.asyncio
async def test_discover_unified_parses_model_json() -> None:
    m = _manifest(agents={"leaf": _ar("leaf", "does leaf things")})
    structured = MagicMock()
    structured.ainvoke = AsyncMock(
        return_value=UnifiedDiscoverLLMResponse(
            matches=[DiscoverItemLLM(kind="agent", name="leaf", score=9.0, reason="matches")],
        )
    )
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    prof = MagicMock()
    with patch("abt.commands.discover.get_profile", return_value=prof):
        with patch("abt.commands.discover.create_model", return_value=model):
            out = await discover_unified("task", m, top_k=3)
    assert len(out) == 1
    assert out[0].name == "leaf"
    assert out[0].kind is DiscoverKind.AGENTS
    structured.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_discover_unified_empty_query() -> None:
    m = _manifest()
    with patch("abt.commands.discover.create_model") as cm:
        out = await discover_unified("   ", m, top_k=3)
    assert out == []
    cm.assert_not_called()


@pytest.mark.asyncio
async def test_discover_unified_empty_catalog() -> None:
    empty = WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
    )
    with patch("abt.commands.discover.create_model") as cm:
        out = await discover_unified("x", empty, top_k=3)
    assert out == []
    cm.assert_not_called()
