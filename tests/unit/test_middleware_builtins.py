"""Tests for built-in middleware factories."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from abt.middleware.builtins import (
    _code_interpreter_factory,
    _collapse_factory,
    _compaction_factory,
    _loop_detection_factory,
    _model_call_limit_factory,
    _model_retry_factory,
    _progress_tracker_factory,
    _rubric_factory,
    _run_timeout_factory,
    _synthesis_model_factory,
    _token_budget_factory,
    _tool_call_limit_factory,
    _tool_retry_factory,
)
from abt.middleware.registry import FactoryContext, parse_middleware_config


def _call(factory, config, ctx):
    """Invoke *factory* the way build_middleware_stack does: config parsed through its model first."""
    return factory(parse_middleware_config(factory.__abt_middleware_name__, config, factory), ctx)


@pytest.fixture(autouse=True)
def _stub_agent_backend(monkeypatch):
    """The compaction factory builds the agent's backend, which needs an active project; stub it."""
    monkeypatch.setattr("abt.runtime.agent_backend.build_agent_backend", lambda *a, **k: MagicMock(name="backend"))


@pytest.fixture()
def ctx(tmp_path):
    return FactoryContext(
        model_id="test-model",
        model_kwargs=None,
        output_schema=None,
        synthesis_model=None,
        get_model=MagicMock(return_value=MagicMock()),
        run_results_dir=tmp_path,
        workspace_routes=None,
    )


@pytest.fixture()
def ctx_no_model():
    return FactoryContext(model_id=None, get_model=None)


@pytest.fixture()
def ctx_default_model(tmp_path):
    """Agent with no explicit `model:` override — inherits the profile default.

    ``ctx.model_id`` is None here (not "test-model" like ``ctx``), but
    ``ctx.get_model`` is still callable and resolves the profile's default model
    itself, same as the real ``get_model()``/``create_model()`` choke point.
    """
    return FactoryContext(
        model_id=None,
        model_kwargs=None,
        output_schema=None,
        synthesis_model=None,
        get_model=MagicMock(return_value=MagicMock()),
        run_results_dir=tmp_path,
        workspace_routes=None,
    )


class TestToolRetryFactory:
    def test_returns_middleware(self, ctx):
        result = _call(_tool_retry_factory, {"max_retries": 3}, ctx)
        assert len(result) == 1
        assert result[0].max_retries == 3

    def test_defaults(self, ctx):
        result = _call(_tool_retry_factory, {}, ctx)
        assert result[0].max_retries == 2


class TestModelRetryFactory:
    def test_returns_middleware(self, ctx):
        result = _call(_model_retry_factory, {"max_retries": 3}, ctx)
        assert len(result) == 1
        assert result[0].max_retries == 3

    def test_defaults(self, ctx):
        result = _call(_model_retry_factory, {}, ctx)
        assert result[0].max_retries == 2


class TestCollapseFactory:
    def test_returns_list_or_empty(self, ctx):
        result = _call(_collapse_factory, {"min_group_size": 5}, ctx)
        assert isinstance(result, list)


