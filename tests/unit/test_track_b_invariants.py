"""Track B quality invariants.

Covers the properties Track B was meant to enforce:

- **B1** Concurrent-project isolation: two :class:`AgentBuildTool` instances
  running on separate threads must not share ``default_config_factories``.
- **B3** Stale ``ABT_PROJECT_ROOT``: when callers thread ``project_root``
  explicitly, a misleading env var must not win.
- **A2** ``partial_parse.msgpack`` cache hit / miss semantics.
- **B2** Manifest-only run path: ``abt run --manifest`` must not call
  ``bootstrap_project``.
- **A1** Import-time budget: importing ``abt.cli`` must not drag in LangChain.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest
from abt.artifacts.partial_parse import (
    compile_context_key,
    compute_compile_fingerprint,
    read_cached_manifest,
    write_cached_manifest,
)


def _one_agent_manifest(name: str = "a", project: str = "p") -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name=project,
        ),
        agents={
            name: AgentResource(
                unique_id=f"agent.{project}.{name}",
                name=name,
                description="d",
                source_path=f"agents/{name}.md",
                system_prompt="hi",
                tags=[],
            ),
        },
        parent_map={name: []},
        child_map={name: []},
        skills=[],
        mcps=[],
    )


# -- B1 ----------------------------------------------------------------------


def test_config_factories_are_contextvar_isolated_between_threads() -> None:
    """Writes from one thread's :class:`ProjectRuntime` must stay local to that thread."""
    from abt.runtime.project_runtime import (
        ProjectRuntime,
        get_config_factories,
        project_runtime_var,
        set_process_default_config_factories,
    )

    set_process_default_config_factories({})

    results: dict[str, dict] = {}
    barrier = threading.Barrier(2)

    def worker(tag: str, payload: dict) -> None:
        rt = ProjectRuntime(config_factories=payload)
        token = project_runtime_var.set(rt)
        try:
            barrier.wait(timeout=5)
            results[tag] = dict(get_config_factories() or {})
        finally:
            project_runtime_var.reset(token)

    t1 = threading.Thread(target=worker, args=("t1", {"alpha": object()}))
    t2 = threading.Thread(target=worker, args=("t2", {"beta": object()}))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert set(results["t1"].keys()) == {"alpha"}
    assert set(results["t2"].keys()) == {"beta"}


# -- B3 ----------------------------------------------------------------------


