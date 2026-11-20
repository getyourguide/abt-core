"""Unit tests for the :mod:`abt.core.handlers` package."""

from __future__ import annotations

import asyncio
import re
import textwrap
from pathlib import Path
from typing import Any

import pytest

from abt.context import VarCallable
from abt.contracts.handlers import HandlerUseSiteRef
from abt.core.handlers.discovery import discover_handlers
from abt.core.handlers.dispatcher import (
    HandlerDispatcher,
    HandlerDispatchPlan,
    PreparedHandlerInvocation,
)
from abt.core.handlers.kwargs import (
    kwargs_hash_for,
    render_use_site_kwargs,
    validate_use_site,
)
from abt.core.handlers.merge import merge_chain
from abt.core.handlers.refs import HandlerRefDecl, parse_handler_ref_list
from abt.core.handlers.registry import describe_init_signature
from abt.exceptions import AbtError, ManifestError
from abt.sdk import Handler

# ---------------------------------------------------------------------------
# refs.parse_handler_ref_list
# ---------------------------------------------------------------------------


class TestParseHandlerRefList:
    def test_none_returns_empty(self) -> None:
        assert parse_handler_ref_list(None, site_label="agents/a.md") == []

    def test_bare_string_is_zero_kwargs(self) -> None:
        out = parse_handler_ref_list(["AuditHandler"], site_label="agents/a.md")
        assert out == [HandlerRefDecl(class_name="AuditHandler", kwargs={})]

    def test_single_key_mapping_captures_kwargs(self) -> None:
        out = parse_handler_ref_list(
            [{"Slack": {"channel": "#foo", "emoji": ":x:"}}],
            site_label="agents/a.md",
        )
        assert out == [HandlerRefDecl(class_name="Slack", kwargs={"channel": "#foo", "emoji": ":x:"})]

    def test_mapping_with_null_body_is_no_kwargs(self) -> None:
        out = parse_handler_ref_list([{"Audit": None}], site_label="agents/a.md")
        assert out == [HandlerRefDecl(class_name="Audit", kwargs={})]

    def test_non_list_raises(self) -> None:
        with pytest.raises(ManifestError) as exc:
            parse_handler_ref_list({"oops": 1}, site_label="x")
        assert exc.value.code == "E_HANDLER_INVALID"

    def test_multikey_mapping_raises(self) -> None:
        with pytest.raises(ManifestError) as exc:
            parse_handler_ref_list([{"A": {}, "B": {}}], site_label="x")
        assert exc.value.code == "E_HANDLER_INVALID"

    def test_empty_string_raises(self) -> None:
        with pytest.raises(ManifestError) as exc:
            parse_handler_ref_list([""], site_label="x")
        assert exc.value.code == "E_HANDLER_INVALID"

    def test_non_mapping_body_raises(self) -> None:
        with pytest.raises(ManifestError) as exc:
            parse_handler_ref_list([{"A": 123}], site_label="x")
        assert exc.value.code == "E_HANDLER_INVALID"


# ---------------------------------------------------------------------------
# registry.describe_init_signature
# ---------------------------------------------------------------------------


class _HandlerNoInit(Handler):
    def run(self, **context: Any) -> None: ...


class _HandlerRequiredKw(Handler):
    def __init__(self, *, channel: str, emoji: str = ":x:") -> None:
        self.channel = channel
        self.emoji = emoji

    def run(self, **context: Any) -> None: ...


class _HandlerVarKw(Handler):
    def __init__(self, **opts: Any) -> None:
        self.opts = opts

    def run(self, **context: Any) -> None: ...


def test_describe_init_no_init() -> None:
    params, var_kw = describe_init_signature(_HandlerNoInit)
    assert params == ()
    assert var_kw is False


def test_describe_init_required_and_optional() -> None:
    params, var_kw = describe_init_signature(_HandlerRequiredKw)
    names = [p.name for p in params]
    assert names == ["channel", "emoji"]
    assert params[0].required is True
    assert params[1].required is False
    assert params[1].default_repr == "':x:'"
    assert var_kw is False


def test_describe_init_var_kwargs() -> None:
    params, var_kw = describe_init_signature(_HandlerVarKw)
    assert params == ()
    assert var_kw is True


# ---------------------------------------------------------------------------
# kwargs.validate_use_site
# ---------------------------------------------------------------------------


