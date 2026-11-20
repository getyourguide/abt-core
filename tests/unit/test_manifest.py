from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml

from abt.artifacts.discovery import AgentDiscovery
from abt.artifacts.models import AgentResource, ManifestMetadata, WritableManifest
from abt.exceptions import ManifestError


def _write_agent_md(
    root: Path,
    rel_file: str,
    *,
    name: str | None = None,
    description: str = "d",
    tags: list[str] | None = None,
    body: str | None = None,
    needs: list | None = None,
) -> None:
    path = root / "agents" / rel_file
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = {"description": description}
    if name is not None:
        fm["name"] = name
    if tags is not None:
        fm["tags"] = tags
    if needs is not None:
        fm["subagents"] = needs
    stem = name or path.stem
    body_text = body if body is not None else f"You are {stem}"
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\n" + body_text
    path.write_text(text)


def test_manifest_discovers_agents(tmp_path: Path):
    _write_agent_md(tmp_path, "alpha.md")
    _write_agent_md(tmp_path, "team/beta.md")
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    nodes = manifest.discover()
    assert set(nodes) == {"alpha", "beta"}


def test_manifest_discovers_tags(tmp_path: Path):
    _write_agent_md(tmp_path, "tagged.md", tags=["incident-response", "platform"])
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    nodes = manifest.discover()
    assert nodes["tagged"].tags == ["incident-response", "platform"]


def test_manifest_name_override_beats_filename(tmp_path: Path):
    _write_agent_md(tmp_path, "folder/file-name.md", name="custom_name")
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    nodes = manifest.discover()
    assert set(nodes) == {"custom_name"}


def test_manifest_skips_non_agent_md_silently(tmp_path: Path):
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    (agents / "README.md").write_text("# docs only")
    _write_agent_md(tmp_path, "alpha.md")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert set(nodes) == {"alpha"}


def test_manifest_rejects_frontmatter_without_description(tmp_path: Path):
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    (agents / "bad.md").write_text("---\nname: bad\n---\n\nbody")
    _write_agent_md(tmp_path, "good.md")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError, match=r"agents/bad\.md: missing or empty 'description'"):
        manifest.discover()


def test_manifest_duplicate_name_raises(tmp_path: Path):
    _write_agent_md(tmp_path, "a/shared.md")
    _write_agent_md(tmp_path, "b/shared.md")
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    with pytest.raises(ManifestError, match="Duplicate agent name"):
        manifest.discover()


def test_manifest_duplicate_name_via_override_raises(tmp_path: Path):
    _write_agent_md(tmp_path, "alpha.md")
    _write_agent_md(tmp_path, "nested/beta.md", name="alpha")
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    with pytest.raises(ManifestError, match="Duplicate agent name"):
        manifest.discover()


def test_manifest_missing_dependency_raises(tmp_path: Path):
    _write_agent_md(tmp_path, "alpha.md", body="Delegates to `beta`.", needs=["beta"])
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="unknown agent"):
        manifest.validate_dag()


def test_manifest_cycle_raises(tmp_path: Path):
    _write_agent_md(tmp_path, "alpha.md", needs=["beta"])
    _write_agent_md(tmp_path, "beta.md", needs=["alpha"])
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="cycle"):
        manifest.validate_dag()


def test_manifest_cycle_error_mentions_members(tmp_path: Path):
    _write_agent_md(tmp_path, "a.md", needs=["b"])
    _write_agent_md(tmp_path, "b.md", needs=["c"])
    _write_agent_md(tmp_path, "c.md", needs=["a"])
    manifest = AgentDiscovery(agents_dir=tmp_path / "agents", base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError) as exc_info:
        manifest.validate_dag()
    err = str(exc_info.value)
    assert "cycle" in err.lower()
    assert "a" in err
    assert "b" in err
    assert "c" in err


def _write_fm(agents: Path, fname: str, fm: dict) -> None:
    name = fm.get("name", Path(fname).stem)
    (agents / fname).write_text(
        "---\n" + yaml.safe_dump(fm, sort_keys=False) + f"---\n\nYou are {name}.\n",
        encoding="utf-8",
    )