def test_explicit_project_root_beats_stale_abt_project_root_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``provider_dirs_for_active_project(project_root=...)`` must use the explicit arg.

    We patch the low-level ``package_provider_directories`` so we can observe *which*
    root the caller forwarded — the env var must be ignored when the arg is supplied.
    """
    from abt.packages import discovery as pkg_discovery

    real_root = (tmp_path / "real").resolve()
    real_root.mkdir()
    stale_root = (tmp_path / "stale").resolve()
    stale_root.mkdir()
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(stale_root))

    seen: list[Path] = []
    monkeypatch.setattr(
        pkg_discovery,
        "package_provider_directories",
        lambda root: seen.append(root) or [],
    )

    pkg_discovery.provider_dirs_for_active_project(project_root=real_root)
    pkg_discovery.provider_dirs_for_active_project()

    assert seen[0] == real_root, "explicit project_root must win over ABT_PROJECT_ROOT"
    assert seen[1] == stale_root, "env var is the documented fallback"


# -- A2 ----------------------------------------------------------------------


def _context_key(**overrides: object) -> str:
    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=True,
    )
    kwargs.update(overrides)
    return compile_context_key(**kwargs)


def test_partial_parse_hit_returns_same_manifest(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    project_root = tmp_path / "proj"
    project_root.mkdir()

    ck = _context_key()
    original = _one_agent_manifest("foo")
    write_cached_manifest(workspace, project_root, context_key=ck, manifest=original)

    cached = read_cached_manifest(workspace, project_root, context_key=ck)

    assert cached is not None
    assert set(cached.agents) == {"foo"}


def test_partial_parse_miss_on_context_key_mismatch(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_cached_manifest(workspace, workspace, context_key="abc123", manifest=_one_agent_manifest())

    assert read_cached_manifest(workspace, workspace, context_key="zzz999") is None


def test_partial_parse_disabled_via_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_cached_manifest(workspace, workspace, context_key="abc", manifest=_one_agent_manifest())

    monkeypatch.setenv("ABT_PARTIAL_PARSE", "0")
    assert read_cached_manifest(workspace, workspace, context_key="abc") is None


def test_partial_parse_miss_on_schema_version_mismatch(tmp_path: Path) -> None:
    """Cache is invalidated when SCHEMA_VERSION changes between releases."""
    import json

    workspace = tmp_path / "ws"
    workspace.mkdir()
    write_cached_manifest(workspace, workspace, context_key="abc", manifest=_one_agent_manifest())

    meta_path = workspace / "target" / "partial_parse.meta.json"
    meta = json.loads(meta_path.read_text())
    meta["schema_version"] = "v_stale"
    meta_path.write_text(json.dumps(meta))

    assert read_cached_manifest(workspace, workspace, context_key="abc") is None


def test_cache_meta_stores_per_file_content_hashes(tmp_path: Path) -> None:
    """write_cached_manifest stores per-file SHA256 hashes for change detection."""
    import json

    workspace = tmp_path / "ws"
    workspace.mkdir()
    agents_dir = workspace / "agents"
    agents_dir.mkdir()
    (agents_dir / "foo.md").write_text("hello")
    (agents_dir / "bar.md").write_text("world")

    write_cached_manifest(workspace, workspace, context_key="xyz", manifest=_one_agent_manifest())

    meta_path = workspace / "target" / "partial_parse.meta.json"
    meta = json.loads(meta_path.read_text())
    file_hashes = meta.get("files", {})
    assert "agents/foo.md" in file_hashes, "per-file hash should be stored"
    assert "agents/bar.md" in file_hashes, "per-file hash should be stored"
    assert len(file_hashes["agents/foo.md"]) == 64, "should be full SHA256 hex"


def test_partial_parse_miss_on_source_file_content_change(tmp_path: Path) -> None:
    """A source file edit must miss the cache even when nothing else changed."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    agents_dir = workspace / "agents"
    agents_dir.mkdir()
    (agents_dir / "foo.md").write_text("hello")

    ck = _context_key()
    write_cached_manifest(workspace, workspace, context_key=ck, manifest=_one_agent_manifest())
    assert read_cached_manifest(workspace, workspace, context_key=ck) is not None

    (agents_dir / "foo.md").write_text("changed!")
    assert read_cached_manifest(workspace, workspace, context_key=ck) is None


def test_partial_parse_never_serves_data_written_under_another_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``abt watch`` dispatches with different keys interleave as A.data, B.data, B.meta, A.meta."""
    import abt.artifacts.partial_parse as partial_parse

    workspace = tmp_path / "ws"
    workspace.mkdir()
    key_a, key_b = _context_key(compile_selector="a"), _context_key(compile_selector="b")
    real_replace = os.replace
    replaced: list[Path] = []

    def other_dispatch_lands_between_the_replaces(src: object, dst: object) -> None:
        real_replace(src, dst)
        replaced.append(Path(str(dst)))
        if len(replaced) == 1:
            write_cached_manifest(workspace, workspace, context_key=key_b, manifest=_one_agent_manifest("b"))

    monkeypatch.setattr(partial_parse.os, "replace", other_dispatch_lands_between_the_replaces)
    write_cached_manifest(workspace, workspace, context_key=key_a, manifest=_one_agent_manifest("a"))

    cached = read_cached_manifest(workspace, workspace, context_key=key_a)
    assert cached is None or set(cached.agents) == {"a"}


def test_partial_parse_never_serves_data_replaced_while_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writer landing between the reader's meta read and its data read must not poison the hit."""
    import abt.artifacts.partial_parse as partial_parse

    workspace = tmp_path / "ws"
    workspace.mkdir()
    key_a, key_b = _context_key(compile_selector="a"), _context_key(compile_selector="b")
    write_cached_manifest(workspace, workspace, context_key=key_a, manifest=_one_agent_manifest("a"))
    real_walk = partial_parse._walk_and_hash_source_files
    landed = False

    def other_dispatch_lands_mid_read(*args: object, **kwargs: object) -> dict[str, str]:
        nonlocal landed
        files = real_walk(*args, **kwargs)
        if not landed:
            landed = True
            write_cached_manifest(workspace, workspace, context_key=key_b, manifest=_one_agent_manifest("b"))
        return files

    monkeypatch.setattr(partial_parse, "_walk_and_hash_source_files", other_dispatch_lands_mid_read)

    cached = read_cached_manifest(workspace, workspace, context_key=key_a)
    assert cached is None or set(cached.agents) == {"a"}