class TestCompactionFactory:
    def test_returns_empty_without_model(self, ctx_no_model):
        result = _call(_compaction_factory, {}, ctx_no_model)
        assert result == []

    def test_with_model_returns_list(self, ctx):
        result = _call(_compaction_factory, {"trigger": 90_000}, ctx)
        assert isinstance(result, list)

    def test_builds_when_agent_has_no_explicit_model(self, ctx_default_model, monkeypatch):
        # Regression: agents that inherit the profile's default model (no `model:`
        # in frontmatter) must still get compaction wired up, not silently skipped.
        # Stub the builder so this only checks the factory's wiring.
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(
            comp_mod,
            "build_compaction_middleware",
            lambda settings, model=None, backend=None, agent_model=None: [object()],
        )
        result = _call(_compaction_factory, {"trigger": 90_000}, ctx_default_model)
        assert len(result) == 1
        ctx_default_model.get_model.assert_called_once_with(None, extra_model_kwargs=None)

    def test_all_settings_forwarded(self, ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        captured = {}

        def fake_build(settings, model=None, backend=None, agent_model=None):
            captured["settings"] = settings
            return []

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", fake_build)
        _call(
            _compaction_factory,
            {
                "trigger": 70_000,
                "custom_instructions": "be concise",
                "clear_tool_results": {"enabled": True, "keep_recent": 10},
            },
            ctx,
        )
        s = captured["settings"]
        assert s.trigger == 70_000
        assert s.custom_instructions == "be concise"
        assert s.clear_tool_results.enabled is True
        assert s.clear_tool_results.keep_recent == 10

    def test_model_id_override_resolves_agent_model_separately(self, ctx, monkeypatch):
        """When compaction's `model_id` overrides the summarization model, the trigger's
        safety clamp must still check the agent's own model (ctx.model_id), not the
        summarizer's -- so `agent_model` must be resolved via ctx.get_model(ctx.model_id)."""
        from abt.infra import compaction as comp_mod

        captured = {}

        def fake_build(settings, model=None, backend=None, agent_model=None):
            captured["model"] = model
            captured["agent_model"] = agent_model
            return []

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", fake_build)
        ctx.get_model.side_effect = lambda model_id, **kwargs: MagicMock(name=model_id)
        _call(_compaction_factory, {"model_id": "cheap-summarizer-model"}, ctx)

        ctx.get_model.assert_any_call("cheap-summarizer-model", extra_model_kwargs=None)
        ctx.get_model.assert_any_call(ctx.model_id, extra_model_kwargs=ctx.model_kwargs)
        assert captured["agent_model"] is not captured["model"]


class TestProgressTrackerFactory:
    def test_returns_middleware(self, ctx):
        result = _call(_progress_tracker_factory, {"warmup_calls": 5}, ctx)
        assert len(result) == 1


class TestCodeInterpreterFactory:
    def test_returns_list(self, ctx):
        result = _call(_code_interpreter_factory, {"timeout": 2}, ctx)
        assert isinstance(result, list)

    def test_subagents_is_a_recognized_config_key(self):
        """Every CodeInterpreterSettings field must be in valid_keys, or it warns as unknown."""
        from abt.middleware.registry import describe_middleware

        assert "subagents" in describe_middleware("code_interpreter")["config_keys"]

    def test_snapshot_signing_key_is_a_recognized_config_key(self):
        from abt.middleware.registry import describe_middleware

        assert "snapshot_signing_key" in describe_middleware("code_interpreter")["config_keys"]

    def test_all_settings_forwarded(self, ctx, monkeypatch):
        from abt.infra import code_interpreter as ci_mod

        captured = {}

        def fake_build(
            settings, *, tool_names=None, limited_tool_names=None, gated_tool_names=None, extra_ptc_tools=None
        ):
            captured["settings"] = settings
            captured["tool_names"] = tool_names
            captured["limited_tool_names"] = limited_tool_names
            captured["gated_tool_names"] = gated_tool_names
            return []

        monkeypatch.setattr(ci_mod, "build_code_interpreter_middleware", fake_build)
        _call(
            _code_interpreter_factory,
            {"max_result_chars": 8000, "capture_console": False, "timeout": 10.0},
            ctx,
        )
        s = captured["settings"]
        assert s.max_result_chars == 8000
        assert s.capture_console is False
        assert s.timeout == 10.0
        assert captured["tool_names"] == ctx.tool_names
        assert captured["limited_tool_names"] == ctx.limited_tool_names
        assert captured["gated_tool_names"] == ctx.gated_tool_names

    def test_ptc_spec_resolves_against_the_agent_bound_tools(self, monkeypatch):
        """The factory hands ``ctx.tool_names`` to the builder, so a ``tools:``-style ptc entry reaches the REPL."""
        from abt.infra import code_interpreter as ci_mod

        captured = {}

        def fake_middleware(**kwargs):
            captured.update(kwargs)
            return MagicMock()

        monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
        monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)
        ctx = FactoryContext(tool_names=frozenset({"get_alerts", "search"}))
        _call(_code_interpreter_factory, {"ptc": ["alerts_fixture__getAlerts"]}, ctx)
        assert captured["ptc"] == ["get_alerts"]

    def test_tool_with_a_call_limit_is_not_exposed_through_ptc(self, monkeypatch):
        from abt.infra import code_interpreter as ci_mod

        captured = {}

        def fake_middleware(**kwargs):
            captured.update(kwargs)
            return MagicMock()

        monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
        monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)
        ctx = FactoryContext(
            tool_names=frozenset({"get_alerts", "search"}), limited_tool_names=frozenset({"get_alerts"})
        )
        _call(_code_interpreter_factory, {"ptc": True}, ctx)
        assert captured["ptc"] == ["search"]

    def test_tool_that_needs_confirmation_is_not_exposed_through_ptc(self, monkeypatch):
        from abt.infra import code_interpreter as ci_mod

        captured = {}

        def fake_middleware(**kwargs):
            captured.update(kwargs)
            return MagicMock()

        monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
        monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)
        ctx = FactoryContext(
            tool_names=frozenset({"delete_records", "search"}), gated_tool_names=frozenset({"delete_records"})
        )
        _call(_code_interpreter_factory, {"ptc": True}, ctx)
        assert captured["ptc"] == ["search"]
        _call(_code_interpreter_factory, {"ptc": ["delete_records", "search"]}, ctx)
        assert captured["ptc"] == ["search"]


