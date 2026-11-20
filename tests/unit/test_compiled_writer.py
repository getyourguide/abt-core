"""Unit tests for ``abt.artifacts.compiled_writer``."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.artifacts.compiled_writer import write_compiled_files
from abt.artifacts.models import (
    AgentResource,
    ManifestMetadata,
    PromptResource,
    WritableManifest,
)


def _minimal_manifest(
    *,
    agents: dict[str, AgentResource] | None = None,
    prompts: dict[str, PromptResource] | None = None,
    project_name: str = "proj-one",
) -> WritableManifest:
    agents = agents or {}
    parent_map = {n: [] for n in agents}
    child_map = {n: [] for n in agents}
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="inv-test",
            project_name=project_name,
        ),
        agents=agents,
        parent_map=parent_map,
        child_map=child_map,
        skills=[],
        mcps=[],
        prompts=prompts or {},
    )


def test_write_compiled_files_agents_and_prompts(tmp_path: Path) -> None:
    plain = AgentResource(
        unique_id="agent.proj.plain",
        name="plain",
        description="d",
        source_path="agents/plain.md",
        system_prompt="sys",
        runtime_system_prompt="RUNTIME_PLAIN",
    )
    nested = AgentResource(
        unique_id="agent.proj.nested",
        name="nested",
        description="d",
        source_path="agents/sub/nested.md",
        system_prompt="sys",
        runtime_system_prompt="RUNTIME_NESTED",
    )
    p1 = PromptResource(
        unique_id="prompt.proj.basic",
        name="basic",
        source_path="prompts/basic.md",
        content="raw",
        compiled_content="COMPILED_BASIC",
    )
    p2 = PromptResource(
        unique_id="prompt.proj.oncall",
        name="playbooks/oncall",
        source_path="prompts/playbooks/oncall.md",
        content="raw2",
        compiled_content="COMPILED_ONCALL",
    )
    manifest = _minimal_manifest(
        agents={"plain": plain, "nested": nested},
        prompts={"basic": p1, "playbooks/oncall": p2},
    )

    counts = write_compiled_files(manifest, tmp_path)
    assert counts == {"agents": 2, "prompts": 2}

    root = tmp_path / "target" / "compiled" / "proj-one"
    assert (root / "agents" / "plain.md").read_text(encoding="utf-8") == "RUNTIME_PLAIN"
    assert (root / "agents" / "sub" / "nested.md").read_text(encoding="utf-8") == "RUNTIME_NESTED"
    assert (root / "prompts" / "basic.md").read_text(encoding="utf-8") == "COMPILED_BASIC"
    assert (root / "prompts" / "playbooks" / "oncall.md").read_text(encoding="utf-8") == "COMPILED_ONCALL"


def test_write_compiled_files_empty_manifest(tmp_path: Path) -> None:
    manifest = _minimal_manifest(project_name="empty-proj")
    counts = write_compiled_files(manifest, tmp_path)
    assert counts == {"agents": 0, "prompts": 0}
    root = tmp_path / "target" / "compiled" / "empty-proj"
    assert root.is_dir()
    assert not any(root.iterdir())


def test_write_compiled_files_idempotent_replace(tmp_path: Path) -> None:
    a = AgentResource(
        unique_id="agent.p.a",
        name="a",
        description="d",
        source_path="agents/a.md",
        system_prompt="s",
        runtime_system_prompt="v1",
    )
    m1 = _minimal_manifest(agents={"a": a}, project_name="idem")
    write_compiled_files(m1, tmp_path)
    root = tmp_path / "target" / "compiled" / "idem"
    assert (root / "agents" / "a.md").read_text(encoding="utf-8") == "v1"

    a2 = AgentResource(
        unique_id="agent.p.a",
        name="a",
        description="d",
        source_path="agents/a.md",
        system_prompt="s",
        runtime_system_prompt="v2",
    )
    m2 = _minimal_manifest(agents={"a": a2}, project_name="idem")
    write_compiled_files(m2, tmp_path)
    assert (root / "agents" / "a.md").read_text(encoding="utf-8") == "v2"


def test_write_compiled_files_rejects_path_traversal(tmp_path: Path) -> None:
    bad = AgentResource(
        unique_id="agent.p.bad",
        name="bad",
        description="d",
        source_path="agents/../../evil.md",
        system_prompt="s",
        runtime_system_prompt="x",
    )
    manifest = _minimal_manifest(agents={"bad": bad})
    with pytest.raises(ValueError, match=r"\.\."):
        write_compiled_files(manifest, tmp_path)


@pytest.mark.parametrize(
    "bad_name,match",
    [
        ("a/b", "single directory"),
        ("..", "Invalid project_name"),
        ("../x", "single directory"),
        ("", "empty"),
        ("  ", "empty"),
        ("/abs", "absolute"),
        ("x\x00y", "NUL"),
    ],
)
def test_write_compiled_files_rejects_unsafe_project_name(tmp_path: Path, bad_name: str, match: str) -> None:
    manifest = _minimal_manifest(project_name=bad_name)
    with pytest.raises(ValueError, match=match):
        write_compiled_files(manifest, tmp_path)


def test_write_compiled_files_replaces_file_at_compiled_project_root(tmp_path: Path) -> None:
    """If ``target/compiled/<project>`` is a stray file, compile should still succeed."""
    root = tmp_path / "target" / "compiled" / "proj-one"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("not a directory", encoding="utf-8")
    plain = AgentResource(
        unique_id="agent.proj.plain",
        name="plain",
        description="d",
        source_path="agents/plain.md",
        system_prompt="sys",
        runtime_system_prompt="RUNTIME_PLAIN",
    )
    manifest = _minimal_manifest(agents={"plain": plain}, project_name="proj-one")
    write_compiled_files(manifest, tmp_path)
    assert root.is_dir()
    assert (root / "agents" / "plain.md").read_text(encoding="utf-8") == "RUNTIME_PLAIN"


def test_write_compiled_files_rejects_nul_in_source_path(tmp_path: Path) -> None:
    bad = AgentResource(
        unique_id="agent.p.bad",
        name="bad",
        description="d",
        source_path="agents/bad\x00.md",
        system_prompt="s",
        runtime_system_prompt="x",
    )
    manifest = _minimal_manifest(agents={"bad": bad})
    with pytest.raises(ValueError, match="NUL"):
        write_compiled_files(manifest, tmp_path)


def test_write_compiled_files_skips_not_compiled_agents(tmp_path: Path) -> None:
    """A hollow agent must not produce a zero-byte compiled file under a full-count report."""
    alpha = AgentResource(
        unique_id="agent.proj.alpha",
        name="alpha",
        description="d",
        source_path="agents/alpha.md",
        system_prompt="sys",
        runtime_system_prompt="RUNTIME_ALPHA",
    )
    beta = AgentResource(
        unique_id="agent.proj.beta",
        name="beta",
        description="d",
        source_path="agents/beta.md",
        system_prompt="",
        runtime_system_prompt="",
        compiled=False,
    )
    manifest = _minimal_manifest(agents={"alpha": alpha, "beta": beta})

    counts = write_compiled_files(manifest, tmp_path)

    agents_dir = tmp_path / "target" / "compiled" / "proj-one" / "agents"
    assert sorted(p.name for p in agents_dir.glob("*.md")) == ["alpha.md"]
    assert counts["agents"] == 1


def _agent(name: str, body: str, source_path: str | None = None) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.proj.{name}",
        name=name,
        description="d",
        source_path=source_path or f"agents/{name}.md",
        system_prompt="sys",
        runtime_system_prompt=body,
    )


def test_write_compiled_files_failure_keeps_the_previous_output(tmp_path: Path) -> None:
    write_compiled_files(_minimal_manifest(agents={"ok": _agent("ok", "OLD")}), tmp_path)
    bad = _minimal_manifest(agents={"bad": _agent("bad", "NEW", source_path="../escape.md")})

    with pytest.raises(ValueError, match="source_path"):
        write_compiled_files(bad, tmp_path)

    compiled = tmp_path / "target" / "compiled"
    assert (compiled / "proj-one" / "agents" / "ok.md").read_text(encoding="utf-8") == "OLD"
    assert [p.name for p in compiled.iterdir()] == ["proj-one"]


def test_write_compiled_files_overlapping_compiles_leave_one_complete_output(tmp_path: Path) -> None:
    """Concurrent ``abt compile`` runs must not ``rmtree`` each other's directory (``Directory not empty``)."""
    import threading

    errors: list[BaseException] = []

    def compile_as(i: int) -> None:
        manifest = _minimal_manifest(agents={n: _agent(n, f"run-{i}", f"agents/sub/{n}.md") for n in "abc"})
        try:
            for _ in range(15):
                write_compiled_files(manifest, tmp_path)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=compile_as, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    out = tmp_path / "target" / "compiled" / "proj-one" / "agents" / "sub"
    assert len({(out / f"{n}.md").read_text(encoding="utf-8") for n in "abc"}) == 1


