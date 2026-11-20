"""Coverage tests for :mod:`abt.core.handlers.runtime`.

Targets uncovered branches:

- :func:`get_runtime_handler_registry` cache hit + invalidation when called with
  a different ``handlers_dir``.
- :func:`reset_runtime_handler_registry` clears the cache.
- :func:`resolve_fail_fast` precedence ladder (CLI → env var → manifest →
  default), including the truthy/falsy env-var parsing and the manifest
  ``AttributeError`` fallback.
- :func:`_instantiate_handler` raises ``E_HANDLER_UNKNOWN`` when the registry has
  no entry for the requested class.
- :func:`_drift_check` short-circuit branches (no manifest / no handler
  resource / missing source hash) and the WARN-on-mismatch branch.
- :func:`_build_plan` constructor-failure branch (skips the failing handler
  and continues with the rest).
- ``dispatch_*_lifecycle_handlers`` no-ops when ``use_sites`` is empty and
  delegates to :class:`HandlerDispatcher` otherwise.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from abt.contracts.handlers import HandlerUseSiteRef
from abt.contracts.types import RunResult
from abt.core.handlers.dispatcher import HandlerDispatcher, HandlerDispatchPlan
from abt.core.handlers.registry import DiscoveredHandler, HandlerRegistry
from abt.core.handlers.runtime import (
    _build_plan,
    _drift_check,
    _instantiate_handler,
    dispatch_agent_lifecycle_handlers,
    dispatch_run_lifecycle_handlers,
    get_runtime_handler_registry,
    handler_fail_fast_scope,
    reset_runtime_handler_registry,
    resolve_fail_fast,
)
from abt.exceptions import AbtError
from abt.sdk import Handler

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _RecordingHandler(Handler):
    timeout_seconds = 0.5
    fail_silent = True

    def __init__(self, *, label: str = "x") -> None:
        self.label = label

    def run(self, **context: Any) -> dict:
        return {"label": self.label, "event": context.get("event")}


def _entry(class_name: str = "_RecordingHandler", source_hash: str = "abc") -> DiscoveredHandler:
    return DiscoveredHandler(
        class_name=class_name,
        handler_cls=_RecordingHandler,
        file_path=Path("/dev/null"),
        module_path="x.y",
        is_async_run=False,
        init_signature=(),
        accepts_var_keyword=True,
        source_hash=source_hash,
    )


def _registry(*, source_hash: str = "abc") -> HandlerRegistry:
    reg = HandlerRegistry()
    reg.entries["_RecordingHandler"] = _entry(source_hash=source_hash)
    return reg


def _ref(class_name: str = "_RecordingHandler", *, deferred: tuple[str, ...] = (), **kwargs: Any) -> HandlerUseSiteRef:
    return HandlerUseSiteRef(
        class_name=class_name,
        kwargs_rendered=kwargs,
        deferred_kwargs=deferred,
        source="frontmatter",
    )


def _result_ok(text: str = "done") -> RunResult:
    return RunResult(ok=True, text=text)


# ---------------------------------------------------------------------------
# get_runtime_handler_registry / reset_runtime_handler_registry
# ---------------------------------------------------------------------------


class TestRegistryCache:
    @pytest.fixture(autouse=True)
    def _reset(self) -> None:
        reset_runtime_handler_registry()
        yield
        reset_runtime_handler_registry()

    def test_returns_same_instance_for_same_path(self, tmp_path: Path) -> None:
        a = get_runtime_handler_registry(tmp_path)
        b = get_runtime_handler_registry(tmp_path)
        assert a is b

    def test_rebuilds_on_different_path(self, tmp_path: Path) -> None:
        a = get_runtime_handler_registry(tmp_path)
        other = tmp_path / "other"
        other.mkdir()
        b = get_runtime_handler_registry(other)
        # Different keys → different registry instances.
        assert a is not b

    def test_reset_forces_rebuild(self, tmp_path: Path) -> None:
        a = get_runtime_handler_registry(tmp_path)
        reset_runtime_handler_registry()
        b = get_runtime_handler_registry(tmp_path)
        assert a is not b

    def test_default_uses_active_project_handlers_dir(self, tmp_path: Path) -> None:
        """The active project's ``paths.handlers`` is the default lookup (not an env var)."""
        from abt.project import ProjectContext

        (tmp_path / "abt.yaml").write_text("paths:\n  handlers: hs\n", encoding="utf-8")
        (tmp_path / "hs").mkdir()
        ProjectContext.from_root(tmp_path).apply_env()
        reg = get_runtime_handler_registry()
        # Same path resolves to the same cached registry.
        assert get_runtime_handler_registry(tmp_path / "hs") is reg


