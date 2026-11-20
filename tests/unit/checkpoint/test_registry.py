"""Unit tests for the checkpoint backend registry."""

from __future__ import annotations

import pytest

from abt.checkpoint.registry import (
    _is_backend_like,
    _load_builtins,
    checkpoint_backend,
    get_backend,
    wrap_checkpointer,
)


def test_memory_backend_always_available():
    get_backend("memory")


def test_sqlite_backend_registered():
    get_backend("sqlite")


def test_bedrock_backend_registered():
    get_backend("bedrock_agentcore")


def test_unknown_backend_raises_clear_error():
    with pytest.raises(ValueError, match="Unknown checkpoint backend 'does_not_exist'"):
        get_backend("does_not_exist")


def test_unknown_backend_error_lists_available():
    with pytest.raises(ValueError, match="memory"):
        get_backend("does_not_exist")


def test_checkpoint_backend_decorator_stamps_and_rebinds_class():
    """Decorating a class instantiates it (no-arg) and rebinds the name to the instance."""

    @checkpoint_backend("test_dummy_class")
    class _DummyBackend:
        async def build(self, *, spec_config, workspace_dir):
            pass

        def extra_configurable(self, spec_config):
            return {}

    assert not isinstance(_DummyBackend, type)
    assert _DummyBackend.__abt_checkpoint_backend_name__ == "test_dummy_class"


def test_checkpoint_backend_decorator_stamps_instance_in_place():
    class _InstanceBackend:
        async def build(self, *, spec_config, workspace_dir):
            pass

        def extra_configurable(self, spec_config):
            return {}

    instance = _InstanceBackend()
    result = checkpoint_backend("test_instance")(instance)

    assert result is instance
    assert instance.__abt_checkpoint_backend_name__ == "test_instance"


def test_checkpoint_backend_resolvable_via_providers_dir(tmp_path):
    """A project-local providers/*.py file using @checkpoint_backend is discovered by get_backend."""
    (tmp_path / "local_backend.py").write_text(
        """
from abt.checkpoint import checkpoint_backend


@checkpoint_backend("local_test_backend")
class LocalBackend:

    async def build(self, *, spec_config, workspace_dir):
        raise NotImplementedError

    def extra_configurable(self, spec_config):
        return {}
"""
    )

    get_backend("local_test_backend", providers_dir=tmp_path)


def test_get_backend_defaults_providers_dir_to_active_project(tmp_path, monkeypatch):
    """Without an explicit providers_dir, get_backend() must still find a project-local
    backend under ABT_PROJECT_ROOT/providers — this is the real path every actual
    caller (resolve_checkpointer, orchestrator's get_backend(spec.backend)) uses.
    """
    providers = tmp_path / "providers"
    providers.mkdir()
    (providers / "default_dir_backend.py").write_text(
        """
from abt.checkpoint import checkpoint_backend


@checkpoint_backend("default_dir_test_backend")
class DefaultDirBackend:

    async def build(self, *, spec_config, workspace_dir):
        raise NotImplementedError

    def extra_configurable(self, spec_config):
        return {}
"""
    )
    monkeypatch.delenv("ABT_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))

    get_backend("default_dir_test_backend")


def test_load_builtins_returns_three_backends():
    builtins = _load_builtins()
    assert "memory" in builtins
    assert "sqlite" in builtins
    assert "bedrock_agentcore" in builtins


class TestIsBackendLikeRejectsBareClasses:
    """Regression: discover_entrypoint_plugins/discover_project_plugins do not
    auto-instantiate (only the @checkpoint_backend decorator does). An undecorated
    class registered directly as an entry point would structurally pass an
    instance-shaped check (unbound methods are still callable) but crash later with
    a missing `self` when .build(spec_config=..., workspace_dir=...) is actually called.
    """

    def test_bare_class_rejected(self):
        class _BareBackend:
            async def build(self, *, spec_config, workspace_dir):
                pass

            def extra_configurable(self, spec_config):
                return {}

        assert _is_backend_like(_BareBackend) is False
        assert _is_backend_like(_BareBackend()) is True

    def test_bare_class_entry_point_not_discovered(self):
        """End-to-end: an entry point pointing directly at an undecorated class
        must not resolve — it must be rejected at discovery, not crash at build()."""
        from unittest.mock import MagicMock, patch

        class _BareBackend:
            async def build(self, *, spec_config, workspace_dir):
                pass

            def extra_configurable(self, spec_config):
                return {}

        ep = MagicMock()
        ep.name = "bare_ep_test"
        ep.load.return_value = _BareBackend  # the class itself, never instantiated

        with patch(
            "abt.contracts.registry.entrypoints_snapshot",
            return_value={"abt.checkpoint_backends": [ep]},
        ):
            with pytest.raises(ValueError, match="Unknown checkpoint backend"):
                get_backend("bare_ep_test")


class TestWrapCheckpointer:
    """wrap_checkpointer lets a real LangGraph checkpointer factory be registered
    with no hand-written backend class."""

    async def test_wraps_a_real_langgraph_checkpointer(self, tmp_path):
        pytest.importorskip("langgraph.checkpoint.sqlite", reason="optional checkpoint-sqlite extra not installed")
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        backend = wrap_checkpointer(
            "sqlite_v2_test",
            lambda spec_config: AsyncSqliteSaver.from_conn_string(spec_config["path"]),
        )
        async with backend.build(spec_config={"path": str(tmp_path / "t.sqlite")}, workspace_dir=None) as saver:
            assert isinstance(saver, AsyncSqliteSaver)

    def test_wrapped_checkpointer_is_discoverable_via_providers_dir(self, tmp_path):
        pytest.importorskip("langgraph.checkpoint.sqlite", reason="optional checkpoint-sqlite extra not installed")
        (tmp_path / "sqlite_v2.py").write_text(
            "from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver\n"
            "from abt.checkpoint import wrap_checkpointer\n\n"
            "sqlite_v2_backend = wrap_checkpointer(\n"
            '    "sqlite_v2_disc_test",\n'
            '    lambda spec_config: AsyncSqliteSaver.from_conn_string(spec_config["path"]),\n'
            ")\n",
            encoding="utf-8",
        )
        get_backend("sqlite_v2_disc_test", providers_dir=tmp_path)

    def test_extra_configurable_forwarded(self):
        backend = wrap_checkpointer(
            "extra_config_test",
            lambda spec_config: None,  # not exercised in this test
            extra_configurable=lambda spec_config: {"ttl": spec_config.get("ttl_seconds", 0)},
        )
        assert backend.extra_configurable({"ttl_seconds": 604800}) == {"ttl": 604800}

    def test_extra_configurable_defaults_to_empty(self):
        backend = wrap_checkpointer("no_extra_config_test", lambda spec_config: None)
        assert backend.extra_configurable({}) == {}
