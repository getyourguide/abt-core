"""``abt.artifacts.context_workflow``: compiling context refs and materializing them under ``target/context/``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from abt.artifacts.context_workflow import (
    _compile_project_contexts,
    _discover_local_context_files,
    _materialize_context_files,
)
from abt.artifacts.models import ContextResource
from abt.exceptions import CompilationError, ProfileError
from abt.infra.io.workspace import context_dir_lock
from abt.runtime.agent_node import AgentNode


def _agent_with_github_ref() -> dict[str, AgentNode]:
    body = 'pre {{ context.github("gh_x", repo="o/r", path="p.md", ref="main") }} post'
    node = AgentNode(
        name="a1",
        description="d",
        system_prompt=body,
        raw_system_prompt=body,
        agent_dir=Path("."),
        source_path=Path("a1.md"),
    )
    return {"a1": node}


def _compile_ctx(live: bool, error: Exception | None = None) -> tuple[dict, list]:
    def boom(*_a: object, **_k: object) -> str:
        raise error or RuntimeError("GitHub file not found: o/r/p.md")

    with patch("abt.artifacts.context_workflow._ctx_resolver.resolve_context_content", side_effect=boom):
        return _compile_project_contexts(
            project_root=Path("."),
            nodes=_agent_with_github_ref(),
            prompts={},
            var_callable=lambda *_a, **_k: "",
            live=live,
        )


def test_offline_context_degrades_unresolvable_external(caplog: pytest.LogCaptureFixture) -> None:
    """Not live: a broken context.github ref becomes empty content + a warning, not an abort."""
    content_map, _ = _compile_ctx(False)
    assert content_map.get("gh_x") == ""
    assert "context 'gh_x' failed to resolve" in caplog.text


def test_live_context_aborts_on_unresolvable_external() -> None:
    """Live: the same broken ref must hard-fail."""
    with pytest.raises(CompilationError, match=r"Context '.+' failed to resolve: .*GitHub file not found") as exc:
        _compile_ctx(True)
    assert exc.value.code == "E_CONTEXT_FETCH"


def test_live_context_failure_keeps_the_causes_hint_and_exit_code() -> None:
    cause = ProfileError("no credentials.github", hint="add credentials.github to profiles.yaml", exit_code=3)

    with pytest.raises(CompilationError, match="no credentials.github") as exc:
        _compile_ctx(True, cause)

    assert exc.value.hint == "add credentials.github to profiles.yaml"
    assert exc.value.exit_code == 3


def test_discover_local_context_read_error_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    d = tmp_path / "context"
    d.mkdir()
    f = d / "x.md"
    f.write_text("ok", encoding="utf-8")
    with patch.object(Path, "read_text", side_effect=OSError("denied")):
        out = _discover_local_context_files(d)
    assert out == {}
    assert "Could not read context file" in caplog.text


def test_materialize_lazy_filename_collision(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "target" / "context").mkdir(parents=True)
    res = [
        ContextResource(
            name="a/b",
            provider="local",
            source="context/a/b.md",
            content="c1",
            used_by=[],
        ),
        ContextResource(
            name="a_b",
            provider="local",
            source="context/a_b.md",
            content="c2",
            used_by=[],
        ),
    ]
    with pytest.raises(ValueError, match="filename collision"):
        _materialize_context_files(context_resources=res, workspace=ws, lazy=True)


def test_materialize_rmtree_file_not_found_skipped(tmp_path: Path) -> None:
    """The replaced directory vanishing under us (a concurrent compile removed it) is not an error."""
    ws = tmp_path / "ws"
    (ws / "target" / "context" / "local").mkdir(parents=True)
    res = [
        ContextResource(
            name="only",
            provider="local",
            source="context/only.md",
            content="body",
            used_by=[],
        ),
    ]
    with patch("abt.infra.io.atomic_write.shutil.rmtree", side_effect=FileNotFoundError):
        idx = _materialize_context_files(context_resources=res, workspace=ws, lazy=False)
    assert "only" in idx
    stem_file = ws / "target" / "context" / "local" / f"{idx['only'][1]}.md"
    assert stem_file.is_file()


def _resource(name: str, content: str = "body") -> ContextResource:
    return ContextResource(name=name, provider="local", source=f"context/{name}.md", content=content, used_by=[])


def test_materialize_rebuilds_context_dir_while_holding_the_context_dir_lock(tmp_path: Path) -> None:
    """A run snapshotting ``target/context`` takes the same lock, so it never copies a half-rebuilt directory."""
    import os

    ws = tmp_path / "ws"
    (ws / "target" / "context" / "local").mkdir(parents=True)
    held: dict[str, list[bool]] = {"write": [], "swap": []}
    real_rename, real_fdopen = os.rename, os.fdopen

    def rename(src, dst):
        held["swap"].append(context_dir_lock.locked())
        return real_rename(src, dst)

    def fdopen(*args, **kwargs):  # how write_private_text writes the context file
        held["write"].append(context_dir_lock.locked())
        return real_fdopen(*args, **kwargs)

    with (
        patch("abt.infra.io.atomic_write.os.rename", side_effect=rename),
        patch("abt.infra.io.private_files.os.fdopen", side_effect=fdopen),
    ):
        _materialize_context_files(context_resources=[_resource("only")], workspace=ws, lazy=False)

    assert held["write"], "the context file was never written"
    assert held["swap"], "the staged directory was never swapped in"
    assert all(held["write"]) and all(held["swap"])
    assert not context_dir_lock.locked()


def test_materialize_replaces_the_previous_context_dir(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    stale = ws / "target" / "context" / "local" / "stale.md"
    stale.parent.mkdir(parents=True)
    stale.write_text("x", encoding="utf-8")

    _materialize_context_files(context_resources=[_resource("only")], workspace=ws, lazy=False)

    assert not stale.exists()


def test_materialize_survives_overlapping_runs(tmp_path: Path) -> None:
    """``abt watch`` dispatches materialize concurrently; they must not race each other's wipe/mkdir."""
    ws = tmp_path / "ws"
    res = [_resource(f"c{i}", f"body {i}") for i in range(12)]  # > 8 also exercises the writer thread pool

    with ThreadPoolExecutor(max_workers=8) as pool:
        indexes = list(
            pool.map(lambda _: _materialize_context_files(context_resources=res, workspace=ws, lazy=False), range(32))
        )

    assert all(idx == indexes[0] for idx in indexes)
    for i in range(12):
        assert (ws / "target" / "context" / "local" / f"c{i}.md").read_text(encoding="utf-8") == f"body {i}"