def _registry_with(cls: type[Handler]) -> Any:
    from abt.core.handlers.registry import DiscoveredHandler, HandlerRegistry

    init_sig, var_kw = describe_init_signature(cls)
    reg = HandlerRegistry()
    reg.entries[cls.__name__] = DiscoveredHandler(
        class_name=cls.__name__,
        handler_cls=cls,
        file_path=Path("hooks/_test.py"),
        module_path="_abt_hooks._test",
        is_async_run=asyncio.iscoroutinefunction(cls.run),
        init_signature=init_sig,
        accepts_var_keyword=var_kw,
        source_hash="deadbeef",
    )
    return reg


class TestValidateUseSite:
    def test_unknown_class_raises(self) -> None:
        reg = _registry_with(_HandlerRequiredKw)
        with pytest.raises(ManifestError) as exc:
            validate_use_site(
                HandlerRefDecl(class_name="Nope", kwargs={}),
                registry=reg,
                site_label="agents/a.md",
                event="on_success",
                index=0,
                var_callable=None,
            )
        assert exc.value.code == "E_HANDLER_UNKNOWN"

    def test_missing_required_kwarg_raises(self) -> None:
        reg = _registry_with(_HandlerRequiredKw)
        with pytest.raises(ManifestError) as exc:
            validate_use_site(
                HandlerRefDecl(class_name="_HandlerRequiredKw", kwargs={}),
                registry=reg,
                site_label="agents/a.md",
                event="on_success",
                index=0,
                var_callable=None,
            )
        assert exc.value.code == "E_HANDLER_MISSING_KWARG"

    def test_unknown_kwarg_raises(self) -> None:
        reg = _registry_with(_HandlerRequiredKw)
        with pytest.raises(ManifestError) as exc:
            validate_use_site(
                HandlerRefDecl(class_name="_HandlerRequiredKw", kwargs={"channel": "#a", "bogus": 1}),
                registry=reg,
                site_label="agents/a.md",
                event="on_success",
                index=0,
                var_callable=None,
            )
        assert exc.value.code == "E_HANDLER_INVALID_KWARG"

    def test_var_kwargs_accepts_anything(self) -> None:
        reg = _registry_with(_HandlerVarKw)
        validated = validate_use_site(
            HandlerRefDecl(class_name="_HandlerVarKw", kwargs={"any": 1, "thing": "ok"}),
            registry=reg,
            site_label="x",
            event="on_success",
            index=0,
            var_callable=None,
        )
        assert validated.kwargs_rendered == {"any": 1, "thing": "ok"}

    def test_happy_path_computes_hash(self) -> None:
        reg = _registry_with(_HandlerRequiredKw)
        validated = validate_use_site(
            HandlerRefDecl(class_name="_HandlerRequiredKw", kwargs={"channel": "#foo"}),
            registry=reg,
            site_label="x",
            event="on_success",
            index=0,
            var_callable=None,
        )
        assert validated.class_name == "_HandlerRequiredKw"
        assert validated.kwargs_rendered == {"channel": "#foo"}
        assert len(validated.kwargs_hash) == 16


def test_env_var_kwarg_stays_unrendered_in_compiled_use_site(monkeypatch: pytest.MonkeyPatch) -> None:
    """The manifest is committed and served, so a secret env value must not be frozen into it."""
    monkeypatch.setenv("HANDLER_TEST_TOKEN", "fake-secret-value")
    validated = validate_use_site(
        HandlerRefDecl(class_name="_HandlerVarKw", kwargs={"token": "{{ env_var('HANDLER_TEST_TOKEN') }}"}),
        registry=_registry_with(_HandlerVarKw),
        site_label="x",
        event="on_success",
        index=0,
        var_callable=VarCallable({}),
    )
    assert validated.kwargs_rendered == {"token": "{{ env_var('HANDLER_TEST_TOKEN') }}"}
    assert validated.deferred_kwargs == ("token",)


def test_aliased_env_var_kwarg_is_deferred_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HANDLER_TEST_TOKEN", "fake-secret-value")
    template = "{% set get = env_var %}{{ get('HANDLER_TEST_TOKEN') }}"
    validated = validate_use_site(
        HandlerRefDecl(class_name="_HandlerVarKw", kwargs={"token": template}),
        registry=_registry_with(_HandlerVarKw),
        site_label="x",
        event="on_success",
        index=0,
        var_callable=VarCallable({}),
    )
    assert validated.kwargs_rendered == {"token": template}
    assert validated.deferred_kwargs == ("token",)