def test_manifest_private_cross_group_activation_denied(tmp_path: Path) -> None:
    """A private agent may only be activated by agents in the same group."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    _write_fm(agents, "target.md", {"description": "t", "name": "target", "access": "private", "group": "billing"})
    _write_fm(agents, "caller.md", {"description": "c", "name": "caller", "group": "support", "subagents": ["target"]})
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="private agent") as exc_info:
        manifest.validate_dag()
    assert exc_info.value.code == "E_ACTIVATION_ACCESS_DENIED"


def test_manifest_private_same_group_activation_allowed(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    _write_fm(agents, "target.md", {"description": "t", "name": "target", "access": "private", "group": "billing"})
    _write_fm(agents, "caller.md", {"description": "c", "name": "caller", "group": "billing", "subagents": ["target"]})
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    manifest.validate_dag()  # no raise


def test_manifest_private_without_group_is_unrestricted(tmp_path: Path) -> None:
    """Non-breaking: private + no group behaves like protected (any activator allowed)."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    _write_fm(agents, "target.md", {"description": "t", "name": "target", "access": "private"})
    _write_fm(agents, "caller.md", {"description": "c", "name": "caller", "subagents": ["target"]})
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    manifest.validate_dag()  # no raise


def test_manifest_missing_agents_dir_returns_empty(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    missing = tmp_path / "no_such_agents"
    manifest = AgentDiscovery(agents_dir=missing, base_dir=tmp_path)
    with caplog.at_level(logging.WARNING, logger="abt.artifacts.discovery"):
        nodes = manifest.discover()
    assert nodes == {}
    assert "not found" in caplog.text


def test_manifest_invalid_md_raises(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    bad_fm = {"description": "d", "name": "bad", "access": "not_a_valid_access"}
    (agents / "bad.md").write_text("---\n" + yaml.safe_dump(bad_fm, sort_keys=False) + "---\n\nbody\n")
    _write_agent_md(tmp_path, "good.md")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError, match=r"agents/bad\.md: access: "):
        manifest.discover()


def test_manifest_activates_frontmatter_plain_list_discovered(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    leaf_fm = {"description": "leaf", "name": "leaf"}
    (agents / "leaf.md").write_text("---\n" + yaml.safe_dump(leaf_fm, sort_keys=False) + "---\n\nYou are leaf.\n")
    fm = {"description": "d", "name": "with_dep", "subagents": ["leaf"]}
    (agents / "x.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are x.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert "with_dep" in nodes
    assert nodes["with_dep"].iter_activates_items() == [("leaf", {})]


def test_manifest_activates_frontmatter_override_dict_discovered(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    leaf_fm = {"description": "leaf", "name": "leaf"}
    (agents / "leaf.md").write_text("---\n" + yaml.safe_dump(leaf_fm, sort_keys=False) + "---\n\nYou are leaf.\n")
    fm = {"description": "d", "name": "with_dep", "subagents": [{"leaf": {"model_id": "fast"}}]}
    (agents / "x.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are x.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert nodes["with_dep"].iter_activates_items() == [("leaf", {"model_id": "fast"})]


def test_manifest_activates_frontmatter_recursion_limit_override(tmp_path: Path) -> None:
    """Frontmatter ``subagents: - leaf: {recursion_limit: N}`` is stored on ActivatesEntry."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    leaf_fm = {"description": "leaf", "name": "leaf"}
    (agents / "leaf.md").write_text("---\n" + yaml.safe_dump(leaf_fm, sort_keys=False) + "---\n\nYou are leaf.\n")
    fm = {"description": "d", "name": "head", "subagents": [{"leaf": {"recursion_limit": 99}}]}
    (agents / "head.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are head.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert nodes["head"].iter_activates_items() == [("leaf", {"recursion_limit": 99})]


def test_manifest_activates_frontmatter_multiple_entries(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    for name in ("leaf", "other"):
        fm = {"description": name, "name": name}
        (agents / f"{name}.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + f"---\n\nYou are {name}.\n")
    fm = {"description": "d", "name": "with_dep", "subagents": [{"leaf": {"model_id": "fast"}}, "other"]}
    (agents / "x.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are x.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert nodes["with_dep"].iter_activates_items() == [
        ("leaf", {"model_id": "fast"}),
        ("other", {}),
    ]


def test_manifest_frontmatter_activates_unknown_agent_raises(tmp_path: Path) -> None:
    _write_agent_md(tmp_path, "alpha.md", body="Alpha body.")
    agents = tmp_path / "agents"
    fm = {"description": "d", "name": "with_dep", "subagents": ["ghost"]}
    (agents / "x.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nYou are x.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="unknown agent"):
        manifest.validate_dag()


def test_manifest_frontmatter_activates_cycle_raises(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    alpha_fm = {"description": "alpha", "name": "alpha", "subagents": ["beta"]}
    beta_fm = {"description": "beta", "name": "beta", "subagents": ["alpha"]}
    (agents / "alpha.md").write_text("---\n" + yaml.safe_dump(alpha_fm, sort_keys=False) + "---\n\nAlpha body.\n")
    (agents / "beta.md").write_text("---\n" + yaml.safe_dump(beta_fm, sort_keys=False) + "---\n\nBeta body.\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="cycle"):
        manifest.validate_dag()


def test_manifest_rejects_invalid_python_agent(tmp_path: Path) -> None:
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    (agents / "soft_bad.py").write_text(
        "from abt.sdk import agent\n\n@agent(description='d', tools='not-a-list')\ndef soft_bad():\n    '''doc'''\n"
    )
    _write_agent_md(tmp_path, "ok.md")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError, match=r"agents/soft_bad\.py"):
        manifest.discover()


# ---------------------------------------------------------------------------
# schema YAML activates
# ---------------------------------------------------------------------------


def _write_schema_yaml(agents_dir: Path, content: str) -> None:
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "schema.yaml").write_text(content)


def test_schema_yaml_activates_adds_new_deps(tmp_path: Path) -> None:
    """Schema YAML activates adds new entries not declared in the .md file."""
    _write_agent_md(tmp_path, "head.md", body="You are head.")
    _write_agent_md(tmp_path, "leaf.md", body="You are leaf.")
    agents = tmp_path / "agents"
    _write_schema_yaml(
        agents,
        "agents:\n  - name: head\n    subagents:\n      - leaf\n",
    )
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    assert [d.name for d in (nodes["head"].activates or [])] == ["leaf"]


def test_schema_yaml_activates_with_overrides(tmp_path: Path) -> None:
    """Schema YAML activates accepts single-key-dict format for per-dep overrides."""
    _write_agent_md(tmp_path, "head.md", body="You are head.")
    _write_agent_md(tmp_path, "leaf.md", body="You are leaf.")
    agents = tmp_path / "agents"
    _write_schema_yaml(
        agents,
        "agents:\n  - name: head\n    subagents:\n      - leaf:\n          model_id: fast\n",
    )
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    deps = nodes["head"].activates or []
    assert len(deps) == 1
    assert deps[0].name == "leaf"
    assert deps[0].model_id_override == "fast"


def test_schema_yaml_activates_existing_md_dep_wins_on_conflict(tmp_path: Path) -> None:
    """When .md already declares a dep, schema YAML entry for same name is ignored."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    fm = {"description": "d", "name": "head", "subagents": [{"leaf": {"model_id": "slow"}}]}
    (agents / "head.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nHead.\n")
    _write_agent_md(tmp_path, "leaf.md", body="You are leaf.")
    _write_schema_yaml(
        agents,
        "agents:\n  - name: head\n    subagents:\n      - leaf:\n          model_id: fast\n",
    )
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    nodes = manifest.discover()
    deps = nodes["head"].activates or []
    assert len(deps) == 1
    assert deps[0].model_id_override == "slow"  # .md wins


def test_schema_yaml_activates_unknown_agent_raises(tmp_path: Path) -> None:
    """Schema YAML activates referencing a non-existent agent fails validate_dag."""
    _write_agent_md(tmp_path, "head.md", body="You are head.")
    agents = tmp_path / "agents"
    _write_schema_yaml(agents, "agents:\n  - name: head\n    subagents:\n      - ghost\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    manifest.discover()
    with pytest.raises(ManifestError, match="unknown agent"):
        manifest.validate_dag()


def test_frontmatter_duplicate_activates_name_raises(tmp_path: Path) -> None:
    """Duplicate dep name in frontmatter activates is an authoring error."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    fm = {"description": "d", "name": "head", "subagents": ["leaf", "leaf"]}
    (agents / "head.md").write_text("---\n" + yaml.safe_dump(fm, sort_keys=False) + "---\n\nHead.\n")
    _write_agent_md(tmp_path, "leaf.md", body="You are leaf.")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError, match=r"agents/head\.md: .*duplicate"):
        manifest.discover()


def test_schema_yaml_invalid_activates_item_raises_manifest_error(tmp_path: Path) -> None:
    """An invalid subagents item in schema YAML raises ManifestError — strict, no soft-fail."""
    _write_agent_md(tmp_path, "head.md", body="You are head.")
    agents = tmp_path / "agents"
    _write_schema_yaml(agents, "agents:\n  - name: head\n    subagents:\n      - 42\n")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError):
        manifest.discover()


def test_frontmatter_invalid_activates_item_raises(tmp_path: Path) -> None:
    """An invalid subagents item in .md frontmatter fails discovery, naming the file."""
    agents = tmp_path / "agents"
    agents.mkdir(parents=True)
    # Write raw YAML with an integer item that bypasses Pydantic string coercion
    (agents / "head.md").write_text("---\ndescription: d\nname: head\nsubagents:\n  - 42\n---\n\nHead.\n")
    _write_agent_md(tmp_path, "ok.md", body="You are ok.")
    manifest = AgentDiscovery(agents_dir=agents, base_dir=tmp_path)
    with pytest.raises(ManifestError, match=r"agents/head\.md"):
        manifest.discover()


def _res(name: str, **kw) -> AgentResource:
    base: dict = {
        "unique_id": f"agent.test.{name}",
        "name": name,
        "description": "d",
        "source_path": f"agents/{name}.md",
        "system_prompt": f"You are {name}.",
    }
    base.update(kw)
    return AgentResource(**base)


def test_is_runnable_false_when_not_compiled() -> None:
    r = _res("alpha", compiled=False, system_prompt="", runtime_system_prompt="")
    assert r.is_runnable is False


def test_is_runnable_true_for_compiled_md_agent() -> None:
    assert _res("alpha").is_runnable is True


def test_is_runnable_false_for_md_agent_with_empty_prompts() -> None:
    # Defence in depth: `compiled: true` but no prompt (e.g. a loom manifest
    # published with `strip_prompts: true`) is still not runnable.
    r = _res("alpha", system_prompt="", runtime_system_prompt="")
    assert r.is_runnable is False


def test_is_runnable_true_for_local_py_agent_without_prompt() -> None:
    # `.py` agents build their prompt at import time; an empty snapshot is expected.
    r = _res("alpha", source_path="agents/alpha.py", system_prompt="")
    assert r.is_runnable is True


def test_is_runnable_false_for_uncompiled_py_agent() -> None:
    r = _res("alpha", source_path="agents/alpha.py", system_prompt="", compiled=False)
    assert r.is_runnable is False


def test_fully_compiled_property() -> None:
    meta = ManifestMetadata(
        abt_version="0.0.0",
        generated_at="2026-01-01T00:00:00+00:00",
        invocation_id="test-uuid",
        project_name="p",
    )
    good = _res("alpha")
    hollow = _res("beta", compiled=False, system_prompt="")
    full = WritableManifest(
        metadata=meta,
        agents={"alpha": good},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        contexts=[],
        test_suites=[],
    )
    partial = WritableManifest(
        metadata=meta,
        agents={"alpha": good, "beta": hollow},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        contexts=[],
        test_suites=[],
    )
    assert full.fully_compiled is True
    assert partial.fully_compiled is False