def test_partial_parse_miss_names_a_meta_without_a_data_digest(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import json
    import logging

    workspace = tmp_path / "ws"
    workspace.mkdir()
    ck = _context_key()
    write_cached_manifest(workspace, workspace, context_key=ck, manifest=_one_agent_manifest())
    meta_path = workspace / "target" / "partial_parse.meta.json"
    meta = json.loads(meta_path.read_text())
    del meta["data_sha256"]
    meta_path.write_text(json.dumps(meta))

    with caplog.at_level(logging.INFO, logger="abt.artifacts.partial_parse"):
        assert read_cached_manifest(workspace, workspace, context_key=ck) is None

    assert "meta has no data digest" in caplog.text


def test_partial_parse_miss_names_a_data_file_that_does_not_match_its_meta(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    workspace = tmp_path / "ws"
    workspace.mkdir()
    ck = _context_key()
    write_cached_manifest(workspace, workspace, context_key=ck, manifest=_one_agent_manifest("a"))
    other = tmp_path / "other"
    other.mkdir()
    write_cached_manifest(other, other, context_key=ck, manifest=_one_agent_manifest("b"))
    (workspace / "target" / "partial_parse.msgpack").write_bytes(
        (other / "target" / "partial_parse.msgpack").read_bytes()
    )

    with caplog.at_level(logging.INFO, logger="abt.artifacts.partial_parse"):
        assert read_cached_manifest(workspace, workspace, context_key=ck) is None

    assert "does not match its meta" in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_partial_parse_files_stay_private_to_the_owner(tmp_path: Path) -> None:
    """The cache holds every resolved context body; the umask default (0644) must not widen it."""
    import stat

    from abt.artifacts.partial_parse import partial_parse_paths

    workspace = tmp_path / "ws"
    workspace.mkdir()
    old_umask = os.umask(0o022)
    try:
        write_cached_manifest(workspace, workspace, context_key=_context_key(), manifest=_one_agent_manifest())
    finally:
        os.umask(old_umask)

    for path in partial_parse_paths(workspace):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_fingerprint_changes_with_live(tmp_path: Path) -> None:
    """A live and an offline compile must produce different cache keys so they don't alias."""
    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        enrich_for_docs=True,
    )
    live = compute_compile_fingerprint(tmp_path, live=True, **kwargs)
    offline = compute_compile_fingerprint(tmp_path, live=False, **kwargs)
    assert live != offline


def test_fingerprint_changes_with_profile_identity(tmp_path: Path) -> None:
    """Switching ``--target`` (different resolved profile) must bust the cache.

    Regression: ``phase_finalize`` bakes the resolved model into
    ``manifest.metadata.default_model``, so sharing a cache key across targets
    would silently serve the wrong model.
    """
    from abt.profiles.models import ProfileTarget

    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=True,
    )
    dev = ProfileTarget(type="bedrock", model_id="claude-haiku", region="eu-central-1")
    prod = ProfileTarget(type="bedrock", model_id="claude-sonnet", region="eu-central-1")

    fp_none = compute_compile_fingerprint(tmp_path, **kwargs)
    fp_dev = compute_compile_fingerprint(tmp_path, profile=dev, **kwargs)
    fp_prod = compute_compile_fingerprint(tmp_path, profile=prod, **kwargs)
    assert fp_dev != fp_prod, "different model_id must produce different fingerprints"
    assert fp_dev != fp_none, "profile-aware and profile-less keys must not alias"