def test_validate_kwargs_is_left_to_runtime_when_a_kwarg_is_deferred() -> None:
    """The hook would see the template, not the value, and could reject a valid one."""

    class _HttpsOnly(Handler):
        @classmethod
        def validate_kwargs(cls, kwargs: dict[str, Any]) -> None:
            if not kwargs["url"].startswith("https://"):
                raise ValueError("url must be https")

        def __init__(self, *, url: str) -> None:
            self.url = url

        def run(self, **context: Any) -> None: ...

    def _validate(url: str) -> Any:
        return validate_use_site(
            HandlerRefDecl(class_name="_HttpsOnly", kwargs={"url": url}),
            registry=_registry_with(_HttpsOnly),
            site_label="x",
            event="on_success",
            index=0,
            var_callable=VarCallable({}),
        )

    assert _validate("{{ env_var('HANDLER_TEST_URL') }}").deferred_kwargs == ("url",)
    with pytest.raises(ManifestError, match="url must be https"):
        _validate("http://hook.example")


def test_render_use_site_kwargs_passthrough_when_no_var_callable() -> None:
    raw = {"a": "{{ var('missing') }}", "b": 5}
    assert render_use_site_kwargs(raw, var_callable=None) == raw


def test_kwargs_hash_stable_across_key_order() -> None:
    assert kwargs_hash_for({"a": 1, "b": 2}) == kwargs_hash_for({"b": 2, "a": 1})


# ---------------------------------------------------------------------------
# merge.merge_chain
# ---------------------------------------------------------------------------


def _ref(name: str, kwargs_hash: str = "") -> HandlerUseSiteRef:
    return HandlerUseSiteRef(class_name=name, kwargs_hash=kwargs_hash)


class TestMergeChain:
    def test_empty_chains_return_empty(self) -> None:
        assert merge_chain() == ()
        assert merge_chain((), [], site_label="x") == ()

    def test_preserves_source_order(self) -> None:
        out = merge_chain([_ref("A", "1")], [_ref("B", "2"), _ref("C", "3")])
        assert [r.class_name for r in out] == ["A", "B", "C"]

    def test_dedup_on_same_class_and_hash(self) -> None:
        out = merge_chain([_ref("A", "1")], [_ref("A", "1"), _ref("A", "2")])
        assert [(r.class_name, r.kwargs_hash) for r in out] == [("A", "1"), ("A", "2")]

    def test_same_class_different_hash_keeps_both(self) -> None:
        out = merge_chain([_ref("A", "1"), _ref("A", "2")])
        assert len(out) == 2


# ---------------------------------------------------------------------------
# discovery.discover_handlers
# ---------------------------------------------------------------------------


def _write_handler_file(root: Path, name: str, body: str) -> Path:
    path = root / name
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