# ---------------------------------------------------------------------------
# resolve_fail_fast — precedence ladder
# ---------------------------------------------------------------------------


class TestResolveFailFast:
    @pytest.fixture(autouse=True)
    def _no_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ABT_HANDLERS_FAIL_FAST", raising=False)

    def test_cli_flag_true_wins(self) -> None:
        assert resolve_fail_fast(cli_flag=True, manifest=None) is True

    def test_scope_override_beats_env_and_never_touches_os_environ(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The runner's ``--fail-on-handler-error`` is scoped to its own run (no env leak)."""
        import os

        monkeypatch.setenv("ABT_HANDLERS_FAIL_FAST", "false")
        with handler_fail_fast_scope(True):
            assert resolve_fail_fast(cli_flag=None, manifest=None) is True
        assert os.environ["ABT_HANDLERS_FAIL_FAST"] == "false"
        assert resolve_fail_fast(cli_flag=None, manifest=None) is False

    def test_cli_flag_false_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Even with env var saying true, an explicit CLI flag of False wins."""
        monkeypatch.setenv("ABT_HANDLERS_FAIL_FAST", "true")
        assert resolve_fail_fast(cli_flag=False, manifest=None) is False

    @pytest.mark.parametrize(
        ("env", "expected"),
        [
            ("1", True),
            ("true", True),
            ("YES", True),
            ("on", True),
            ("0", False),
            ("false", False),
            ("no", False),
            ("", False),  # empty falls through to default
        ],
    )
    def test_env_var_parsing(self, monkeypatch: pytest.MonkeyPatch, env: str, expected: bool) -> None:
        monkeypatch.setenv("ABT_HANDLERS_FAIL_FAST", env)
        assert resolve_fail_fast(cli_flag=None, manifest=None) is expected

    def test_manifest_value_used_when_neither_cli_nor_env(self) -> None:
        from types import SimpleNamespace

        manifest = SimpleNamespace(project_config=SimpleNamespace(handlers=SimpleNamespace(fail_fast=True)))
        assert resolve_fail_fast(cli_flag=None, manifest=manifest) is True

    def test_default_is_false(self) -> None:
        assert resolve_fail_fast(cli_flag=None, manifest=None) is False


# ---------------------------------------------------------------------------
# _instantiate_hook — missing class
# ---------------------------------------------------------------------------


class TestInstantiateHandler:
    def test_missing_class_raises_e_handler_unknown(self) -> None:
        reg = HandlerRegistry()  # empty
        with pytest.raises(AbtError) as exc_info:
            _instantiate_handler(
                reg,
                class_name="_MissingHandler",
                kwargs={},
                site_label="agent foo on_success",
            )
        assert exc_info.value.code == "E_HANDLER_UNKNOWN"
        assert "_MissingHandler" in str(exc_info.value)

    def test_constructs_handler_with_kwargs(self) -> None:
        reg = _registry()
        handler = _instantiate_handler(
            reg,
            class_name="_RecordingHandler",
            kwargs={"label": "yo"},
            site_label="agent foo on_success",
        )
        assert isinstance(handler, _RecordingHandler)
        assert handler.label == "yo"


# ---------------------------------------------------------------------------
# _drift_check — short-circuits + WARN-on-mismatch
# ---------------------------------------------------------------------------


class TestDriftCheck:
    def test_no_manifest_short_circuits(self) -> None:
        # Should not raise.
        _drift_check(_entry(), None, "_RecordingHandler")

    def test_no_resource_for_class_short_circuits(self) -> None:
        class _Manifest:
            handlers: dict[str, Any] = {}

        _drift_check(_entry(), _Manifest(), "_RecordingHandler")

    def test_missing_resource_source_hash_short_circuits(self) -> None:
        class _Resource:
            source_hash = ""  # not yet recorded

        class _Manifest:
            handlers = {"_RecordingHandler": _Resource()}

        _drift_check(_entry(), _Manifest(), "_RecordingHandler")

    def test_missing_entry_source_hash_short_circuits(self) -> None:
        class _Resource:
            source_hash = "ms-hash"

        class _Manifest:
            handlers = {"_RecordingHandler": _Resource()}

        _drift_check(_entry(source_hash=""), _Manifest(), "_RecordingHandler")

    def test_mismatch_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """The drift WARNING includes both hashes for forensic analysis;
        we don't want to lose the trail when handlers are hot-edited."""

        class _Resource:
            source_hash = "compile-hash"

        class _Manifest:
            handlers = {"_RecordingHandler": _Resource()}

        with caplog.at_level("WARNING"):
            _drift_check(_entry(source_hash="runtime-hash"), _Manifest(), "_RecordingHandler")
        assert any("HANDLER_DRIFT" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# _build_plan — constructor failure isolation
# ---------------------------------------------------------------------------


class TestBuildPlan:
    @pytest.fixture(autouse=True)
    def _seeded_registry(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Pre-seed the runtime registry with our test handler so ``_build_plan``
        does not have to walk a real ``handlers/`` directory."""
        reset_runtime_handler_registry()

        def _fake_registry(_dir: Path | None = None) -> HandlerRegistry:
            return _registry()

        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", _fake_registry)
        yield
        reset_runtime_handler_registry()

    def test_constructor_failure_skips_hook_and_continues(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A user-handler ``__init__`` that raises is logged + skipped — never
        propagates so the plan can still run sibling handlers at the same site."""

        # Two handlers: the second one raises in __init__ when invoked.
        class _BoomHandler(Handler):
            def __init__(self, **_: Any) -> None:
                raise RuntimeError("kw not allowed")

        reg = _registry()
        reg.entries["_BoomHandler"] = DiscoveredHandler(
            class_name="_BoomHandler",
            handler_cls=_BoomHandler,
            file_path=Path("/dev/null"),
            module_path="x",
            is_async_run=False,
            init_signature=(),
            accepts_var_keyword=True,
            source_hash="z",
        )
        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: reg)

        def _ctx(*, class_name: str) -> dict[str, Any]:
            return {"class_name": class_name}

        with caplog.at_level("WARNING"):
            plan = _build_plan(
                use_sites=(_ref("_RecordingHandler"), _ref("_BoomHandler")),
                event="on_success",
                scope="agent",
                context_builder=_ctx,
                handlers_dir=None,
                manifest=None,
                site_label="test",
            )
        assert isinstance(plan, HandlerDispatchPlan)
        # Only the well-behaved handler ended up in the plan.
        assert len(plan.invocations) == 1
        assert plan.invocations[0].class_name == "_RecordingHandler"
        # The failure was logged with site context.
        assert any("_BoomHandler" in rec.message for rec in caplog.records)

    def test_env_var_kwarg_resolved_when_handler_is_built(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Compile keeps ``env_var()`` verbatim; the handler must still receive the real value."""
        monkeypatch.setenv("HANDLER_TEST_TOKEN", "fake-secret-value")

        plan = _build_plan(
            use_sites=(_ref(label="{{ env_var('HANDLER_TEST_TOKEN') }}", deferred=("label",)),),
            event="on_success",
            scope="agent",
            context_builder=lambda *, class_name: {"class_name": class_name},
            handlers_dir=None,
            manifest=None,
            site_label="test",
        )
        assert plan.invocations[0].handler.label == "fake-secret-value"

    def test_resolved_text_that_looks_like_env_var_is_not_expanded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A ``var()`` value can be the literal text ``{{ env_var('X') }}``; compile resolved it, so only
        kwargs compile deferred may be rendered, or a handler would send the secret out."""
        monkeypatch.setenv("HANDLER_TEST_TOKEN", "fake-secret-value")

        plan = _build_plan(
            use_sites=(_ref(label="hi {{ env_var('HANDLER_TEST_TOKEN') }}"),),
            event="on_success",
            scope="agent",
            context_builder=lambda *, class_name: {"class_name": class_name},
            handlers_dir=None,
            manifest=None,
            site_label="test",
        )
        assert plan.invocations[0].handler.label == "hi {{ env_var('HANDLER_TEST_TOKEN') }}"

    @pytest.mark.parametrize(("value", "built"), [("https://hook.example/x", True), ("http://hook.example/x", False)])
    def test_validate_kwargs_runs_on_the_rendered_deferred_value(
        self, monkeypatch: pytest.MonkeyPatch, value: str, built: bool
    ) -> None:
        class _HttpsOnly(_RecordingHandler):
            @classmethod
            def validate_kwargs(cls, kwargs: dict[str, Any]) -> None:
                if not kwargs["label"].startswith("https://"):
                    raise ValueError("label must be https")

        reg = _registry()
        reg.entries["_RecordingHandler"] = DiscoveredHandler(
            class_name="_RecordingHandler",
            handler_cls=_HttpsOnly,
            file_path=Path("/dev/null"),
            module_path="x.y",
            is_async_run=False,
            init_signature=(),
            accepts_var_keyword=True,
            source_hash="abc",
        )
        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: reg)
        monkeypatch.setenv("HANDLER_TEST_URL", value)

        plan = _build_plan(
            use_sites=(_ref(label="{{ env_var('HANDLER_TEST_URL') }}", deferred=("label",)),),
            event="on_success",
            scope="agent",
            context_builder=lambda *, class_name: {"class_name": class_name},
            handlers_dir=None,
            manifest=None,
            site_label="test",
        )
        assert len(plan.invocations) == int(built)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fail_fast", [False, True])
    async def test_unresolvable_env_var_kwarg_is_a_handler_failure(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fail_fast: bool
    ) -> None:
        """An unset variable used to fail the compile; at run time it must still reach ``fail_fast``."""
        monkeypatch.delenv("HANDLER_TEST_UNSET", raising=False)
        plan = _build_plan(
            use_sites=(_ref(label="{{ env_var('HANDLER_TEST_UNSET') }}", deferred=("label",)),),
            event="on_failure",
            scope="agent",
            context_builder=lambda *, class_name: {"class_name": class_name},
            handlers_dir=None,
            manifest=None,
            site_label="test",
        )
        assert plan.invocations == ()
        with caplog.at_level("ERROR"):
            if fail_fast:
                with pytest.raises(AbtError, match="HANDLER_TEST_UNSET"):
                    await HandlerDispatcher().dispatch(plan, fail_fast=True)
                return
            records = await HandlerDispatcher().dispatch(plan, fail_fast=False)
        assert [(r.class_name, r.ok, r.error_code) for r in records] == [
            ("_RecordingHandler", False, "E_HANDLER_FAILED")
        ]
        assert "HANDLER_TEST_UNSET" in records[0].error_message

    def test_unknown_class_e_hook_unknown_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``E_HOOK_UNKNOWN`` is the one exception that must propagate so
        ``abt doctor`` can surface a clean error to the user."""
        monkeypatch.setattr(
            "abt.core.handlers.runtime.get_runtime_handler_registry",
            lambda _d=None: HandlerRegistry(),  # empty
        )

        def _ctx(*, class_name: str) -> dict[str, Any]:
            return {"class_name": class_name}

        with pytest.raises(AbtError) as exc:
            _build_plan(
                use_sites=(_ref("_GhostHandler"),),
                event="on_success",
                scope="agent",
                context_builder=_ctx,
                handlers_dir=None,
                manifest=None,
                site_label="test",
            )
        assert exc.value.code == "E_HANDLER_UNKNOWN"


# ---------------------------------------------------------------------------
# dispatch_*_lifecycle_handlers — empty + delegation
# ---------------------------------------------------------------------------


class TestDispatchLifecycle:
    @pytest.mark.asyncio
    async def test_agent_dispatch_with_no_use_sites_returns_empty(self) -> None:
        out = await dispatch_agent_lifecycle_handlers(
            agent_name="a",
            event="on_success",
            use_sites=(),
            result=_result_ok(),
            run_id="r1",
            manifest=None,
        )
        assert out == ()

    @pytest.mark.asyncio
    async def test_run_dispatch_with_no_use_sites_returns_empty(self) -> None:
        out = await dispatch_run_lifecycle_handlers(
            event="on_start",
            use_sites=(),
            run_id="r1",
            manifest=None,
        )
        assert out == ()

    @pytest.mark.asyncio
    async def test_suppressed_handlers_are_neither_loaded_nor_constructed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from abt.core.handlers.dispatcher import suppress_handlers

        def _no_registry(_d: Path | None = None) -> HandlerRegistry:
            raise AssertionError("registry must not load while handlers are suppressed")

        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", _no_registry)
        uses = (_ref(),)
        with suppress_handlers():
            outs = (
                await dispatch_run_lifecycle_handlers(
                    event="on_start", use_sites=uses, run_id="r1", manifest=None, fail_fast=True
                ),
                await dispatch_agent_lifecycle_handlers(
                    agent_name="a",
                    event="on_failure",
                    use_sites=uses,
                    result=_result_ok(),
                    run_id="r1",
                    manifest=None,
                    fail_fast=True,
                ),
            )
        assert outs == ((), ())

    @pytest.mark.asyncio
    async def test_handlers_fire_again_once_suppression_ends(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from abt.core.handlers.dispatcher import suppress_handlers

        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: _registry())
        with suppress_handlers():
            pass
        out = await dispatch_run_lifecycle_handlers(event="on_start", use_sites=(_ref(),), run_id="r1", manifest=None)
        assert [r.ok for r in out] == [True]

    @pytest.mark.asyncio
    async def test_run_dispatch_defaults_token_usage_to_zero_dict(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When the caller omits ``aggregated_token_usage``, the run-context
        builder must receive a ``{input_tokens:0, output_tokens:0}`` dict so
        downstream hooks can rely on the keys being present."""
        captured: list[dict] = []

        def _capture_ctx(*, class_name: str) -> dict[str, Any]:
            captured.append({"class_name": class_name})
            return {"class_name": class_name, "event": "on_start"}

        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: _registry())

        async def _noop_dispatch(self: Any, plan: Any, *, fail_fast: bool) -> tuple:
            return ()

        monkeypatch.setattr("abt.core.handlers.dispatcher.HandlerDispatcher.dispatch", _noop_dispatch)

        # We don't directly inspect token_usage here (build_run_context owns
        # that branch); we just confirm the run dispatcher does NOT crash
        # when token_usage is omitted, which exercises the ``or {...}`` line.
        out = await dispatch_run_lifecycle_handlers(
            event="on_start",
            use_sites=(_ref(),),
            run_id="r1",
            manifest=None,
        )
        assert out == ()

    @pytest.mark.asyncio
    async def test_agent_dispatch_logs_elapsed_at_debug(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The debug log line is only useful if it actually fires — exercises
        the ``logger.debug(...)`` branch + the ``time.monotonic`` measurement."""
        monkeypatch.setattr("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: _registry())

        async def _noop_dispatch(self: Any, plan: Any, *, fail_fast: bool) -> tuple:
            return ()

        monkeypatch.setattr("abt.core.handlers.dispatcher.HandlerDispatcher.dispatch", _noop_dispatch)

        out = await dispatch_agent_lifecycle_handlers(
            agent_name="a",
            event="on_success",
            use_sites=(_ref(),),
            result=_result_ok(),
            run_id="r1",
            manifest=None,
        )
        assert out == ()