class TestModelCallLimitFactory:
    def test_returns_middleware(self, ctx):
        result = _call(_model_call_limit_factory, {"max_model_calls": 50}, ctx)
        assert len(result) == 1
        assert result[0].run_limit == 50

    def test_single_key_run_limit_is_rejected(self, ctx):
        with pytest.raises(Exception, match="run_limit"):
            _call(_model_call_limit_factory, {"run_limit": 50}, ctx)

    def test_returns_empty_without_limit(self, ctx):
        result = _call(_model_call_limit_factory, {}, ctx)
        assert result == []


class TestToolCallLimitFactory:
    def test_flat_config_returns_middleware(self, ctx):
        result = _call(_tool_call_limit_factory, {"atlassian__confluence_search": 8}, ctx)
        assert len(result) == 1
        assert result[0]._limits == {"atlassian__confluence_search": 8}

    def test_returns_empty_without_config(self, ctx):
        assert _call(_tool_call_limit_factory, {}, ctx) == []

    def test_spec_style_keys_resolve_to_the_bound_tool_name(self, tmp_path):
        ctx = FactoryContext(tool_names=frozenset({"get_alerts", "search", "read_file"}))
        result = _call(_tool_call_limit_factory, {"montecarlo__getAlerts": 8, "montecarlo__search": 15}, ctx)
        assert result[0]._limits == {"get_alerts": 8, "search": 15}

    def test_key_matching_a_collision_renamed_tool_stays_exact(self):
        ctx = FactoryContext(tool_names=frozenset({"montecarlo__search", "datadog__search"}))
        result = _call(_tool_call_limit_factory, {"montecarlo__search": 2}, ctx)
        assert result[0]._limits == {"montecarlo__search": 2}

    def test_without_bound_tools_keys_stay_literal(self):
        result = _call(_tool_call_limit_factory, {"montecarlo__getAlerts": 8}, FactoryContext(tool_names=frozenset()))
        assert result[0]._limits == {"montecarlo__getAlerts": 8}

    def test_bare_key_matches_a_differently_spelled_bound_tool(self):
        ctx = FactoryContext(tool_names=frozenset({"get_alerts"}))
        assert _call(_tool_call_limit_factory, {"getAlerts": 4}, ctx)[0]._limits == {"get_alerts": 4}

    def test_keys_resolving_to_one_tool_keep_the_stricter_limit(self):
        ctx = FactoryContext(tool_names=frozenset({"get_alerts"}))
        result = _call(_tool_call_limit_factory, {"a__getAlerts": 9, "b__get_alerts": 2}, ctx)
        assert result[0]._limits == {"get_alerts": 2}

    def test_builtin_tool_key_not_in_bound_tools_is_kept_without_warning(self, caplog):
        ctx = FactoryContext(tool_names=frozenset({"get_alerts"}))
        result = _call(_tool_call_limit_factory, {"read_file": 3}, ctx)
        assert result[0]._limits == {"read_file": 3}
        assert "matches no tool bound" not in caplog.text

    def test_unmatched_spec_style_key_warns(self, caplog):
        ctx = FactoryContext(tool_names=frozenset({"get_alerts"}))
        _call(_tool_call_limit_factory, {"montecarlo__nope": 3}, ctx)
        assert "montecarlo__nope" in caplog.text
        assert "matches no tool bound" in caplog.text

    def test_non_positive_limit_is_a_config_error(self, ctx):
        with pytest.raises(ValueError, match="tool_call_limit.*grep"):
            _call(_tool_call_limit_factory, {"grep": -1, "read_file": 3}, ctx)