class TestDiscoverHandlers:
    def test_missing_dir_returns_empty(self, tmp_path: Path) -> None:
        result = discover_handlers(tmp_path / "nope")
        # Only builtins registered when project hooks dir missing
        assert "UploadArtifacts" in result.registry
        assert result.import_errors == []

    def test_registers_hook_subclasses(self, tmp_path: Path) -> None:
        _write_handler_file(
            tmp_path,
            "audit.py",
            """\
            from abt.sdk import Handler

            class AuditHandler(Handler):
                def run(self, **context):
                    pass
            """,
        )
        result = discover_handlers(tmp_path)
        assert "AuditHandler" in result.registry
        assert "UploadArtifacts" in result.registry
        entry = result.registry["AuditHandler"]
        assert entry.is_async_run is False

    def test_duplicate_class_name_raises(self, tmp_path: Path) -> None:
        body = """\
            from abt.sdk import Handler

            class DupHandler(Handler):
                def run(self, **context):
                    pass
        """
        _write_handler_file(tmp_path, "a.py", body)
        _write_handler_file(tmp_path, "b.py", body)
        with pytest.raises(ManifestError) as exc:
            discover_handlers(tmp_path)
        assert exc.value.code == "E_HANDLER_DUPLICATE"

    def test_import_errors_are_recoverable(self, tmp_path: Path) -> None:
        _write_handler_file(
            tmp_path,
            "broken.py",
            """\
            raise RuntimeError("boom at import")
            """,
        )
        _write_handler_file(
            tmp_path,
            "ok.py",
            """\
            from abt.sdk import Handler

            class OkHandler(Handler):
                def run(self, **context):
                    pass
            """,
        )
        result = discover_handlers(tmp_path)
        assert "OkHandler" in result.registry
        assert len(result.import_errors) == 1
        assert result.import_errors[0].code == "E_HANDLER_IMPORT_FAILED"

    def test_detects_async_run(self, tmp_path: Path) -> None:
        _write_handler_file(
            tmp_path,
            "async_hook.py",
            """\
            from abt.sdk import Handler

            class AsyncHandler(Handler):
                async def run(self, **context):
                    pass
            """,
        )
        result = discover_handlers(tmp_path)
        assert result.registry["AsyncHandler"].is_async_run is True

    def test_captures_class_docstring(self, tmp_path: Path) -> None:
        """Discovered hooks expose their class docstring for docs rendering."""
        _write_handler_file(
            tmp_path,
            "documented.py",
            """\
            from abt.sdk import Handler

            class DocumentedHandler(Handler):
                \"\"\"Post a friendly greeting.

                Extra paragraph with details.
                \"\"\"
                def run(self, **context):
                    pass
            """,
        )
        result = discover_handlers(tmp_path)
        desc = result.registry["DocumentedHandler"].description
        assert desc.startswith("Post a friendly greeting.")
        assert "Extra paragraph with details." in desc

    def test_missing_docstring_yields_empty_description(self, tmp_path: Path) -> None:
        _write_handler_file(
            tmp_path,
            "plain.py",
            """\
            from abt.sdk import Handler

            class PlainHandler(Handler):
                def run(self, **context):
                    pass
            """,
        )
        result = discover_handlers(tmp_path)
        assert result.registry["PlainHandler"].description == ""


# ---------------------------------------------------------------------------
# dispatcher.HandlerDispatcher
# ---------------------------------------------------------------------------


class _SyncHandler(Handler):
    calls: list[str] = []

    def __init__(self, *, tag: str = "ok") -> None:
        self.tag = tag

    def run(self, **context: Any) -> None:
        _SyncHandler.calls.append(self.tag)


class _RaisingHandler(Handler):
    def run(self, **context: Any) -> None:
        raise RuntimeError("boom")


class _AsyncHandler(Handler):
    calls: list[str] = []

    async def run(self, **context: Any) -> None:
        await asyncio.sleep(0)
        _AsyncHandler.calls.append("async")


class _SlowHandler(Handler):
    async def run(self, **context: Any) -> None:
        await asyncio.sleep(5.0)


def _inv(
    handler: Handler,
    *,
    class_name: str,
    timeout: float | None = 1.0,
    fail_silent: bool = True,
    event: str = "on_success",
    scope: str = "agent",
) -> PreparedHandlerInvocation:
    return PreparedHandlerInvocation(
        class_name=class_name,
        handler=handler,
        context={"event": event, "scope": scope, "run_id": "r1"},
        event=event,  # type: ignore[arg-type]
        scope=scope,  # type: ignore[arg-type]
        timeout_seconds=timeout,
        fail_silent=fail_silent,
    )


