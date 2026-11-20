"""Resolving middleware tool keys onto the names tool calls carry."""

from __future__ import annotations

import pytest

from abt.infra._middleware_bridge import bare_tool_names, resolve_bound_tool_name

BOUND = frozenset({"get_alerts", "search", "montecarlo__lookup", "datadog__lookup"})


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("get_alerts", "get_alerts"),
        ("montecarlo__get_alerts", "get_alerts"),
        ("montecarlo__getAlerts", "get_alerts"),
        ("getAlerts", "get_alerts"),
        ("get-alerts", "get_alerts"),
        (" montecarlo__search ", "search"),
        ("montecarlo__lookup", "montecarlo__lookup"),
        ("montecarlo__nope", None),
        ("nope", None),
        ("", None),
    ],
)
def test_resolve_bound_tool_name(spec: str, expected: str | None) -> None:
    assert resolve_bound_tool_name(spec, BOUND) == expected


def test_exact_bound_name_beats_the_stripped_one() -> None:
    assert resolve_bound_tool_name("montecarlo__lookup", frozenset({"montecarlo__lookup", "lookup"})) == (
        "montecarlo__lookup"
    )


def test_ambiguous_normalized_match_resolves_to_nothing() -> None:
    assert resolve_bound_tool_name("getAlerts", frozenset({"get_alerts", "get-alerts"})) is None


def test_bare_tool_names_without_bound_only_strips_the_server_prefix() -> None:
    assert bare_tool_names(["montecarlo__getAlerts", "grep"], label="x") == frozenset({"getAlerts", "grep"})


def test_bare_tool_names_with_bound_resolves_and_warns_once_per_unmatched_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    out = bare_tool_names(["montecarlo__getAlerts", "montecarlo__nope", "grep"], label="x", bound=BOUND)
    assert out == frozenset({"get_alerts", "nope", "grep"})
    assert caplog.text.count("matches no tool bound") == 1
    assert "montecarlo__nope" in caplog.text