class TestTokenBudgetFactory:
    def test_returns_middleware(self, ctx):
        result = _call(_token_budget_factory, {"max_total_tokens": 100000}, ctx)
        assert len(result) == 1

    def test_returns_empty_without_tokens(self, ctx):
        result = _call(_token_budget_factory, {}, ctx)
        assert result == []

    @pytest.fixture(autouse=True)
    def _fresh_settings(self, monkeypatch):
        from abt.infra.config.settings import reset_settings

        monkeypatch.delenv("ABT_TOKEN_BUDGET_SCOPE", raising=False)
        reset_settings()
        yield
        reset_settings()

    def test_scope_defaults_to_run(self, ctx):
        assert _call(_token_budget_factory, {"max_total_tokens": 100}, ctx)[0].scope == "run"

    def test_scope_thread_reaches_the_middleware(self, ctx):
        assert _call(_token_budget_factory, {"max_total_tokens": 100, "scope": "thread"}, ctx)[0].scope == "thread"

    def test_env_var_sets_the_default_scope(self, ctx, monkeypatch):
        from abt.infra.config.settings import reset_settings

        monkeypatch.setenv("ABT_TOKEN_BUDGET_SCOPE", "thread")
        reset_settings()
        assert _call(_token_budget_factory, {"max_total_tokens": 100}, ctx)[0].scope == "thread"

    def test_declared_scope_wins_over_the_env_var(self, ctx, monkeypatch):
        from abt.infra.config.settings import reset_settings

        monkeypatch.setenv("ABT_TOKEN_BUDGET_SCOPE", "thread")
        reset_settings()
        assert _call(_token_budget_factory, {"max_total_tokens": 100, "scope": "run"}, ctx)[0].scope == "run"

    def test_env_var_rejects_an_unknown_scope(self, ctx, monkeypatch):
        from abt.infra.config.settings import reset_settings

        monkeypatch.setenv("ABT_TOKEN_BUDGET_SCOPE", "conversation")
        reset_settings()
        with pytest.raises(ValueError, match="ABT_TOKEN_BUDGET_SCOPE"):
            _call(_token_budget_factory, {"max_total_tokens": 100}, ctx)

    def test_rejects_unknown_scope(self, ctx):
        with pytest.raises(ValueError, match="scope"):
            _call(_token_budget_factory, {"max_total_tokens": 100, "scope": "conversation"}, ctx)


class TestLoopDetectionFactory:
    def test_returns_middleware(self, ctx):
        config = {"warn_threshold": 3, "critical_threshold": 6}
        result = _call(_loop_detection_factory, config, ctx)
        assert len(result) >= 1

    def test_returns_middleware_with_defaults(self, ctx):
        result = _call(_loop_detection_factory, {}, ctx)
        assert len(result) >= 1

    def test_same_tool_repeat_any_args_off_by_default(self, ctx):
        result = _call(_loop_detection_factory, {}, ctx)
        assert result[0].settings.same_tool_repeat_any_args is False

    def test_same_tool_repeat_any_args_enabled_via_detectors_config(self, ctx):
        config = {"detectors": {"same_tool_repeat_any_args": {"warn_threshold": 12, "critical_threshold": 20}}}
        result = _call(_loop_detection_factory, config, ctx)
        assert result[0].settings.same_tool_repeat_any_args is True

    def test_detector_flag_falsy_string_is_disabled(self, ctx):
        config = {"detectors": {"same_tool_repeat": "false", "ping_pong": "0", "poll_no_progress": "off"}}
        result = _call(_loop_detection_factory, config, ctx)
        assert result[0].settings.same_tool_repeat is False
        assert result[0].settings.ping_pong is False
        assert result[0].settings.poll_no_progress is False

    def test_detector_flag_truthy_string_is_enabled(self, ctx):
        config = {"detectors": {"same_tool_repeat_any_args": "true"}}
        result = _call(_loop_detection_factory, config, ctx)
        assert result[0].settings.same_tool_repeat_any_args is True


class TestRunTimeoutFactory:
    def test_returns_empty_without_graceful(self, ctx):
        result = _call(_run_timeout_factory, {}, ctx)
        assert result == []

    def test_returns_middleware_with_graceful(self, ctx):
        result = _call(_run_timeout_factory, {"graceful_timeout_seconds": 30}, ctx)
        assert len(result) >= 1