class TestHandlerDispatcher:
    def setup_method(self) -> None:
        _SyncHandler.calls = []
        _AsyncHandler.calls = []

    def test_empty_plan_returns_empty(self) -> None:
        records = asyncio.run(HandlerDispatcher().dispatch(HandlerDispatchPlan(invocations=()), fail_fast=False))
        assert records == ()

    def test_serial_happy_path(self) -> None:
        plan = HandlerDispatchPlan(
            invocations=(
                _inv(_SyncHandler(tag="a"), class_name="_SyncHandler"),
                _inv(_AsyncHandler(), class_name="_AsyncHandler"),
            )
        )
        records = asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        assert all(r.ok for r in records)
        assert _SyncHandler.calls == ["a"]
        assert _AsyncHandler.calls == ["async"]

    def test_failure_is_isolated_by_default(self) -> None:
        plan = HandlerDispatchPlan(
            invocations=(
                _inv(_RaisingHandler(), class_name="_RaisingHandler"),
                _inv(_SyncHandler(tag="after"), class_name="_SyncHandler"),
            )
        )
        records = asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        assert [r.ok for r in records] == [False, True]
        assert records[0].error_code == "E_HANDLER_FAILED"
        assert _SyncHandler.calls == ["after"]

    def test_fail_fast_raises_after_all_attempts(self) -> None:
        plan = HandlerDispatchPlan(
            invocations=(
                _inv(_RaisingHandler(), class_name="_RaisingHandler"),
                _inv(_SyncHandler(tag="after"), class_name="_SyncHandler"),
            )
        )
        with pytest.raises(AbtError) as exc:
            asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=True))
        assert exc.value.code == "E_HANDLER_FAILED"
        assert _SyncHandler.calls == ["after"]

    def test_timeout_is_recorded(self) -> None:
        plan = HandlerDispatchPlan(invocations=(_inv(_SlowHandler(), class_name="_SlowHandler", timeout=0.05),))
        records = asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        assert records[0].ok is False
        assert "timeout" in records[0].error_message.lower()

    def test_success_emits_debug_log_line(self, caplog: pytest.LogCaptureFixture) -> None:
        plan = HandlerDispatchPlan(invocations=(_inv(_SyncHandler(tag="ok"), class_name="_SyncHandler"),))
        with caplog.at_level("DEBUG", logger="abt.core.handlers.dispatcher"):
            records = asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        assert records[0].ok is True
        ok_lines = [
            r
            for r in caplog.records
            if r.name == "abt.core.handlers.dispatcher"
            and r.levelname == "DEBUG"
            and "_SyncHandler ok" in r.getMessage()
        ]
        assert len(ok_lines) == 1, caplog.text
        # Carries event/scope/source so the log file is grep-friendly by seam.
        msg = ok_lines[0].getMessage()
        assert "event=on_success" in msg
        assert "scope=agent" in msg
        assert "source=frontmatter" in msg

    def test_failure_emits_warning_log_line(self, caplog: pytest.LogCaptureFixture) -> None:
        plan = HandlerDispatchPlan(invocations=(_inv(_RaisingHandler(), class_name="_RaisingHandler"),))
        with caplog.at_level("DEBUG", logger="abt.core.handlers.dispatcher"):
            asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        warnings = [
            r
            for r in caplog.records
            if r.name == "abt.core.handlers.dispatcher"
            and r.levelname == "WARNING"
            and "_RaisingHandler raised RuntimeError" in r.getMessage()
        ]
        assert len(warnings) == 1, caplog.text

    def test_parallel_records_preserve_invocation_order(self) -> None:
        """Records come back in *invocation order*, not completion order.

        The dispatcher docstring documents this so ``fail_fast`` escalation and
        artifact ordering stay deterministic. ``asyncio.gather`` already
        guarantees it, so we lock the contract with a handler whose completion
        order is the reverse of invocation order.
        """

        class _DelayedHandler(Handler):
            def __init__(self, *, tag: str, delay: float) -> None:
                self.tag = tag
                self.delay = delay

            async def run(self, **context: Any) -> None:
                await asyncio.sleep(self.delay)

        plan = HandlerDispatchPlan(
            invocations=(
                _inv(_DelayedHandler(tag="first", delay=0.05), class_name="First"),
                _inv(_DelayedHandler(tag="second", delay=0.0), class_name="Second"),
            ),
            parallel=True,
        )
        records = asyncio.run(HandlerDispatcher().dispatch(plan, fail_fast=False))
        assert [r.class_name for r in records] == ["First", "Second"]


# ---------------------------------------------------------------------------
# manifest_build.build_project_handlers_config — fail_fast string coercion
# ---------------------------------------------------------------------------