def test_fingerprint_ignores_unrelated_process_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unrelated env mutations must not invalidate the compile fingerprint."""
    (tmp_path / "agents").mkdir()
    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=True,
    )
    baseline = compute_compile_fingerprint(tmp_path, **kwargs)
    monkeypatch.setenv("GITHUB_MCP_TOKEN", "rotated-token-value")
    assert compute_compile_fingerprint(tmp_path, **kwargs) == baseline


def test_fingerprint_tracks_macros_skills_few_shots_tools(tmp_path: Path) -> None:
    """Regression: edits under ``macros/``, ``skills/``, ``few_shots/``, ``tools/``
    must invalidate the cache, like the other compile inputs.
    """
    (tmp_path / "agents").mkdir()
    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=True,
    )
    baseline = compute_compile_fingerprint(tmp_path, **kwargs)
    cases = {
        "macros": tmp_path / "macros",
        "skills": tmp_path / ".abt" / "skills",  # default paths.skills
        "few_shots": tmp_path / "few_shots",
        "tools": tmp_path / "tools",
        "providers": tmp_path / "providers",
    }
    for label, d in cases.items():
        d.mkdir(parents=True, exist_ok=True)
        (d / "touched.txt").write_text(label, encoding="utf-8")
        after = compute_compile_fingerprint(tmp_path, **kwargs)
        assert after != baseline, f"adding a file under {label}/ must change the fingerprint"
        baseline = after


def test_fingerprint_tracks_abt_packages_yml(tmp_path: Path) -> None:
    """Package pins affect compile output (provider code, macros), so changes to
    ``abt_packages.yml`` must invalidate the cache."""
    kwargs = dict(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=True,
        enrich_for_docs=True,
    )
    baseline = compute_compile_fingerprint(tmp_path, **kwargs)
    (tmp_path / "abt_packages.yml").write_text("packages: []\n", encoding="utf-8")
    assert compute_compile_fingerprint(tmp_path, **kwargs) != baseline


def test_sdk_compile_reporter_receives_events(tmp_path: Path) -> None:
    """``abt.sdk.reporting.use_compile_reporter`` gives SDK callers CLI-parity progress hooks."""
    from abt.artifacts import compile_manifest
    from abt.sdk.reporting import CallbackCompileReporter, use_compile_reporter

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "one.md").write_text(
        "---\ndescription: d\n---\n\nYou are one",
        encoding="utf-8",
    )

    events: list[tuple[str, dict]] = []
    rep = CallbackCompileReporter(lambda kind, payload: events.append((kind, payload)))

    # First compile: cache miss + compile_done.
    with use_compile_reporter(rep):
        m1 = compile_manifest(tmp_path)
    kinds_first = [k for k, _ in events]
    assert "cache_miss" in kinds_first
    assert ("compile_done", {"n_agents": len(m1.agents)}) in events

    events.clear()
    # Second compile: cache hit. ``compile_done`` still fires so the
    # (CompileStarted, CompileFinished) pair on the bus is always closed —
    # SDK consumers rely on this to terminate metric spans / progress rows.
    with use_compile_reporter(rep):
        m2 = compile_manifest(tmp_path)
    kinds_second = [k for k, _ in events]
    assert "cache_hit" in kinds_second
    assert "cache_miss" not in kinds_second
    assert ("compile_done", {"n_agents": len(m2.agents)}) in events, (
        f"compile_done must fire on cache hit too; got {events}"
    )

    # Reporter is unsubscribed after the context exits: a compile outside the
    # ``with`` block must not append new events to the list.
    events.clear()
    compile_manifest(tmp_path)
    assert events == [], f"reporter still wired after exit: {events}"


def test_compile_finished_emitted_on_workflow_error(tmp_path: Path) -> None:
    """``CompileFinished`` must fire even when the compile workflow raises.

    The (CompileStarted, CompileFinished) bracket must always be closed so
    EventBus consumers (metric spans, progress rows) never hang.
    """
    from unittest.mock import patch

    from abt.artifacts import compile_manifest
    from abt.contracts.events import (
        CompileFinished,
        CompileStarted,
        EventBus,
        event_bus_scope_cm,
    )

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text("---\ndescription: d\n---\n\nYou", encoding="utf-8")

    started: list[CompileStarted] = []
    finished: list[CompileFinished] = []

    with event_bus_scope_cm(EventBus()) as bus:
        bus.subscribe_type(CompileStarted, started.append)
        bus.subscribe_type(CompileFinished, finished.append)

        with patch(
            "abt.artifacts.compile_workflow.run_compile_workflow",
            side_effect=RuntimeError("workflow exploded"),
        ):
            try:
                compile_manifest(tmp_path, use_partial_parse=False)
            except RuntimeError:
                pass

    assert len(started) == 1, "CompileStarted must have fired once"
    assert len(finished) == 1, "CompileFinished must fire in the finally block even when workflow raises"
    assert finished[0].n_agents == 0, "n_agents should be 0 when compile failed"


def test_sdk_compile_manifest_populates_partial_parse_cache(tmp_path: Path) -> None:
    """``abt.artifacts.compile_manifest`` writes and re-reads ``partial_parse.msgpack``.

    Ensures the SDK entry point gets the A2 perf win without needing to go
    through the CLI ``commands/compile.py`` wrapper.
    """
    from abt.artifacts import compile_manifest
    from abt.artifacts.partial_parse import partial_parse_paths
    from abt.project import ProjectContext

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "solo.md").write_text(
        "---\ndescription: d\n---\n\nYou are solo",
        encoding="utf-8",
    )

    first = compile_manifest(tmp_path)
    ctx = ProjectContext.from_root(tmp_path)
    data_path, meta_path = partial_parse_paths(ctx.workspace)
    assert data_path.is_file(), "first SDK compile must write partial_parse.msgpack"
    assert meta_path.is_file()

    # Second call with identical inputs returns the cached manifest.
    second = compile_manifest(tmp_path)
    assert second.metadata.invocation_id == first.metadata.invocation_id

    # Opting out with ``use_partial_parse=False`` must recompile (new invocation id).
    third = compile_manifest(tmp_path, use_partial_parse=False)
    assert third.metadata.invocation_id != first.metadata.invocation_id


# -- B2 ----------------------------------------------------------------------


def test_manifest_only_load_skips_bootstrap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``load_manifest_file`` reads a manifest file without calling bootstrap."""
    from abt.artifacts.io import write_manifest
    from abt.commands.manifest_file import load_manifest_file

    mf = tmp_path / "manifest.json"
    write_manifest(_one_agent_manifest("solo", project="p"), mf)

    # Sentinel: if bootstrap were invoked it would blow up here. The CLI no
    # longer imports bootstrap_project; all runner prep paths route through
    # the abt.runner.stateless_prep choke point.
    called: list[str] = []

    def _boom(*a: object, **kw: object) -> None:
        called.append("boom")
        raise RuntimeError("bootstrap called!")

    monkeypatch.setattr("abt.runner.stateless_prep.bootstrap_project", _boom)

    manifest, root, tv, _providers = load_manifest_file(
        str(mf),
        str(tmp_path),
        target=None,
        profiles_dir=None,
    )

    assert called == []
    assert set(manifest.agents) == {"solo"}
    assert root == tmp_path.resolve()
    assert isinstance(tv, dict)


