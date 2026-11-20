"""Unit tests for code-interpreter settings mapping (no LLM / no graph).

Enablement is declared via the ``middleware:`` list; these tests cover the
YAML-dict → :class:`CodeInterpreterSettings` mapping and middleware construction.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from abt.exceptions import EnvVarResolutionError
from abt.infra import code_interpreter as ci_mod
from abt.infra.code_interpreter import CodeInterpreterSettings, build_code_interpreter_middleware


def settings_from_merged_dict(merged: dict) -> CodeInterpreterSettings:
    return CodeInterpreterSettings.model_validate(merged)


def test_settings_defaults() -> None:
    s = CodeInterpreterSettings()
    assert s.memory_limit == 67_108_864
    assert s.timeout == 5.0
    assert s.max_ptc_calls == 256
    assert s.tool_name == "eval"
    assert s.max_result_chars == 4_000
    assert s.capture_console is True
    assert s.subagents is True
    assert s.mode == "thread"
    assert s.max_snapshot_bytes is None
    assert s.snapshot_signing_key is None
    assert s.ptc_all is False
    assert s.ptc_tools is None


def test_settings_from_dict_maps_fields() -> None:
    s = settings_from_merged_dict({"timeout": 10.0, "tool_name": "js"})
    assert s.timeout == 10.0
    assert s.tool_name == "js"


def test_all_configurable_fields() -> None:
    s = settings_from_merged_dict(
        {
            "memory_limit": 134_217_728,
            "timeout": 15.0,
            "max_ptc_calls": 512,
            "tool_name": "run_js",
            "max_result_chars": 8_000,
            "capture_console": False,
            "subagents": False,
            "mode": "turn",
            "max_snapshot_bytes": 1_048_576,
        }
    )
    assert s.memory_limit == 134_217_728
    assert s.timeout == 15.0
    assert s.max_ptc_calls == 512
    assert s.tool_name == "run_js"
    assert s.max_result_chars == 8_000
    assert s.capture_console is False
    assert s.subagents is False
    assert s.mode == "turn"
    assert s.max_snapshot_bytes == 1_048_576


def test_max_ptc_calls_none_from_yaml() -> None:
    """YAML null or 0 → max_ptc_calls=None (unlimited); upstream rejects 0 itself."""
    for raw in (None, 0):
        s = settings_from_merged_dict({"max_ptc_calls": raw})
        assert s.max_ptc_calls is None, f"expected None for raw={raw!r}"


def test_max_snapshot_bytes_none_from_yaml() -> None:
    """YAML null or 0 → max_snapshot_bytes=None (upstream default)."""
    for raw in (None, 0):
        s = settings_from_merged_dict({"max_snapshot_bytes": raw})
        assert s.max_snapshot_bytes is None, f"expected None for raw={raw!r}"


def test_snapshot_signing_key_resolves_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_QUICKJS_HMAC_KEY", "super-secret-value")
    s = settings_from_merged_dict({"snapshot_signing_key": "{{ env_var('TEST_QUICKJS_HMAC_KEY') }}"})
    assert s.signing_key_bytes() == b"super-secret-value"


def test_snapshot_signing_key_literal_passthrough() -> None:
    s = settings_from_merged_dict({"snapshot_signing_key": "literal-key"})
    assert s.signing_key_bytes() == b"literal-key"


def test_snapshot_signing_key_defaults_to_none() -> None:
    s = settings_from_merged_dict({})
    assert s.snapshot_signing_key is None


def test_snapshot_signing_key_missing_env_var_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_QUICKJS_HMAC_KEY_MISSING", raising=False)
    with pytest.raises(EnvVarResolutionError):
        settings_from_merged_dict(
            {"snapshot_signing_key": "{{ env_var('TEST_QUICKJS_HMAC_KEY_MISSING') }}"}
        ).signing_key_bytes()


def test_snapshot_signing_key_empty_env_default_resolves_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """An opt-in-via-env pattern (empty-string default) must disable signing, not forward
    an empty key to the upstream constructor, which rejects it with a ValueError."""
    monkeypatch.delenv("TEST_QUICKJS_HMAC_KEY_OPTIONAL", raising=False)
    s = settings_from_merged_dict({"snapshot_signing_key": "{{ env_var('TEST_QUICKJS_HMAC_KEY_OPTIONAL', '') }}"})
    assert s.signing_key_bytes() is None


def test_subagents_defaults_true_and_coerces_from_yaml() -> None:
    assert settings_from_merged_dict({}).subagents is True
    assert settings_from_merged_dict({"subagents": False}).subagents is False
    assert settings_from_merged_dict({"subagents": "false"}).subagents is False
    assert settings_from_merged_dict({"subagents": True}).subagents is True


def test_mode_forwarded_and_invalid_rejected() -> None:
    for m in ("thread", "turn", "call"):
        s = settings_from_merged_dict({"mode": m})
        assert s.mode == m
    with pytest.raises(ValueError, match="mode"):
        settings_from_merged_dict({"mode": "bogus"})


def test_ptc_true_sets_ptc_all() -> None:
    s = settings_from_merged_dict({"ptc": True})
    assert s.ptc_all is True
    assert s.ptc_tools is None


def test_ptc_false_leaves_default() -> None:
    s = settings_from_merged_dict({"ptc": False})
    assert s.ptc_all is False
    assert s.ptc_tools is None


def test_ptc_list_sets_ptc_tools() -> None:
    s = settings_from_merged_dict({"ptc": ["search", "fetch_page"]})
    assert s.ptc_all is False
    assert s.ptc_tools == frozenset({"search", "fetch_page"})


def test_ptc_list_strips_mcp_server_prefix() -> None:
    s = settings_from_merged_dict({"ptc": ["myserver__search"]})
    assert s.ptc_tools == frozenset({"search"})


def test_ptc_empty_list_disables_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        s = settings_from_merged_dict({"ptc": []})
    assert s.ptc_all is False
    assert s.ptc_tools is None
    assert not caplog.records


def test_ptc_bad_type_is_rejected() -> None:
    with pytest.raises(ValueError, match="ptc"):
        settings_from_merged_dict({"ptc": "search"})


def test_build_returns_empty_when_package_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", False)
    s = CodeInterpreterSettings()
    assert build_code_interpreter_middleware(s) == []


def test_build_returns_middleware_when_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic: no dependency on installing langchain-quickjs in CI default extras."""
    mock_mw = MagicMock(name="CodeInterpreterMiddleware")

    def fake_middleware(**kwargs):
        return mock_mw

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    s = CodeInterpreterSettings(timeout=3.0, tool_name="run_js")
    out = build_code_interpreter_middleware(s)
    assert out == [mock_mw]