class TestRubricFactory:
    def test_returns_empty_without_model(self, ctx_no_model):
        result = _call(_rubric_factory, {}, ctx_no_model)
        assert result == []

    def test_warns_when_no_model_resolvable(self, ctx_no_model, caplog):
        # A configured-but-unresolvable rubric (no agent default model, no
        # grader_model_id override) must not silently no-op with zero signal.
        _call(_rubric_factory, {"rubric": "1. Is it complete?"}, ctx_no_model)
        assert any("Rubric middleware is configured" in r.message for r in caplog.records)

    def test_returns_middleware_with_model(self, ctx):
        result = _call(_rubric_factory, {"max_iterations": 2}, ctx)
        assert isinstance(result, list)

    def test_all_settings_forwarded(self, ctx, monkeypatch):
        from abt.infra import rubric as rub_mod

        captured = {}

        def fake_build(settings, model=None):
            captured["settings"] = settings
            return []

        monkeypatch.setattr(rub_mod, "build_rubric_middleware", fake_build)
        _call(
            _rubric_factory,
            {
                "max_iterations": 5,
                "grader_model_id": "gpt-4o",
                "grader_system_prompt": "Be strict",
                "rubric": "1. Is it complete?",
                "max_transcript_messages": 60,
                "max_transcript_chars_per_message": 12_000,
            },
            ctx,
        )
        s = captured["settings"]
        assert s.max_iterations == 5
        assert s.grader_model_id == "gpt-4o"
        assert s.grader_system_prompt == "Be strict"
        assert s.rubric == "1. Is it complete?"
        assert s.max_transcript_messages == 60
        assert s.max_transcript_chars_per_message == 12_000


class TestHelperModelKwargsScoping:
    """The agent's ``model_kwargs`` (``reasoning_effort``, ``temperature``, ...) tune *its own* model.

    A helper model (compaction summarizer, rubric grader) only inherits them when it
    resolves to the same model; a different model gets none, so an executor's effort never
    dictates a cheaper summarizer's or a stronger grader's. Rubric always worked this way.
    """

    KW = {"reasoning_effort": "low", "temperature": 0.2}

    @pytest.fixture()
    def tuned_ctx(self, tmp_path):
        return FactoryContext(
            model_id="agent-model",
            model_kwargs=dict(self.KW),
            get_model=MagicMock(side_effect=lambda model_id, **kw: MagicMock(name=str(model_id))),
            run_results_dir=tmp_path,
        )

    @staticmethod
    def _kwargs_for(ctx, model_id):
        return [c.kwargs["extra_model_kwargs"] for c in ctx.get_model.call_args_list if c.args[0] == model_id]

    def test_compaction_override_does_not_inherit(self, tuned_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {"model_id": "cheap-summarizer"}, tuned_ctx)

        assert self._kwargs_for(tuned_ctx, "cheap-summarizer") == [None]
        # the safety clamp still checks the agent's own model, tuned like the agent
        assert self._kwargs_for(tuned_ctx, "agent-model") == [self.KW]

    def test_compaction_without_override_inherits(self, tuned_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {}, tuned_ctx)

        assert self._kwargs_for(tuned_ctx, "agent-model") == [self.KW]

    def test_compaction_override_naming_the_agent_model_inherits(self, tuned_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {"model_id": "agent-model"}, tuned_ctx)

        assert self._kwargs_for(tuned_ctx, "agent-model") == [self.KW, self.KW]

    def test_rubric_grader_override_does_not_inherit(self, tuned_ctx, monkeypatch):
        from abt.infra import rubric as rub_mod

        monkeypatch.setattr(rub_mod, "build_rubric_middleware", lambda s, model=None: [])
        _call(_rubric_factory, {"grader_model_id": "grader", "rubric": "1. ok?"}, tuned_ctx)

        assert self._kwargs_for(tuned_ctx, "grader") == [None]

    def test_rubric_grader_without_override_inherits(self, tuned_ctx, monkeypatch):
        from abt.infra import rubric as rub_mod

        monkeypatch.setattr(rub_mod, "build_rubric_middleware", lambda s, model=None: [])
        _call(_rubric_factory, {"rubric": "1. ok?"}, tuned_ctx)

        assert self._kwargs_for(tuned_ctx, "agent-model") == [self.KW]