def test_manifest_only_load_merges_cli_vars(tmp_path: Path) -> None:
    """``abt run --manifest`` must merge ``--vars`` on top of ``abt.yaml`` vars.

    Regression: the manifest-only path must not drop ``--vars``, or source/retriever templating falls back
    to ``abt.yaml`` and can raise "missing var" errors that the bootstrap path never hits.
    """
    from abt.artifacts.io import write_manifest
    from abt.commands.manifest_file import load_manifest_file

    (tmp_path / "abt.yaml").write_text(
        "name: demo\nvars:\n  shared: from_yaml\n  only_yaml: y\n",
        encoding="utf-8",
    )
    mf = tmp_path / "manifest.json"
    write_manifest(_one_agent_manifest("solo", project="p"), mf)

    _, _, tv, _ = load_manifest_file(
        str(mf),
        str(tmp_path),
        target=None,
        profiles_dir=None,
        cli_vars={"shared": "from_cli", "only_cli": "c"},
    )

    assert tv["shared"] == "from_cli", "CLI vars must win"
    assert tv["only_yaml"] == "y", "abt.yaml-only vars preserved"
    assert tv["only_cli"] == "c", "CLI-only vars included"


def test_partial_parse_hit_rehydrates_context_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache hit must re-materialize ``target/context/`` from the cached manifest.

    Regression guard: removing ``target/context/`` (via ``abt clean`` or a test fixture) between compiles
    must not leave runtime ``content_path`` references dangling, so a cache hit re-runs
    ``_materialize_context_files``.
    """
    # Other tests in the suite may leave ``AGENT_WORKSPACE_DIR`` set, which
    # would redirect ``target/`` outside ``tmp_path`` and mask the assertion.
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    from abt.artifacts import compile_manifest
    from abt.artifacts.models import ContextResource

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\ndescription: d\n---\n\nbody",
        encoding="utf-8",
    )

    first = compile_manifest(tmp_path)
    # Inject a cached manifest whose ``contexts`` require on-disk rehydration.
    # (The compile workflow itself wouldn't normally emit a context here, so we
    # rebuild+re-cache a doctored manifest to exercise the rehydration path.)
    doctored = first.model_copy(
        update={
            "contexts": [
                ContextResource(
                    name="wiki",
                    provider="local",
                    source="stub",
                    content="hello from cache rehydration",
                )
            ]
        }
    )
    from abt.artifacts.partial_parse import (
        compile_context_key,
        write_cached_manifest,
    )
    from abt.exceptions import ProfileError
    from abt.runtime_context import get_profile

    try:
        active_profile = get_profile()
    except ProfileError:
        active_profile = None

    ck = compile_context_key(
        cli_vars=None,
        compile_selector=None,
        compile_prompt_stem=None,
        lazy=None,
        live=False,
        enrich_for_docs=False,
        profile=active_profile,
    )
    write_cached_manifest(tmp_path, tmp_path, context_key=ck, manifest=doctored)

    # Wipe the materialized dir to simulate ``abt clean`` between compiles.
    import shutil

    ctx_dir = tmp_path / "target" / "context"
    if ctx_dir.is_dir():
        shutil.rmtree(ctx_dir)

    compile_manifest(tmp_path)  # should hit cache AND rehydrate files (live defaults to False)
    assert (ctx_dir / "local" / "wiki.md").is_file(), "cache hit must rehydrate context files"


def test_partial_parse_hit_rehydrates_context_dir_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end mirror of the CI regression on ``test_context_path_subdirs``.

    Flow:
      1. Project with a local ``context/*.md`` file referenced from an agent.
      2. ``compile_manifest`` writes ``target/context/local/*.md`` + the
         partial-parse cache.
      3. ``shutil.rmtree(target/context)`` — simulates ``abt clean``,
         ``target`` volume turnover, or another test fixture wiping the dir.
      4. ``compile_manifest`` again: must **cache-hit** (no source changes)
         **and** rematerialize the context files so runtime ``content_path``
         references are not dangling.

    Before the fix, step 4 returned the cached manifest but left
    ``target/context`` missing, which is exactly what the CI job reported.
    """
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)

    from abt.artifacts import compile_manifest

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\n"
        "description: references a local context file\n"
        "---\n\n"
        "{{ context.local('wiki', description='Local context snippet') }}\n",
        encoding="utf-8",
    )
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "wiki.md").write_text("hello\n", encoding="utf-8")

    first = compile_manifest(tmp_path)
    assert any(c.provider == "local" for c in first.contexts), (
        "sanity: the compiled manifest must carry the local context resource"
    )
    ctx_dir = tmp_path / "target" / "context"
    assert (ctx_dir / "local" / "wiki.md").is_file(), "first compile must materialize"

    import shutil

    shutil.rmtree(ctx_dir)
    assert not ctx_dir.exists()

    # Unchanged inputs + existing cache => the second call must hit and still
    # rematerialize the context file.
    second = compile_manifest(tmp_path)
    assert second.metadata.invocation_id == first.metadata.invocation_id, (
        "same inputs must serve the cached manifest, not recompile"
    )
    assert (ctx_dir / "local" / "wiki.md").is_file(), (
        "cache hit must rehydrate target/context/ from the cached manifest"
    )