def test_build_passes_all_settings_to_middleware(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every field in CodeInterpreterSettings must be forwarded to the constructor."""
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    s = CodeInterpreterSettings(
        memory_limit=10_000,
        timeout=2.0,
        max_ptc_calls=100,
        tool_name="repl",
        max_result_chars=500,
        capture_console=False,
        subagents=False,
        mode="turn",
        max_snapshot_bytes=99,
        snapshot_signing_key="my-key",
    )
    build_code_interpreter_middleware(s)

    assert captured["memory_limit"] == 10_000
    assert captured["timeout"] == 2.0
    assert captured["max_ptc_calls"] == 100
    assert captured["tool_name"] == "repl"
    assert captured["max_result_chars"] == 500
    assert captured["capture_console"] is False
    assert captured["subagents"] is False
    assert captured["mode"] == "turn"
    assert "snapshot_between_turns" not in captured
    assert captured["max_snapshot_bytes"] == 99
    assert captured["snapshot_signing_key"] == b"my-key"
    assert captured["ptc"] is None


def test_build_middleware_forwards_signing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    settings = settings_from_merged_dict({"snapshot_signing_key": "literal-key"})
    build_code_interpreter_middleware(settings)

    assert captured["snapshot_signing_key"] == b"literal-key"


def test_build_ptc_all_resolves_to_agent_tool_names(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    s = CodeInterpreterSettings(ptc=True)
    build_code_interpreter_middleware(s, tool_names=frozenset({"search", "fetch_page"}))
    assert captured["ptc"] == ["fetch_page", "search"]


def test_build_ptc_subset_filters_unknown_names(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    s = CodeInterpreterSettings(ptc=["search", "typo_tool"])
    build_code_interpreter_middleware(s, tool_names=frozenset({"search", "fetch_page"}))
    assert captured["ptc"] == ["search"]


@pytest.fixture()
def build_ptc(monkeypatch: pytest.MonkeyPatch):
    """Build the middleware against a fake constructor and return the ``ptc`` it received."""
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    def build(ptc: bool | list[str], bound: set[str] | None, *, limited: set[str] | None = None, **kwargs):
        build_code_interpreter_middleware(
            CodeInterpreterSettings(ptc=ptc),
            tool_names=None if bound is None else frozenset(bound),
            limited_tool_names=None if limited is None else frozenset(limited),
            **kwargs,
        )
        return captured["ptc"]

    return build


@pytest.mark.parametrize(
    ("entries", "bound", "expected"),
    [
        # #571: MCP camelCase spec vs the snake_case name the tool is bound under
        (["alerts_fixture__getAlerts"], {"get_alerts"}, ["get_alerts"]),
        (["getAlerts"], {"get_alerts"}, ["get_alerts"]),
        (["get-alerts"], {"get_alerts"}, ["get_alerts"]),
        (["srv__get_alerts"], {"get_alerts"}, ["get_alerts"]),
        # a collision-renamed tool is bound under its prefixed name and matches exactly
        (["montecarlo__search"], {"montecarlo__search", "datadog__search"}, ["montecarlo__search"]),
        # entries resolving to one tool expose it once
        (["a__getAlerts", "b__get_alerts"], {"get_alerts"}, ["get_alerts"]),
        (["srv__getAlerts", "search"], {"get_alerts", "search", "read_file"}, ["get_alerts", "search"]),
    ],
)
def test_build_ptc_entries_match_bound_tools_like_tools_entries(build_ptc, entries, bound, expected) -> None:
    assert build_ptc(entries, bound) == expected


def test_build_ptc_all_exposes_mcp_tools_under_their_bound_names(build_ptc) -> None:
    assert build_ptc(True, {"get_alerts", "search"}) == ["get_alerts", "search"]


def test_build_ptc_unmatched_prefixed_entry_is_skipped_with_a_warning(build_ptc, caplog) -> None:
    with caplog.at_level("WARNING"):
        assert build_ptc(["srv__typo"], {"get_alerts"}) is None
    assert "typo" in caplog.text


def test_build_ptc_keeps_the_matched_entries_next_to_an_unmatched_one(build_ptc) -> None:
    assert build_ptc(["srv__getAlerts", "srv__typo"], {"get_alerts", "search"}) == ["get_alerts"]


def test_build_ptc_ambiguous_normalized_match_is_skipped(build_ptc) -> None:
    """Two bound tools that normalize alike: guessing one would expose the wrong tool."""
    assert build_ptc(["getAlerts"], {"get_alerts", "get-alerts"}) is None


def test_build_ptc_exact_bound_name_wins_over_a_normalized_neighbour(build_ptc) -> None:
    assert build_ptc(["get_alerts"], {"get_alerts", "getalerts"}) == ["get_alerts"]


@pytest.mark.parametrize("bound", [None, set()])
def test_build_ptc_list_without_bound_tools_skips_everything(build_ptc, bound) -> None:
    assert build_ptc(["srv__getAlerts", "search"], bound) is None


def test_build_ptc_resolved_names_merge_with_extra_tools(build_ptc) -> None:
    sentinel_tool = object()
    assert build_ptc(["srv__getAlerts"], {"get_alerts"}, extra_ptc_tools=[sentinel_tool]) == [
        "get_alerts",
        sentinel_tool,
    ]


def test_build_ptc_extra_tools_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    def fake_middleware(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(ci_mod, "_CODE_INTERPRETER_AVAILABLE", True)
    monkeypatch.setattr(ci_mod, "CodeInterpreterMiddleware", fake_middleware)

    sentinel_tool = object()
    s = CodeInterpreterSettings(ptc=["search"])
    build_code_interpreter_middleware(s, tool_names=frozenset({"search"}), extra_ptc_tools=[sentinel_tool])
    assert captured["ptc"] == ["search", sentinel_tool]


def test_build_ptc_list_keeps_a_tool_with_a_call_limit_out_of_the_repl(build_ptc, caplog) -> None:
    """``tools.*`` calls skip ToolNode, so a ``tool_call_limit`` would never count them (#572)."""
    with caplog.at_level("WARNING"):
        assert build_ptc(["srv__getAlerts", "search"], {"get_alerts", "search"}, limited={"get_alerts"}) == ["search"]
    assert "get_alerts" in caplog.text
    assert "tool_call_limit" in caplog.text


def test_build_ptc_all_keeps_a_tool_with_a_call_limit_out_of_the_repl(build_ptc) -> None:
    assert build_ptc(True, {"get_alerts", "search"}, limited={"get_alerts"}) == ["search"]


def test_build_ptc_only_limited_tool_leaves_ptc_disabled(build_ptc) -> None:
    assert build_ptc(["get_alerts"], {"get_alerts"}, limited={"get_alerts"}) is None


def test_build_ptc_limit_on_another_tool_leaves_the_exposure_alone(build_ptc, caplog) -> None:
    with caplog.at_level("WARNING"):
        assert build_ptc(["search"], {"get_alerts", "search"}, limited={"get_alerts"}) == ["search"]
    assert not caplog.records
