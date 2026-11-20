from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from cachetools import TTLCache

from abt.artifacts import AgentResource, ManifestMetadata, WritableManifest


@pytest.fixture(autouse=True)
def _clear_abt_yaml_lru_between_tests() -> None:
    """Process-wide LRU for :func:`abt.project._load_abt_yaml` must not leak across tests.

    Self-hosted CI and retries can otherwise reuse temp dirs or see stale (path, mtime) keys.
    """
    from abt.project import clear_abt_yaml_cache

    clear_abt_yaml_cache()


@pytest.fixture(autouse=True)
def _clear_approval_own_identity_cache() -> None:
    """The process-wide own-identity cache is keyed by config; tests that reuse a config must not share it."""
    from abt.infra.approvals import external_approval

    external_approval._OWN_IDENTITIES_CACHE.clear()


@pytest.fixture(autouse=True)
def _reset_active_runtime_between_tests() -> None:
    """The active manifest/profile/project config live in contextvars; never leak them across tests."""
    from abt.project.context import _active_project_ctx
    from abt.runtime.project_runtime import set_process_default_config_factories, set_process_default_manifest
    from abt.runtime_context import reset_runtime

    _active_project_ctx.set(None)
    reset_runtime()
    set_process_default_manifest(None)
    set_process_default_config_factories(None)


# ``tests/fixtures/stress_project/mcps/*.json`` use
# ``{{ env_var('GITHUB_MCP_TOKEN') }}`` / ``{{ env_var('MONTECARLO_MCP_TOKEN') }}``. Strict MCP
# validation requires literals (not secrets). Unit tests do not load
# ``tests/integration/conftest.py``, so stub here for every test process.
_DUMMY_GITHUB_MCP_TOKEN = "dummy-github-mcp-token-for-integration-tests"
_DUMMY_MONTECARLO_MCP_TOKEN = "dummy-montecarlo-mcp-token-for-integration-tests"


@pytest.fixture(autouse=True)
def _stub_mcp_json_placeholder_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_MCP_TOKEN", _DUMMY_GITHUB_MCP_TOKEN)
    monkeypatch.setenv("MONTECARLO_MCP_TOKEN", _DUMMY_MONTECARLO_MCP_TOKEN)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Start every test without, and leave none behind with, process env that ``abt`` publishes itself.

    ``ProjectContext.apply_env``, ``--workspace`` handling and friends write ``AGENT_WORKSPACE_DIR``,
    ``ABT_PROJECT_ROOT``, ``ABT_CONTRACTS_DIR``, ... straight to ``os.environ`` (not via ``monkeypatch``), so
    a test that drives a CLI command leaked a ``tmp_path`` workspace into every later test: ``AGENT_WORKSPACE_DIR``
    outranks ``project_root``, so those tests silently wrote under another test's directory. The snapshot
    covers the whole ``ABT_*``/``AGENT_*`` namespace so a newly published variable cannot reopen this.

    A hook wrapper, not a fixture: it brackets every fixture's setup *and* teardown, so it restores after
    ``monkeypatch`` has undone its own changes. A fixture restoring first would let ``monkeypatch`` put back
    a value it recorded after a leak (``monkeypatch.setenv(k, os.environ[k])``).
    """
    import os

    def owned() -> dict[str, str]:
        return {k: v for k, v in os.environ.items() if k.startswith(("ABT_", "AGENT_"))}

    before = owned()
    os.environ.pop("AGENT_WORKSPACE_DIR", None)
    try:
        return (yield)
    finally:
        for key in set(owned()) - set(before):
            del os.environ[key]
        os.environ.update(before)


@pytest.fixture(autouse=True)
def _hermetic_abt_stateless_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop process stateless env so runner/CLI tests do not inherit shell values.

    Also covers ``ABT_CHECKPOINT_SQLITE_PATH``: ``abt.commands.chat.state.pin_chat_sqlite_path``
    writes it straight to ``os.environ`` (not via monkeypatch) so a real ``get_settings()``
    consumer downstream sees it, which means a test that invokes the ``chat`` CLI without
    mocking that call would otherwise leak a tmp-path env var and a stale settings cache into
    every test that runs after it in the same process. ``monkeypatch.delenv`` here restores
    "absent" on teardown regardless of what the test under it set directly.

    The teardown ``reset_settings()`` (Finding 7) matters independently of the env restore
    above: ``monkeypatch`` restores ``os.environ`` on teardown, but the cached ``Settings``
    object built *during* the test (from whatever env the test itself set, e.g. a tmp-path
    ``ABT_CHECKPOINT_SQLITE_PATH``) survives teardown until something calls
    ``reset_settings()`` again. Without this, the window between one test's teardown and the
    next test's setup call above has a stale cached ``Settings`` still naming a ``tmp_path``
    that no longer exists (or belongs to a different test) for anything that reads
    ``get_settings()`` before this fixture's own setup half runs again.
    """
    from abt.infra.config.settings import reset_settings

    monkeypatch.delenv("ABT_STATELESS", raising=False)
    monkeypatch.delenv("ABT_ARTIFACT_DIR", raising=False)
    monkeypatch.delenv("ABT_CHECKPOINT_SQLITE_PATH", raising=False)
    reset_settings()
    yield
    reset_settings()