class TestBuildProjectHandlersConfigUnknownKeys:
    """An unknown key under ``config.handlers`` is rejected instead of dropped, so a misspelt hook never silently does nothing."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ({"run_lifecyle": {}}, "config.handlers: unknown key 'run_lifecyle'"),
            ({"agent_defaults": {"on_sucess": []}}, "config.handlers.agent_defaults: unknown key 'on_sucess'"),
            ({"run_lifecycle": {"on_strat": []}}, "config.handlers.run_lifecycle: unknown key 'on_strat'"),
        ],
    )
    def test_unknown_key_at_any_level_is_rejected(self, raw: dict, expected: str) -> None:
        from abt.core.handlers.manifest_build import build_project_handlers_config
        from abt.core.handlers.registry import HandlerRegistry

        with pytest.raises(ValueError, match=re.escape(expected)):
            build_project_handlers_config(raw, registry=HandlerRegistry(), var_callable=None)


class TestUploadArtifactsKeyTemplate:
    def test_default_key_is_project_agent_run(self) -> None:
        from abt.core.handlers.builtins import UploadArtifacts

        key = UploadArtifacts()._resolve_key({"project_name": "proj", "agent_name": "ops", "run_id": "r1"})

        assert key == "proj/ops/r1"

    def test_unknown_placeholder_is_rejected_at_construction(self) -> None:
        from abt.core.handlers.builtins import UploadArtifacts

        with pytest.raises(ValueError, match=re.escape("unknown key placeholder(s) {agnet}")):
            UploadArtifacts(key="{project}/{agnet}/{run_id}")


class TestUploadArtifactsLocalCopy:
    @pytest.mark.parametrize(
        ("destination", "expected"),
        [(None, "target/artifacts"), ("target/failed-artifacts", "target/failed-artifacts")],
    )
    def test_relative_destination_is_project_relative(
        self, tmp_path: Path, destination: str | None, expected: str
    ) -> None:
        from abt.core.handlers.builtins import UploadArtifacts

        run_dir = tmp_path / "target" / "run_results" / "r1"
        run_dir.mkdir(parents=True)
        (run_dir / "run_results.json").write_text("{}", encoding="utf-8")

        UploadArtifacts(type="local", destination=destination).run(
            run_results_dir=str(run_dir), project_name="proj", agent_name="ops", run_id="r1"
        )

        assert (tmp_path / expected / "proj" / "ops" / "r1" / "run_results.json").is_file()


class TestUploadArtifactsCompileCheck:
    """An unknown key placeholder fails at compile, not at dispatch when the handler is built."""

    def test_unknown_placeholder_fails_validate_use_site(self) -> None:
        from abt.core.handlers.builtins import UploadArtifacts

        with pytest.raises(ManifestError) as exc:
            validate_use_site(
                HandlerRefDecl(class_name="UploadArtifacts", kwargs={"key": "{project}/{agnet}/{run_id}"}),
                registry=_registry_with(UploadArtifacts),
                site_label="agents/a.md",
                event="on_success",
                index=0,
                var_callable=None,
            )
        assert exc.value.code == "E_HANDLER_INVALID_KWARG"
        assert "{agnet}" in str(exc.value)

    def test_default_key_passes_validate_use_site(self) -> None:
        from abt.core.handlers.builtins import UploadArtifacts

        site = validate_use_site(
            HandlerRefDecl(class_name="UploadArtifacts", kwargs={}),
            registry=_registry_with(UploadArtifacts),
            site_label="agents/a.md",
            event="on_success",
            index=0,
            var_callable=None,
        )
        assert site.class_name == "UploadArtifacts"


class TestBuildProjectHandlersConfigFailFast:
    """``fail_fast`` in ``config.handlers:`` must honour the model validator's
    string coercion so ``"false"`` / ``"no"`` map to ``False`` — wrapping the
    raw YAML value in ``bool()`` before the validator would silently flip them.
    """

    @staticmethod
    def _empty_registry():
        from abt.core.handlers.registry import HandlerRegistry

        return HandlerRegistry()

    @pytest.mark.parametrize(
        ("raw_value", "expected"),
        [
            ("false", False),
            ("FALSE", False),
            ("no", False),
            ("off", False),
            (0, False),
            (False, False),
            ("true", True),
            ("yes", True),
            (1, True),
            (True, True),
        ],
    )
    def test_string_and_int_forms_coerce_correctly(self, raw_value: Any, expected: bool) -> None:
        from abt.core.handlers.manifest_build import build_project_handlers_config

        cfg = build_project_handlers_config(
            {"fail_fast": raw_value},
            registry=self._empty_registry(),
            var_callable=None,
        )
        assert cfg.fail_fast is expected

    def test_bare_empty_returns_default(self) -> None:
        from abt.core.handlers.manifest_build import build_project_handlers_config

        cfg = build_project_handlers_config(None, registry=self._empty_registry(), var_callable=None)
        assert cfg.fail_fast is False