def test_write_compiled_files_shows_the_variant_the_agent_runs(tmp_path: Path) -> None:
    """A leaf runs the inlined no-file-tools prompt; a delegating agent runs the file-pointer one."""
    leaf = AgentResource(
        unique_id="agent.proj.leaf",
        name="leaf",
        description="d",
        source_path="agents/leaf.md",
        system_prompt="sys",
        runtime_system_prompt="POINTER",
        runtime_system_prompt_no_file_tools="INLINED",
    )
    supervisor = leaf.model_copy(
        update={
            "name": "sup",
            "source_path": "agents/sup.md",
            "activates": [{"name": "leaf"}],
        }
    )
    no_fs_supervisor = supervisor.model_copy(update={"source_path": "agents/nofs.md", "expose_fs_tools": False})
    manifest = _minimal_manifest(agents={"leaf": leaf, "sup": supervisor, "nofs": no_fs_supervisor})

    write_compiled_files(manifest, tmp_path)

    root = tmp_path / "target" / "compiled" / "proj-one" / "agents"
    assert (root / "leaf.md").read_text(encoding="utf-8") == "INLINED"
    assert (root / "sup.md").read_text(encoding="utf-8") == "POINTER"
    assert (root / "nofs.md").read_text(encoding="utf-8") == "INLINED"