@pytest.fixture(autouse=True)
def _hermetic_abt_mock_external_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub compile-time Confluence/GitHub/S3 fetches unless a test opts out.

    Many tests compile ``tests/fixtures/stress_project``; CI has no org credentials. Tests that must
    exercise the real resolver path call ``monkeypatch.delenv('ABT_MOCK_EXTERNAL_CONTEXT', raising=False)``.
    Opt-in live integration tests do the same before hitting the network.
    """
    monkeypatch.setenv("ABT_MOCK_EXTERNAL_CONTEXT", "1")


@pytest.fixture()
def mcp_registry_isolated(monkeypatch):
    """Isolate module-level MCP registry state for tests that touch it.

    Also stubs ``discover_all_tools`` / ``adiscover_all_tools`` to return an
    empty dict so tests that compile a project containing an ``mcps:`` path don't
    trigger live MCP HTTP probing (or fail with "cannot be used with a running
    event loop" when called from inside an asyncio test). ``prefetch_all_sources``
    is stubbed for the same reason.
    """
    from abt.mcps.registry import mcp_registry

    async def _noop_prefetch(*, timeout_seconds=30.0, only=None) -> None:
        return None

    monkeypatch.setattr(mcp_registry, "discover_all_tools", lambda only=None: {})
    monkeypatch.setattr(mcp_registry, "adiscover_all_tools", lambda only=None: {})
    monkeypatch.setattr(mcp_registry, "prefetch_all_sources", lambda timeout_seconds=30.0, only=None: None)
    monkeypatch.setattr(mcp_registry, "aprefetch_all_sources", _noop_prefetch)

    old_sources = dict(mcp_registry._sources)
    old_cache = dict(mcp_registry._cache) if mcp_registry._cache is not None else None
    old_cache_ttl = mcp_registry._cache_ttl_seconds
    old_semaphores = dict(mcp_registry._source_semaphores)
    mcp_registry.reset()
    yield
    mcp_registry._sources.clear()
    mcp_registry._sources.update(old_sources)
    if old_cache is None:
        mcp_registry._cache = None
    else:
        if mcp_registry._cache is None:
            ttl = old_cache_ttl if old_cache_ttl is not None else 300.0
            mcp_registry._cache = TTLCache(maxsize=1024, ttl=ttl)
        mcp_registry._cache.clear()
        mcp_registry._cache.update(old_cache)
    mcp_registry._cache_ttl_seconds = old_cache_ttl
    mcp_registry._source_semaphores.clear()
    mcp_registry._source_semaphores.update(old_semaphores)


def stub_manifest(agent_names: list[str] | None = None) -> WritableManifest:
    agents = {}
    parent_map: dict[str, list[str]] = {}
    child_map: dict[str, list[str]] = {}
    for name in agent_names or []:
        agents[name] = AgentResource(
            unique_id=f"agent.test.{name}",
            name=name,
            description="d",
            source_path=f"agents/{name}.md",
            system_prompt=f"You are {name}.",
        )
        parent_map[name] = []
        child_map[name] = []
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="test-uuid",
            project_name="test-project",
        ),
        agents=agents,
        parent_map=parent_map,
        child_map=child_map,
        skills=[],
        mcps=[],
        contexts=[],
        test_suites=[],
    )


@pytest.fixture
def abt_project_dirs(tmp_path_factory: pytest.TempPathFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the cwd and ``tmp_path`` valid projects, for tests that drive commands with ``--project-root .`` or a bare tmp dir.

    Commands refuse a project root without ``abt.yaml``.
    """
    cwd = tmp_path_factory.mktemp("cwd_project")
    for root in (cwd, tmp_path):
        (root / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    monkeypatch.chdir(cwd)


@pytest.fixture
def feed_stdin() -> Iterator[Callable[[bytes], None]]:
    """``feed(data)`` makes the process's own stdin (fd 0) a pipe holding *data*, as an operator piping into abt would."""
    saved = os.dup(0)

    def feed(data: bytes) -> None:
        read_fd, write_fd = os.pipe()
        os.write(write_fd, data)
        os.close(write_fd)
        os.dup2(read_fd, 0)
        os.close(read_fd)

    yield feed
    os.dup2(saved, 0)
    os.close(saved)
