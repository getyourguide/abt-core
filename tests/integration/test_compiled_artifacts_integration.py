"""Integration: ``target/compiled/<project>/`` mirrors manifest resources."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.artifacts.compiled_writer import write_compiled_files


@pytest.mark.integration
def test_type_smoke_compiled_artifacts_layout(type_smoke_manifest, tmp_path: Path) -> None:
    """Compiled output mirrors ``manifest.agents`` and ``manifest.prompts``; agents own their
    own I/O (sources/exposures/retrievers/transformers/trigger).
    """
    manifest = type_smoke_manifest
    assert manifest.metadata.project_name == "stress_project"

    counts = write_compiled_files(manifest, tmp_path)
    assert counts["agents"] == len(manifest.agents)
    assert counts["prompts"] == len(manifest.prompts)

    root = tmp_path / "target" / "compiled" / manifest.metadata.project_name
    agent_mds = list((root / "agents").rglob("*.md"))
    assert len(agent_mds) == len(manifest.agents)
    prompt_mds = list((root / "prompts").rglob("*.md"))
    assert len(prompt_mds) == len(manifest.prompts)


@pytest.mark.integration
def test_frontmatter_subagents_compiles_and_writes_artifacts(tmp_path: Path) -> None:
    project_root = tmp_path / "proj"
    agents_dir = project_root / "agents"
    agents_dir.mkdir(parents=True)
    (project_root / "abt.yaml").write_text("version: 1\n", encoding="utf-8")
    (agents_dir / "leaf.md").write_text(
        "---\nname: leaf\ndescription: leaf\n---\n\nYou are leaf.\n",
        encoding="utf-8",
    )
    (agents_dir / "head.md").write_text(
        "---\nname: head\ndescription: head\nsubagents:\n  - leaf\n---\n\nYou are head.\n",
        encoding="utf-8",
    )

    manifest = compile_manifest(project_root)
    dep_refs = manifest.agents["head"].activates
    assert len(dep_refs) == 1
    assert dep_refs[0].name == "leaf"
    assert dep_refs[0].model_id_override is None

    counts = write_compiled_files(manifest, project_root)
    assert counts["agents"] == 2
    compiled_head = project_root / "target" / "compiled" / "proj" / "agents" / "head.md"
    assert compiled_head.exists()
