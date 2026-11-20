"""Tests for AgentConfig.meta / AgentConfig.tags — trace metadata passthrough fields."""

from __future__ import annotations

from abt.runtime.config import AgentConfig


def test_agent_config_meta_and_tags_default_empty() -> None:
    cfg = AgentConfig(name="a", system_prompt="p")
    assert cfg.meta == {}
    assert cfg.tags == []


def test_agent_config_meta_and_tags_accept_values() -> None:
    cfg = AgentConfig(name="a", system_prompt="p", meta={"team": "growth"}, tags=["finance"])
    assert cfg.meta == {"team": "growth"}
    assert cfg.tags == ["finance"]