def test_partial_parse_hit_rehydrates_remote_skills_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cache hit must re-fetch missing ``target/skills/`` entries too.

    Flow mirrors ``test_partial_parse_hit_rehydrates_context_dir_end_to_end``:

      1. Agent declares a remote ``github(...)`` skill; first compile fetches
         it into ``target/skills/github/<slug>/SKILL.md``.
      2. ``shutil.rmtree(target/skills)`` — simulates a fresh/ephemeral run
         workspace or a partial ``target/`` clean.
      3. Recompile with unchanged inputs must **cache-hit** (same invocation_id)
         **and** rematerialize the missing skill directory — before the fix,
         ``run_finalize_phase`` (the only place that fetches remote skills)
         never runs on a cache hit, so the skill silently vanished from the
         agent at runtime with only a WARNING log from ``abt.skills.paths``.
    """
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")

    from abt.artifacts import compile_manifest

    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\ndescription: uses a remote skill\nskills:\n  - github(org/repo/skills/x/SKILL.md@main)\n---\n\nbody\n",
        encoding="utf-8",
    )

    first = compile_manifest(tmp_path)
    skill_path = tmp_path / "target" / "skills" / "github" / "org--repo--x--main" / "SKILL.md"
    assert skill_path.is_file(), "sanity: first compile must fetch+materialize the remote skill"

    import shutil

    shutil.rmtree(tmp_path / "target" / "skills")
    assert not skill_path.exists()

    second = compile_manifest(tmp_path)
    assert second.metadata.invocation_id == first.metadata.invocation_id, (
        "same inputs must serve the cached manifest, not recompile"
    )
    assert skill_path.is_file(), "cache hit must rehydrate missing target/skills/ entries"


# -- A1 ----------------------------------------------------------------------


def test_importing_abt_cli_does_not_pull_heavy_runtime_deps() -> None:
    """``import abt.cli`` must NOT pull in LangChain/LangGraph/deepagents.

    This is the A1 success signal: the CLI boundary is fully decoupled from
    the runtime stack via :pep:`562` lazy exports in :mod:`abt.__init__` and
    :class:`abt.cli._lazy_group.LazyClickGroup` for subcommands. A regression
    here means someone added a top-level ``from abt.core...``/``from abt.runtime...``
    (or similar) to a ``cli/`` or ``commands/`` module.
    """
    code = (
        "import sys; import abt.cli; "
        "bad = sorted(m for m in sys.modules if m.startswith(('langchain_core', 'langgraph', 'deepagents'))); "
        "print('\\n'.join(bad))"
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    leaked = [line for line in out.stdout.splitlines() if line.strip()]
    assert leaked == [], f"abt.cli leaked heavy deps: {leaked}"


def test_runtime_rendering_does_not_import_langgraph() -> None:
    """Pure rendering modules must not pull in LangGraph.

    jinja_rendering and contract_resolver are template/schema resolvers — they
    should stay pure Python + Pydantic. Currently blocked by runtime/__init__.py
    eagerly loading the full runtime stack (including agent_factory→deepagents→langgraph)
    because any submodule import triggers the package __init__.
    """
    code = (
        "import sys; "
        "import abt.runtime.jinja_rendering; "
        "import abt.runtime.contract_resolver; "
        "bad = sorted(m for m in sys.modules if m.startswith(('langgraph',))); "
        "print('\\n'.join(bad))"
    )
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    out = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert out.returncode == 0, out.stderr
    leaked = [line for line in out.stdout.splitlines() if line.strip()]
    assert leaked == [], f"runtime rendering modules leaked langgraph: {leaked}"
