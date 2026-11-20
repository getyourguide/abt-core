"""Tests for src/abt/runtime/middleware_builder.py — build_middleware_stack()."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from abt.exceptions import RuntimeExecutionError
from abt.runtime.middleware_builder import build_middleware_stack

# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    middleware_declarations: list[dict[str, Any]],
    tool_confirmations: Any = None,
    name: str = "test-agent",
) -> MagicMock:
    cfg = MagicMock()
    cfg.middleware_declarations = middleware_declarations
    cfg.tool_confirmations = tool_confirmations
    cfg.name = name
    cfg.model_id = "test-model"
    cfg.model_kwargs = None
    cfg.output_schema = None
    cfg.synthesis_model = None
    return cfg


def _patch_factory_lookup(
    monkeypatch: pytest.MonkeyPatch,
    entries: dict[str, Any] | None = None,
    valid_keys: dict[str, frozenset[str]] | None = None,
) -> None:
    """Monkeypatch the module-level factory lookup build_middleware_stack calls."""
    entries = entries or {}

    def _get_factory(name, *, providers_dir=None):
        factory = entries.get(name) or MagicMock(return_value=[])
        factory.__abt_middleware_valid_keys__ = (valid_keys or {}).get(name)
        return factory

    monkeypatch.setattr("abt.runtime.middleware_builder.get_middleware_factory", _get_factory)


# ── Tests ────────────────────────────────────────────────────────────────────


class TestBuildMiddlewareStackEmpty:
    def test_empty_declarations_returns_empty(self, monkeypatch):
        _patch_factory_lookup(monkeypatch)
        config = _make_config(middleware_declarations=[])
        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            result = build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        assert result == []


class TestBuildMiddlewareStackFactories:
    def test_factory_called_with_config(self, monkeypatch):
        sentinel = SimpleNamespace(name="my_mw")
        factory = MagicMock(return_value=[sentinel])
        _patch_factory_lookup(monkeypatch, entries={"my_middleware": factory})
        config = _make_config(middleware_declarations=[{"my_middleware": {"key": "value"}}])

        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            result = build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

        assert len(result) == 1
        assert result[0] is sentinel
        factory.assert_called_once()
        call_config = factory.call_args[0][0]
        assert call_config == {"key": "value"}

    def test_enabled_key_stripped_before_factory(self, monkeypatch):
        factory = MagicMock(return_value=[SimpleNamespace(name="x")])
        _patch_factory_lookup(monkeypatch, entries={"x": factory})
        config = _make_config(middleware_declarations=[{"x": {"enabled": True, "foo": 1}}])

        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

        call_config = factory.call_args[0][0]
        assert "enabled" not in call_config
        assert call_config["foo"] == 1


class TestConfigKeyValidation:
    def test_unknown_keys_fail(self, monkeypatch):
        factory = MagicMock(return_value=[SimpleNamespace(name="loop")])
        _patch_factory_lookup(
            monkeypatch,
            entries={"loop_detection": factory},
            valid_keys={"loop_detection": frozenset({"warn_threshold", "critical_threshold"})},
        )
        config = _make_config(middleware_declarations=[{"loop_detection": {"typo_key": 5, "warn_threshold": 3}}])

        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
            pytest.raises(RuntimeExecutionError, match="unknown config key.*typo_key"),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

    def test_valid_keys_no_warning(self, caplog, monkeypatch):
        factory = MagicMock(return_value=[SimpleNamespace(name="loop")])
        _patch_factory_lookup(
            monkeypatch,
            entries={"loop_detection": factory},
            valid_keys={"loop_detection": frozenset({"warn_threshold"})},
        )
        config = _make_config(middleware_declarations=[{"loop_detection": {"warn_threshold": 3}}])

        with (
            caplog.at_level(logging.WARNING),
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

        assert "unknown config key(s)" not in caplog.text


class TestFactoryContextGatedTools:
    """``code_interpreter`` keeps confirmation-gated tools off ``tools.*``, so factories learn which."""

    @staticmethod
    def _gated_seen_by_factory(monkeypatch, tool_confirmations, bound) -> Any:
        factory = MagicMock(return_value=[])
        _patch_factory_lookup(monkeypatch, entries={"x": factory})
        config = _make_config(middleware_declarations=[{"x": {}}], tool_confirmations=tool_confirmations)
        config.tools = [SimpleNamespace(name=n) for n in bound]
        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        return factory.call_args[0][1].gated_tool_names

    def test_spec_style_key_resolves_to_the_bound_tool_name(self, monkeypatch):
        gated = self._gated_seen_by_factory(
            monkeypatch, {"gh__prCreate": object(), "search": object()}, ["pr_create", "search", "read_file"]
        )
        assert gated == frozenset({"pr_create", "search"})

    def test_empty_when_no_tool_needs_confirmation(self, monkeypatch):
        assert self._gated_seen_by_factory(monkeypatch, None, ["search"]) == frozenset()


class TestFactoryContextLimitedTools:
    """``code_interpreter`` keeps tools with a ``tool_call_limit`` off ``tools.*``, so factories learn which."""

    @staticmethod
    def _limited_seen_by_factory(monkeypatch, declarations, bound) -> Any:
        factory = MagicMock(return_value=[])
        _patch_factory_lookup(monkeypatch, entries={"x": factory})
        config = _make_config(middleware_declarations=[{"x": {}}, *declarations])
        config.tools = [SimpleNamespace(name=n) for n in bound]
        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        return factory.call_args[0][1].limited_tool_names

    def test_spec_style_key_resolves_to_the_bound_tool_name(self, monkeypatch):
        limited = self._limited_seen_by_factory(
            monkeypatch,
            [{"tool_call_limit": {"montecarlo__getAlerts": 3, "search": 5}}],
            ["get_alerts", "search", "read_file"],
        )
        assert limited == frozenset({"get_alerts", "search"})

    def test_key_matching_no_bound_tool_is_ignored(self, monkeypatch):
        limited = self._limited_seen_by_factory(monkeypatch, [{"tool_call_limit": {"srv__nope": 2}}], ["search"])
        assert limited == frozenset()

    def test_empty_without_a_tool_call_limit_declaration(self, monkeypatch):
        assert self._limited_seen_by_factory(monkeypatch, [], ["search"]) == frozenset()

    def test_malformed_limits_are_left_to_the_tool_call_limit_factory(self, monkeypatch):
        limited = self._limited_seen_by_factory(
            monkeypatch, [{"tool_call_limit": {"search": "many", "read_file": 0}}], ["search", "read_file"]
        )
        assert limited == frozenset()

    @pytest.mark.parametrize("value", ["3", 3.0])
    def test_values_the_factory_coerces_still_count(self, monkeypatch, value):
        # A Jinja-rendered ``{{ var(...) }}`` limit arrives as a string; the factory enforces it, so the tool
        # has to stay off ``tools.*``.
        limited = self._limited_seen_by_factory(monkeypatch, [{"tool_call_limit": {"search": value}}], ["search"])
        assert limited == frozenset({"search"})

    def test_enabled_directive_is_not_a_tool_name(self, monkeypatch):
        limited = self._limited_seen_by_factory(
            monkeypatch, [{"tool_call_limit": {"enabled": True, "search": 2}}], ["enabled", "search"]
        )
        assert limited == frozenset({"search"})


class TestDeclaredLimitReachesCodeInterpreter:
    """The real ``tool_call_limit`` and ``code_interpreter`` factories, wired through ``build_middleware_stack``."""

    @staticmethod
    def _ptc_received(monkeypatch, declarations) -> Any:
        from abt.infra import code_interpreter as ci_mod

        captured: dict[str, Any] = {}
        monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
        monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", lambda **kw: captured.update(kw) or MagicMock())
        monkeypatch.setenv("QUICKJS_SNAPSHOT_HMAC_KEY", "test-key")
        config = _make_config(declarations)
        config.tools = [SimpleNamespace(name="get_alerts"), SimpleNamespace(name="search")]
        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        return captured["ptc"]

    def test_limited_tool_is_not_exposed_through_ptc_true(self, monkeypatch):
        ptc = self._ptc_received(
            monkeypatch, [{"tool_call_limit": {"srv__getAlerts": 1}}, {"code_interpreter": {"ptc": True}}]
        )
        assert ptc == ["search"]

    def test_listed_limited_tool_is_dropped_and_the_rest_kept(self, monkeypatch):
        ptc = self._ptc_received(
            monkeypatch,
            [{"tool_call_limit": {"get_alerts": "2"}}, {"code_interpreter": {"ptc": ["get_alerts", "search"]}}],
        )
        assert ptc == ["search"]

    def test_without_a_limit_every_listed_tool_is_exposed(self, monkeypatch):
        ptc = self._ptc_received(monkeypatch, [{"code_interpreter": {"ptc": ["get_alerts", "search"]}}])
        assert ptc == ["get_alerts", "search"]


class TestToolRetryStripping:
    def test_stripped_with_warning_when_confirmations_set(self, monkeypatch, caplog):
        class FakeToolRetry:
            name = "ToolRetryMiddleware"

        mw_regular = SimpleNamespace(name="regular")
        factory = MagicMock(return_value=[FakeToolRetry(), mw_regular])
        _patch_factory_lookup(monkeypatch, entries={"x": factory})
        config = _make_config(middleware_declarations=[{"x": {}}], tool_confirmations={"some": "gate"})

        with (
            caplog.at_level(logging.WARNING),
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
            patch("langchain.agents.middleware.ToolRetryMiddleware", FakeToolRetry),
        ):
            result = build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

        assert result == [mw_regular]
        assert "`tool_retry` is disabled" in caplog.text


class TestFactoryContextDefaultModel:
    """Factories compare a helper's model id with the agent's, so they need the profile default too."""

    @staticmethod
    def _ctx_seen_by_factory(monkeypatch, *, profile) -> Any:
        factory = MagicMock(return_value=[])
        _patch_factory_lookup(monkeypatch, entries={"x": factory})
        monkeypatch.setattr("abt.runtime.middleware_builder.get_profile", profile)
        config = _make_config(middleware_declarations=[{"x": {}}])
        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        return factory.call_args[0][1]

    def test_carries_the_active_profile_default(self, monkeypatch):
        ctx = self._ctx_seen_by_factory(monkeypatch, profile=lambda: SimpleNamespace(model_id="p:profile-default"))
        assert ctx.default_model_id == "p:profile-default"
        assert ctx.model_id == "test-model"

    def test_is_none_without_an_active_profile(self, monkeypatch):
        from abt.exceptions import ProfileError

        def _no_profile():
            raise ProfileError("No active profile.", code="E_NO_PROFILE")

        assert self._ctx_seen_by_factory(monkeypatch, profile=_no_profile).default_model_id is None


class TestConstraintOrdering:
    def test_factories_run_in_constraint_order_not_declaration_order(self, monkeypatch):
        built: list[str] = []

        def _factory(name):
            def _build(config, ctx):
                built.append(name)
                return []

            return MagicMock(side_effect=_build)

        _patch_factory_lookup(
            monkeypatch,
            entries={n: _factory(n) for n in ("loop_detection", "token_budget", "collapse")},
        )
        config = _make_config(middleware_declarations=[{"loop_detection": {}}, {"token_budget": {}}, {"collapse": {}}])

        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))

        assert built == ["collapse", "token_budget", "loop_detection"]

    def test_contradictory_constraints_raise(self, monkeypatch):
        _patch_factory_lookup(monkeypatch)

        def _conflict(entries, *, providers_dir=None):
            raise ValueError("middleware ordering conflict: constraints cannot all be satisfied among a, b")

        monkeypatch.setattr("abt.runtime.middleware_builder.order_middleware", _conflict)
        config = _make_config(middleware_declarations=[{"a": {}}, {"b": {}}])

        with (
            patch("abt.runtime.middleware_builder.get_project_root", return_value=Path("/tmp")),
            patch("abt.runtime.middleware_builder.get_model", return_value=MagicMock()),
            pytest.raises(RuntimeExecutionError, match="ordering conflict") as exc,
        ):
            build_middleware_stack(config, run_results_dir=Path("/tmp/run"))
        assert exc.value.code == "E_MIDDLEWARE_ORDERING"
