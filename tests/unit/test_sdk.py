from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest

from abt.artifacts.discovery import AgentDiscovery
from abt.exceptions import ManifestError
from abt.sdk import _AGENT_MARKER, agent, extract_agents_from_module


def test_agent_decorator_stamps_metadata() -> None:
    @agent(description="hello")
    def demo():
        """Prompt."""

    assert hasattr(demo, _AGENT_MARKER)
    meta = getattr(demo, _AGENT_MARKER)
    assert meta["description"] == "hello"


def test_extract_agents_from_module_uses_docstring(tmp_path: Path) -> None:
    mod = ModuleType("test_mod")

    @agent(description="desc", tools=[])
    def hello():
        """You are helpful."""

    mod.hello = hello
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert len(nodes) == 1
    assert nodes[0].name == "hello"
    assert nodes[0].system_prompt == "You are helpful."


def test_extract_agents_from_module_uses_dynamic_prompt(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_dyn")

    @agent(description="desc")
    def dynamic():
        return "Dynamic prompt"

    mod.dynamic = dynamic
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert len(nodes) == 1
    assert nodes[0].system_prompt == "Dynamic prompt"


def test_manifest_discovers_python_agents(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "hello.py").write_text(
        "from abt.sdk import agent\n\n@agent(description='d', tools=[])\ndef hello():\n    '''You are hello.'''\n"
    )
    manifest = AgentDiscovery(agents_dir=agents_dir, base_dir=tmp_path)
    nodes = manifest.discover()
    assert "hello" in nodes
    assert nodes["hello"].system_prompt == "You are hello."


def test_resolve_system_prompt_wraps_arbitrary_exception(tmp_path: Path) -> None:
    """Exceptions raised by the agent fn during prompt resolution become ValueError."""
    mod = ModuleType("test_mod_exc")

    @agent(description="desc")
    def broken():
        raise RuntimeError("boom")

    mod.broken = broken
    with pytest.raises(ValueError, match="raised an exception during prompt resolution"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


def test_resolve_system_prompt_wraps_env_missing_exception(tmp_path: Path) -> None:
    """KeyError from missing env var during prompt resolution becomes ValueError."""
    import os

    mod = ModuleType("test_mod_env")

    @agent(description="desc")
    def needs_env():
        return os.environ["__THIS_DOES_NOT_EXIST_ABT_TEST__"]

    mod.needs_env = needs_env
    with pytest.raises(ValueError, match="raised an exception during prompt resolution"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


def test_resolve_system_prompt_rejects_non_string_return(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_badret")

    @agent(description="desc")
    def bad_type():
        return 42

    mod.bad_type = bad_type
    with pytest.raises(ValueError, match="returned int"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


def test_resolve_system_prompt_requires_doc_or_string_return(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_empty")

    @agent(description="desc")
    def empty():
        return None

    mod.empty = empty
    with pytest.raises(ValueError, match="no system prompt"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


def test_extract_agents_variadic_only_uses_dynamic_return(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_var")

    @agent(description="d")
    def star(*_args: object) -> str:
        return "from star"

    mod.star = star
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].system_prompt == "from star"


def test_extract_agents_blank_name_metadata_falls_back_to_function_name(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_name")

    @agent(name="   ", description="d")
    def real_name():
        """Doc."""

    mod.real_name = real_name
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].name == "real_name"


# ---------------------------------------------------------------------------
# Jinja-free contract
# ---------------------------------------------------------------------------


def test_jinja_detection_no_false_positive_on_escaped_braces(tmp_path: Path) -> None:
    """{{}} is a Jinja empty-variable syntax error — not a real expression; should not raise."""
    mod = ModuleType("test_mod_escaped")

    @agent(description="d")
    def safe():
        """Python dicts use { and } braces. Empty {{}} is not a real variable."""

    mod.safe = safe
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].system_prompt.startswith("Python dicts")


def test_jinja_in_docstring_raises(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_jinja_doc")

    @agent(description="bad")
    def jinja_doc():
        """Use {{ 1 + 1 }} here."""

    mod.jinja_doc = jinja_doc
    with pytest.raises(ValueError, match="Jinja expression"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


def test_jinja_in_dynamic_prompt_raises(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_jinja_dyn")

    @agent(description="bad")
    def jinja_dyn():
        return "{{ context.local('file') }}"

    mod.jinja_dyn = jinja_dyn
    with pytest.raises(ValueError, match="Jinja expression"):
        extract_agents_from_module(mod, source_path=tmp_path / "agents.py")


# ---------------------------------------------------------------------------
# Field passthrough
# ---------------------------------------------------------------------------


def test_field_passthrough_activates(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_deps")

    @agent(description="d", activates=["other"])
    def with_deps():
        """Prompt."""

    mod.with_deps = with_deps
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].activates is not None
    assert nodes[0].activates[0].name == "other"


def test_field_passthrough_model_id_and_temperature(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_model")

    @agent(description="d", model_id="claude-opus-4-8", temperature=0.3)
    def with_model():
        """Prompt."""

    mod.with_model = with_model
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].model_id == "claude-opus-4-8"
    assert nodes[0].temperature == pytest.approx(0.3)


def test_field_passthrough_tags_and_skills(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_tags")

    @agent(description="d", tags=["team:infra"], skills=["web-search"])
    def with_tags():
        """Prompt."""

    mod.with_tags = with_tags
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert "team:infra" in (nodes[0].tags or [])
    assert "web-search" in (nodes[0].skills or [])


def test_field_passthrough_on_success_on_failure(tmp_path: Path) -> None:
    mod = ModuleType("test_mod_handlers")

    @agent(description="d", on_success=["AuditHandler"], on_failure=["AuditHandler"])
    def with_handlers():
        """Prompt."""

    mod.with_handlers = with_handlers
    nodes = extract_agents_from_module(mod, source_path=tmp_path / "agents.py")
    assert nodes[0].on_success == ["AuditHandler"]
    assert nodes[0].on_failure == ["AuditHandler"]


def test_manifest_duplicate_between_md_and_py_raises(tmp_path: Path) -> None:
    agents_dir = tmp_path / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "shared.md").write_text("---\ndescription: d\n---\n\nprompt")
    (agents_dir / "other.py").write_text(
        "from abt.sdk import agent\n\n@agent(name='shared', description='d')\ndef something():\n    '''Prompt.'''\n"
    )
    manifest = AgentDiscovery(agents_dir=agents_dir, base_dir=tmp_path)
    with pytest.raises(ManifestError, match="Duplicate agent name"):
        manifest.discover()


# ---------------------------------------------------------------------------
# SDK watch surface (programmatic ``abt watch run``)
# ---------------------------------------------------------------------------


class TestSdkWatch:
    """Tests for abt.sdk.watch.build_watch_runner / watch."""

    def test_lazy_exports_resolve(self) -> None:
        import abt.sdk as sdk

        assert callable(sdk.watch)
        assert callable(sdk.build_watch_runner)
        assert "watch" in sdk.__all__
        assert "build_watch_runner" in sdk.__all__

    def test_requires_selectors_or_all(self) -> None:
        from abt.sdk.watch import build_watch_runner

        with pytest.raises(ValueError, match="watch_all=True"):
            build_watch_runner("/tmp/project")

    def test_activates_profile_before_building_runner(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_watch_runner

        calls: list[str] = []
        mock_activate = MagicMock(side_effect=lambda *a, **k: calls.append("activate"))
        mock_runner_cls = MagicMock(side_effect=lambda *a, **k: calls.append("runner") or MagicMock())

        with (
            patch("abt.runtime_context.activate_project", mock_activate),
            patch("abt.watch.runner.WatchRunner", mock_runner_cls),
        ):
            build_watch_runner("/tmp/project", watch_all=True)

        # Profile env must be published before the runner (whose reconcile
        # compiles and resolves MCP env_var(...) calls) is constructed.
        assert calls == ["activate", "runner"]
        assert mock_activate.call_args.kwargs.get("publish_profile_env") is True

    def test_forwards_all_params_to_runner(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_watch_runner

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.runner.WatchRunner", MagicMock()) as ctor,
        ):
            build_watch_runner(
                "/tmp/project",
                entrypoint_selectors=["wf1"],
                tags=["team:infra"],
                max_concurrent=9,
                cooldown_seconds=7.0,
                reconcile_interval=11.0,
                use_partial_parse=True,
                shutdown_timeout=13.0,
                health_port=8080,
                max_reconcile_failures=5,
            )

        kw = ctor.call_args.kwargs
        assert kw["entrypoint_selectors"] == ["wf1"]
        assert kw["tag_filter"] == ["team:infra"]
        assert kw["max_concurrent"] == 9
        assert kw["cooldown_seconds"] == 7.0
        assert kw["reconcile_interval"] == 11.0
        assert kw["use_partial_parse"] is True
        assert kw["shutdown_timeout"] == 13.0
        assert kw["health_port"] == 8080
        assert kw["max_reconcile_failures"] == 5

    def test_threads_profile_selection_to_runner(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_watch_runner
        from abt.watch.runner import ProfileSelection

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.runner.WatchRunner", MagicMock()) as ctor,
        ):
            build_watch_runner(
                "/tmp/project", watch_all=True, target="prod", profiles_dir="cfg", publish_profile_env=False
            )

        assert ctor.call_args.kwargs["profile"] == ProfileSelection(
            target="prod", profiles_dir="cfg", publish_env=False
        )

    async def test_watch_runs_the_runner(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from abt.sdk.watch import watch

        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)

        with patch("abt.sdk.watch.build_watch_runner", return_value=fake_runner):
            await watch("/tmp/project", watch_all=True)

        fake_runner.run.assert_awaited_once()

    @pytest.mark.parametrize(
        "script",
        [
            # The submodule is imported first, as ``from abt.sdk.watch import worker`` does.
            "import abt.sdk.watch; import abt.sdk as s; assert callable(s.watch); assert s.watch.worker is abt.sdk.watch.worker",
            "import abt.sdk as s; assert callable(s.watch); import abt.sdk.watch as m; assert m.worker is s.watch.worker",
            "import abt.sdk as s; w = s.watch; assert callable(w) and callable(s.watch); assert s.watch.InvokeApiConfig",
        ],
    )
    def test_sdk_watch_is_callable_whichever_way_it_is_reached(self, script: str) -> None:
        """Fresh interpreters: the import order is the whole point, and this process has already chosen one."""
        import subprocess
        import sys

        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr

    async def test_calling_the_module_runs_the_watch_function(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        import abt.sdk as sdk

        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)
        with patch("abt.sdk.watch.build_watch_runner", return_value=fake_runner):
            await sdk.watch("/tmp/project", watch_all=True)

        fake_runner.run.assert_awaited_once()

    def test_watch_export_is_lazy_only(self) -> None:
        """abt.sdk.watch must stay off abt.sdk's static import graph.

        It transitively imports abt.watch.runner -> abt.runner, and abt.sdk is
        imported by abt.artifacts.compile. A static edge (e.g. re-adding watch to
        the TYPE_CHECKING block) would break the import-linter contracts. Guard by
        asserting watch lives only in _LAZY_EXPORTS, not as a real attribute until
        first access.
        """
        import importlib

        sdk = importlib.import_module("abt.sdk")
        assert "watch" in sdk._LAZY_EXPORTS
        assert sdk._LAZY_EXPORTS["watch"] == ("abt.sdk.watch", "watch")
        assert sdk._LAZY_EXPORTS["build_watch_runner"] == ("abt.sdk.watch", "build_watch_runner")


# ---------------------------------------------------------------------------
# SDK triggerer/worker surface (programmatic ``abt watch produce`` / ``abt watch consume``)
# ---------------------------------------------------------------------------


class TestSdkTriggerer:
    """Tests for abt.sdk.watch.build_triggerer_runner / triggerer."""

    def test_lazy_exports_resolve(self) -> None:
        import abt.sdk as sdk

        assert callable(sdk.triggerer)
        assert callable(sdk.build_triggerer_runner)
        assert "triggerer" in sdk.__all__
        assert "build_triggerer_runner" in sdk.__all__

    def test_requires_queue(self) -> None:
        from abt.sdk.watch import build_triggerer_runner

        with pytest.raises(ValueError, match="ABT_WATCH_QUEUE"):
            build_triggerer_runner("/tmp/project", watch_all=True)

    def test_requires_selector_or_all_before_activating_profile(self) -> None:
        """Regression: activate_project() publishes profile env/credentials to
        os.environ by default. A caller that omits both entrypoint_selectors and
        watch_all must fail before that side effect runs — not after — so a
        rejected call never leaks a profile's credentials into the process."""
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_triggerer_runner

        mock_activate = MagicMock()
        with (
            patch("abt.runtime_context.activate_project", mock_activate),
            pytest.raises(ValueError, match="watch_all=True"),
        ):
            build_triggerer_runner("/tmp/project", "redis://x:6379")

        mock_activate.assert_not_called()

    def test_queue_falls_back_to_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_triggerer_runner

        monkeypatch.setenv("ABT_WATCH_QUEUE", "redis://env:6379")
        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.builders.build_triggerer_runner", MagicMock()) as builder,
        ):
            build_triggerer_runner("/tmp/project", watch_all=True)

        assert builder.call_args.args[1] == "redis://env:6379"

    def test_activates_profile_before_building_runner(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_triggerer_runner

        calls: list[str] = []
        mock_activate = MagicMock(side_effect=lambda *a, **k: calls.append("activate"))
        mock_builder = MagicMock(side_effect=lambda *a, **k: calls.append("runner") or MagicMock())

        with (
            patch("abt.runtime_context.activate_project", mock_activate),
            patch("abt.watch.builders.build_triggerer_runner", mock_builder),
        ):
            build_triggerer_runner("/tmp/project", "redis://x:6379", watch_all=True)

        assert calls == ["activate", "runner"]
        assert mock_activate.call_args.kwargs.get("publish_profile_env") is True

    def test_forwards_all_params_to_builder(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_triggerer_runner

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.builders.build_triggerer_runner", MagicMock()) as builder,
        ):
            build_triggerer_runner(
                "/tmp/project",
                "redis://x:6379",
                entrypoint_selectors=["wf1"],
                tags=["team:infra"],
                cooldown_seconds=7.0,
                reconcile_interval=11.0,
                use_partial_parse=True,
                health_port=8080,
                max_reconcile_failures=5,
                replica_group="custom-group",
                lease_seconds=9.0,
                stream_maxlen=500,
            )

        kw = builder.call_args.kwargs
        assert builder.call_args.args[1] == "redis://x:6379"
        assert kw["entrypoint_selectors"] == ["wf1"]
        assert kw["tag_filter"] == ["team:infra"]
        assert kw["cooldown_seconds"] == 7.0
        assert kw["reconcile_interval"] == 11.0
        assert kw["use_partial_parse"] is True
        assert kw["health_port"] == 8080
        assert kw["max_reconcile_failures"] == 5
        assert kw["replica_group"] == "custom-group"
        assert kw["lease_seconds"] == 9.0
        assert kw["stream_maxlen"] == 500

    async def test_triggerer_runs_the_runner(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from abt.sdk.watch import triggerer

        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)

        with patch("abt.sdk.watch.build_triggerer_runner", return_value=fake_runner):
            await triggerer("/tmp/project", "redis://x:6379", watch_all=True)

        fake_runner.run.assert_awaited_once()

    def test_watch_export_is_lazy_only(self) -> None:
        import importlib

        sdk = importlib.import_module("abt.sdk")
        assert "triggerer" in sdk._LAZY_EXPORTS
        assert sdk._LAZY_EXPORTS["triggerer"] == ("abt.sdk.watch", "triggerer")
        assert sdk._LAZY_EXPORTS["build_triggerer_runner"] == ("abt.sdk.watch", "build_triggerer_runner")


class TestSdkWorker:
    """Tests for abt.sdk.watch.build_worker_runner / worker."""

    def test_lazy_exports_resolve(self) -> None:
        import abt.sdk as sdk

        assert callable(sdk.worker)
        assert callable(sdk.build_worker_runner)
        assert "worker" in sdk.__all__
        assert "build_worker_runner" in sdk.__all__

    def test_requires_queue(self) -> None:
        from abt.sdk.watch import build_worker_runner

        with pytest.raises(ValueError, match="ABT_WATCH_QUEUE"):
            build_worker_runner("/tmp/project")

    def test_activates_profile_before_building_runner(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_worker_runner

        calls: list[str] = []
        mock_activate = MagicMock(side_effect=lambda *a, **k: calls.append("activate"))
        mock_builder = MagicMock(side_effect=lambda *a, **k: calls.append("runner") or MagicMock())

        with (
            patch("abt.runtime_context.activate_project", mock_activate),
            patch("abt.watch.builders.build_worker_runner", mock_builder),
        ):
            build_worker_runner("/tmp/project", "redis://x:6379")

        assert calls == ["activate", "runner"]
        assert mock_activate.call_args.kwargs.get("publish_profile_env") is True

    def test_forwards_all_params_to_builder(self) -> None:
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_worker_runner

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.builders.build_worker_runner", MagicMock()) as builder,
        ):
            build_worker_runner(
                "/tmp/project",
                "redis://x:6379",
                max_concurrent=9,
                dispatch_retry_attempts=4,
                shutdown_timeout=13.0,
                health_port=8081,
                worker_id="worker-a",
                acks_late=True,
                max_deliveries=7,
                reclaim_idle_seconds=120.0,
                completed_ttl_seconds=240.0,
                hygiene_interval=45.0,
            )

        kw = builder.call_args.kwargs
        assert builder.call_args.args[1] == "redis://x:6379"
        assert kw["max_concurrent"] == 9
        assert kw["dispatch_retry_attempts"] == 4
        assert kw["shutdown_timeout"] == 13.0
        assert kw["health_port"] == 8081
        assert kw["worker_id"] == "worker-a"
        assert kw["acks_late"] is True
        assert kw["max_deliveries"] == 7
        assert kw["reclaim_idle_seconds"] == 120.0
        assert kw["completed_ttl_seconds"] == 240.0
        assert kw["hygiene_interval"] == 45.0

    async def test_worker_runs_the_runner(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from abt.sdk.watch import worker

        fake_runner = MagicMock()
        fake_runner.run = AsyncMock(return_value=None)

        with patch("abt.sdk.watch.build_worker_runner", return_value=fake_runner):
            await worker("/tmp/project", "redis://x:6379")

        fake_runner.run.assert_awaited_once()

    def test_watch_export_is_lazy_only(self) -> None:
        import importlib

        sdk = importlib.import_module("abt.sdk")
        assert "worker" in sdk._LAZY_EXPORTS
        assert sdk._LAZY_EXPORTS["worker"] == ("abt.sdk.watch", "worker")
        assert sdk._LAZY_EXPORTS["build_worker_runner"] == ("abt.sdk.watch", "build_worker_runner")

    def test_forwards_run_retention_to_the_builder(self) -> None:
        """The reference deployment runs a custom python entrypoint, not `abt watch
        consume` — without this pass-through the whole feature is unreachable there."""
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_worker_runner
        from abt.watch.worker import RunRetentionPolicy

        policy = RunRetentionPolicy(keep=3, max_total_bytes=1024)

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.builders.build_worker_runner", MagicMock()) as builder,
        ):
            build_worker_runner("/tmp/project", "redis://x:6379", run_retention=policy)

        assert builder.call_args.kwargs["run_retention"] is policy

    def test_defaults_to_no_retention(self) -> None:
        """SDK default stays off — the CLI is where the opinionated defaults live, so
        an embedder that never asked for pruning never silently gets it."""
        from unittest.mock import MagicMock, patch

        from abt.sdk.watch import build_worker_runner

        with (
            patch("abt.runtime_context.activate_project", MagicMock()),
            patch("abt.watch.builders.build_worker_runner", MagicMock()) as builder,
        ):
            build_worker_runner("/tmp/project", "redis://x:6379")

        assert builder.call_args.kwargs["run_retention"] is None