def test_materialize_github_writes_under_context_github(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    res = [
        ContextResource(
            name="readme_ctx",
            provider="github",
            source="github:o/r/README.md@main",
            content="# README\n\nx",
            used_by=[],
        ),
    ]
    idx = _materialize_context_files(context_resources=res, workspace=ws, lazy=False)
    assert idx["readme_ctx"] == ("github", "readme_ctx")
    out = ws / "target" / "context" / "github" / "readme_ctx.md"
    assert out.is_file()
    assert out.read_text(encoding="utf-8") == "# README\n\nx"


def test_materialize_unknown_provider_uses_sanitized_dir(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    res = [
        ContextResource(
            name="x",
            provider="bad/provider name",
            source="bad:x",
            content="body",
            used_by=[],
        ),
    ]
    idx = _materialize_context_files(context_resources=res, workspace=ws, lazy=False)
    assert idx["x"] == ("bad_provider_name", "x")
    out = ws / "target" / "context" / "bad_provider_name" / "x.md"
    assert out.is_file()


def test_materialize_collision_keeps_the_previous_context_dir(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    _materialize_context_files(context_resources=[_resource("only", "old")], workspace=ws, lazy=False)
    colliding = [_resource("a/b"), _resource("a_b")]  # both map to local/a_b.md

    with pytest.raises(ValueError, match="collision"):
        _materialize_context_files(context_resources=colliding, workspace=ws, lazy=False)

    assert (ws / "target" / "context" / "local" / "only.md").read_text(encoding="utf-8") == "old"
    assert sorted(p.name for p in (ws / "target").iterdir()) == ["context"]
