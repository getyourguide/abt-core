"""Unit tests for ``abt.runtime.jinja_rendering``."""

from __future__ import annotations

from pathlib import Path

import pytest
from jinja2.exceptions import UndefinedError

from abt.artifacts import compile_manifest
from abt.runtime.agent_node import AgentNode
from abt.runtime.jinja_rendering import compiled_system_prompt, compiled_system_prompt_variants


def test_compiled_system_prompt_artifact_py(tmp_path: Path) -> None:
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="dyn",
        raw_system_prompt="",
        agent_dir=tmp_path,
        source_path=tmp_path / "a.py",
    )
    assert compiled_system_prompt(node, for_manifest_artifact=True) == ""


def test_compiled_system_prompt_runtime_py(tmp_path: Path) -> None:
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="dyn",
        raw_system_prompt="",
        agent_dir=tmp_path,
        source_path=tmp_path / "a.py",
    )
    assert compiled_system_prompt(node, for_manifest_artifact=False) == "dyn"


def test_compiled_system_prompt_md_plain_body(tmp_path: Path) -> None:
    p = tmp_path / "a.md"
    p.touch()
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="x plain body",
        raw_system_prompt="x plain body",
        agent_dir=tmp_path,
        source_path=p,
    )
    out = compiled_system_prompt(node, for_manifest_artifact=True)
    assert out == "x plain body"


def test_compiled_system_prompt_rejects_unrecognized_jinja_with_no_context_or_var(tmp_path: Path) -> None:
    """A body with no ``context.*()``/``var()`` calls must still go through Jinja —
    otherwise a leftover ``{{ agent(...) }}``/``{{ ref(...) }}`` call or a typo'd
    name would ship into the compiled prompt verbatim instead of raising."""
    p = tmp_path / "a.md"
    p.touch()
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="Delegate: {{ agent('leaf') }}",
        raw_system_prompt="Delegate: {{ agent('leaf') }}",
        agent_dir=tmp_path,
        source_path=p,
    )
    with pytest.raises(UndefinedError, match="agent"):
        compiled_system_prompt(node, for_manifest_artifact=True)


def test_compiled_system_prompt_rejects_source_in_agent_body(tmp_path: Path) -> None:
    """``source()`` only resolves inside a prompts/*.md template — an agent body that
    calls it must fail with an actionable message, not a bare Jinja UndefinedError."""
    p = tmp_path / "a.md"
    p.touch()
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="{{ source('slack_thread') }}",
        raw_system_prompt="{{ source('slack_thread') }}",
        agent_dir=tmp_path,
        source_path=p,
    )
    with pytest.raises(ValueError, match="prompts/\\*.md"):
        compiled_system_prompt(node, for_manifest_artifact=True)


def test_compiled_system_prompt_variants_rejects_inline_upstream_in_agent_body(tmp_path: Path) -> None:
    """``upstream()`` only resolves against a workflow node's predecessors via the
    runtime regex substitution — an agent body that calls it inline must fail with
    an actionable message, not a bare Jinja UndefinedError."""
    p = tmp_path / "a.md"
    p.touch()
    node = AgentNode(
        name="p",
        description="d",
        system_prompt="Handle this: {{ upstream('x') }}",
        raw_system_prompt="Handle this: {{ upstream('x') }}",
        agent_dir=tmp_path,
        source_path=p,
    )
    with pytest.raises(ValueError, match="upstream.*not allowed in an agent body"):
        compiled_system_prompt_variants(node)


def test_compile_manifest_sets_runtime_system_prompt(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "doc.md").write_text("abc", encoding="utf-8")
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: d\n---\n\n{{ context.local('doc') }}",
        encoding="utf-8",
    )
    manifest = compile_manifest(tmp_path)
    agent = manifest.agents["a"]
    assert agent.runtime_system_prompt
    assert "content_path:" in agent.runtime_system_prompt
    assert agent.runtime_system_prompt_no_file_tools
    assert "content_path:" not in agent.runtime_system_prompt_no_file_tools
    assert "abc" in agent.runtime_system_prompt_no_file_tools
