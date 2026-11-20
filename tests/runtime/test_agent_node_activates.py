"""Tests for the ``activates``/``subagents`` frontmatter override wiring on ``AgentNode``."""

from __future__ import annotations

from pathlib import Path

from abt.runtime.agent_node import AgentNode


def _minimal_node(**kwargs: object) -> AgentNode:
    base = {
        "name": "leaf",
        "description": "d",
        "system_prompt": "sys",
        "agent_dir": Path("/tmp"),
        "source_path": Path("/tmp/a.md"),
    }
    base.update(kwargs)
    return AgentNode.model_validate(base)


def test_iter_activates_items_carries_mode_override() -> None:
    node = _minimal_node(
        subagents=[
            "sub-a",
            {"name": "sub-b", "mode": "async"},
        ]
    )
    items = dict(node.iter_activates_items())
    assert items["sub-a"] == {}
    assert items["sub-b"] == {"mode": "async"}


def test_single_key_syntax_carries_mode_and_depth_overrides() -> None:
    """``- name:`` and ``- name: {overrides}`` must agree on which keys survive.

    The single-key mapping form (documented in docs/build/subagents.md) must keep every key
    listed in ``_ACTIVATES_ENTRY_KEYS``, including ``mode`` and ``depth``.
    """
    node = _minimal_node(
        subagents=[
            {
                "sub-b": {
                    "model_id": "some-model",
                    "temperature": 0.1,
                    "recursion_limit": 80,
                    "depth": 2,
                    "mode": "async",
                }
            }
        ]
    )
    items = dict(node.iter_activates_items())
    assert items["sub-b"] == {
        "model_id": "some-model",
        "temperature": 0.1,
        "recursion_limit": 80,
        "depth": 2,
        "mode": "async",
    }
