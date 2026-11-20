"""Compile-level regression: ``execute``/``checkpoint.is_first_turn()`` actually reach the
rendered system prompt end-to-end, and the partial-parse cache doesn't serve a stale
(wrong-branch) manifest across a checkpoint's first-turn state flip."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from abt.artifacts import compile_manifest
from abt.checkpoint.execute_context import CheckpointExecuteContext, CheckpointNamespace

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_BODY = "execute={{ execute }}\n{% if checkpoint.is_first_turn() %}FIRST{% else %}RETURNING{% endif %}"


def _write_agent(root: Path) -> None:
    agents_dir = root / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    fm = {"description": "desc"}
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + _BODY
    (agents_dir / "alpha.md").write_text(text, encoding="utf-8")


def _ctx(*, execute: bool, is_first_turn: bool) -> CheckpointExecuteContext:
    return CheckpointExecuteContext(execute=execute, checkpoint=CheckpointNamespace(is_first_turn=is_first_turn))


def test_no_checkpoint_execute_ctx_defaults_execute_false_first_turn(tmp_path: Path) -> None:
    _write_agent(tmp_path)
    manifest = compile_manifest(tmp_path, use_partial_parse=False)
    assert "execute=False" in manifest.agents["alpha"].system_prompt
    assert "FIRST" in manifest.agents["alpha"].system_prompt


def test_execute_true_first_turn_renders_first_branch(tmp_path: Path) -> None:
    _write_agent(tmp_path)
    manifest = compile_manifest(
        tmp_path, use_partial_parse=False, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=True)
    )
    assert "execute=True" in manifest.agents["alpha"].system_prompt
    assert "FIRST" in manifest.agents["alpha"].system_prompt
    assert "RETURNING" not in manifest.agents["alpha"].system_prompt


def test_execute_true_returning_turn_renders_else_branch(tmp_path: Path) -> None:
    _write_agent(tmp_path)
    manifest = compile_manifest(
        tmp_path, use_partial_parse=False, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=False)
    )
    assert "execute=True" in manifest.agents["alpha"].system_prompt
    assert "RETURNING" in manifest.agents["alpha"].system_prompt
    assert "FIRST" not in manifest.agents["alpha"].system_prompt


def test_partial_parse_cache_flips_branch_across_turns_no_stale_reuse(tmp_path: Path) -> None:
    """Same *checkpoint_execute_ctx* twice -> cache hit (identical content). A flipped
    first-turn state -> cache miss, never a stale reuse of the other branch's content."""
    _write_agent(tmp_path)

    first_turn = compile_manifest(tmp_path, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=True))
    assert "FIRST" in first_turn.agents["alpha"].system_prompt

    first_turn_again = compile_manifest(tmp_path, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=True))
    assert first_turn_again.agents["alpha"].system_prompt == first_turn.agents["alpha"].system_prompt

    returning_turn = compile_manifest(tmp_path, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=False))
    assert "RETURNING" in returning_turn.agents["alpha"].system_prompt
    assert returning_turn.agents["alpha"].system_prompt != first_turn.agents["alpha"].system_prompt

    # Flipping back must not serve the (now stale) "returning" cache entry either.
    first_turn_once_more = compile_manifest(tmp_path, checkpoint_execute_ctx=_ctx(execute=True, is_first_turn=True))
    assert "FIRST" in first_turn_once_more.agents["alpha"].system_prompt