class TestHelperModelKwargsScopingWithProfileDefault:
    """An agent with no ``model:`` runs the profile default (``ctx.model_id`` is None).

    A helper that names that default explicitly is still the agent's own model, so it keeps the
    agent's ``model_kwargs``; one naming any other model does not.
    """

    KW = {"reasoning_effort": "low"}

    @pytest.fixture()
    def default_ctx(self, tmp_path):
        return FactoryContext(
            model_id=None,
            default_model_id="profile-default",
            model_kwargs=dict(self.KW),
            get_model=MagicMock(side_effect=lambda model_id, **kw: MagicMock(name=str(model_id))),
            run_results_dir=tmp_path,
        )

    @staticmethod
    def _kwargs_for(ctx, model_id):
        return [c.kwargs["extra_model_kwargs"] for c in ctx.get_model.call_args_list if c.args[0] == model_id]

    def test_compaction_naming_the_profile_default_inherits(self, default_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {"model_id": "profile-default"}, default_ctx)

        assert self._kwargs_for(default_ctx, "profile-default") == [self.KW]

    def test_rubric_naming_the_profile_default_inherits(self, default_ctx, monkeypatch):
        from abt.infra import rubric as rub_mod

        monkeypatch.setattr(rub_mod, "build_rubric_middleware", lambda s, model=None: [])
        _call(_rubric_factory, {"grader_model_id": "profile-default", "rubric": "1. ok?"}, default_ctx)

        assert self._kwargs_for(default_ctx, "profile-default") == [self.KW]

    def test_helper_naming_another_model_still_does_not_inherit(self, default_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {"model_id": "stronger-model"}, default_ctx)

        assert self._kwargs_for(default_ctx, "stronger-model") == [None]

    def test_helper_without_override_inherits(self, default_ctx, monkeypatch):
        from abt.infra import compaction as comp_mod

        monkeypatch.setattr(comp_mod, "build_compaction_middleware", lambda *a, **k: [])
        _call(_compaction_factory, {}, default_ctx)

        assert self._kwargs_for(default_ctx, None) == [self.KW]


class TestConfigValidation:
    """Builtin configs are pydantic models: unknown keys and bad values fail, never default silently."""

    @pytest.mark.parametrize(
        ("factory", "config", "match"),
        [
            (_compaction_factory, {"trigger": "lots"}, "trigger"),
            (_compaction_factory, {"trigger": 0.85}, "fraction"),
            (_compaction_factory, {"collapse": {"enabled": False}}, "collapse: Extra inputs"),
            (_rubric_factory, {"max_iterations": 50}, "max_iterations"),
            (_collapse_factory, {"tools": ["read_file"]}, "tools: Extra inputs"),
            (_code_interpreter_factory, {"mode": "forever"}, "mode"),
            (_tool_retry_factory, {"max_retries": "two"}, "max_retries"),
        ],
    )
    def test_rejects_bad_config(self, ctx, factory, config, match):
        with pytest.raises(ValueError, match=match):
            _call(factory, config, ctx)

    def test_valid_keys_derive_from_config_model(self):
        assert "collapse" not in _compaction_factory.__abt_middleware_valid_keys__
        assert {"trigger", "clear_tool_results", "truncate_args"} <= _compaction_factory.__abt_middleware_valid_keys__


def test_synthesis_model_factory_is_none_without_settings_or_a_model_resolver(ctx):
    from abt.infra.llm.synthesis import SynthesisSettings

    assert _synthesis_model_factory(ctx, None) is None
    assert _synthesis_model_factory(replace(ctx, get_model=None), SynthesisSettings(model="m")) is None


def test_synthesis_model_factory_resolves_the_configured_model_with_its_temperature(ctx):
    from abt.infra.llm.synthesis import SynthesisSettings

    get_model = MagicMock(return_value="model")
    ctx = replace(ctx, get_model=get_model)
    factory = _synthesis_model_factory(ctx, SynthesisSettings(model="m", temperature=0.3))
    assert factory() == "model"
    get_model.assert_called_once_with("m", extra_model_kwargs={"temperature": 0.3})
    get_model.reset_mock()
    _synthesis_model_factory(ctx, SynthesisSettings(model="m"))()
    get_model.assert_called_once_with("m", extra_model_kwargs=None)
