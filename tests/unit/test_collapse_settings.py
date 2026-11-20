"""Unit tests for message collapse settings mapping (no LLM / no graph).

Enablement is declared via the ``middleware:`` list; these tests cover the
YAML-dict → :class:`CollapseSettings` mapping and middleware construction.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.infra import collapse as collapse_mod
from abt.infra.collapse import CollapseSettings, build_collapse_middleware


def settings_from_merged_dict(merged: dict) -> CollapseSettings:
    return CollapseSettings.model_validate(merged)


def test_collapse_settings_defaults() -> None:
    s = CollapseSettings()
    assert s.collapse_tools is None
    assert s.min_group_size == 2


def test_settings_from_dict_maps_fields() -> None:
    s = settings_from_merged_dict({"min_group_size": 4})
    assert s.min_group_size == 4
    assert s.collapse_tools is None


@pytest.mark.parametrize("bad", [1, "not_a_number"])
def test_invalid_min_group_size_is_rejected(bad: object) -> None:
    with pytest.raises(ValueError, match="min_group_size"):
        settings_from_merged_dict({"min_group_size": bad})


def test_tools_normalised_to_frozenset() -> None:
    s = settings_from_merged_dict({"collapse_tools": ["read_file", "grep", "read_file"]})
    assert s.bare_collapse_tools == frozenset({"read_file", "grep"})


def test_mcp_server_prefix_stripped_from_tools() -> None:
    """<server>__<tool> spec syntax is accepted; the server prefix is stripped
    so CollapseMiddleware receives the bare name that appears in AIMessage.tool_calls."""
    s = settings_from_merged_dict(
        {
            "collapse_tools": [
                "github__get_file_contents",
                "github__search_code",
                "montecarlo__getTable",
                "read_file",  # bare name also still works
            ],
        }
    )
    assert s.bare_collapse_tools == frozenset({"get_file_contents", "search_code", "getTable", "read_file"})


def test_mcp_server_prefix_mixed_with_bare_names() -> None:
    """Duplicates produced by stripping (e.g. 'grep' and 'github__grep') are deduplicated."""
    s = settings_from_merged_dict({"collapse_tools": ["grep", "github__grep"]})
    assert s.bare_collapse_tools == frozenset({"grep"})


def test_cross_server_collision_logs_warning(caplog: pytest.LogCaptureFixture) -> None:
    """Two different server-prefixed specs that normalise to the same bare name emit a WARNING
    because CollapseMiddleware cannot distinguish tool calls by origin server."""
    s = settings_from_merged_dict({"collapse_tools": ["github__search_code", "gitlab__search_code"]})
    # Both entries normalise to the same bare name — only one entry in the frozenset.
    assert s.bare_collapse_tools == frozenset({"search_code"})
    assert "search_code" in caplog.text
    assert "treated as one" in caplog.text


def test_empty_tools_list_yields_none() -> None:
    s = settings_from_merged_dict({"collapse_tools": []})
    assert s.bare_collapse_tools is None


def test_build_collapse_middleware_logs_warning_when_missing(caplog: pytest.LogCaptureFixture) -> None:
    with patch.object(collapse_mod, "_COLLAPSE_AVAILABLE", False):
        result = build_collapse_middleware(CollapseSettings())
    assert result == []
    assert "langchain-collapse is not installed" in caplog.text


def test_build_collapse_middleware_passes_settings_through() -> None:
    mock_mw = MagicMock(name="CollapseMiddleware_instance")
    mock_cls = MagicMock(return_value=mock_mw)
    with (
        patch.object(collapse_mod, "_COLLAPSE_AVAILABLE", True),
        patch.object(collapse_mod, "CollapseMiddleware", mock_cls),
    ):
        result = build_collapse_middleware(CollapseSettings(min_group_size=3))

    assert result == [mock_mw]
    mock_cls.assert_called_once_with(collapse_tools=None, min_group_size=3)


def test_build_collapse_middleware_passes_custom_tools() -> None:
    mock_mw = MagicMock(name="CollapseMiddleware_instance")
    mock_cls = MagicMock(return_value=mock_mw)
    with (
        patch.object(collapse_mod, "_COLLAPSE_AVAILABLE", True),
        patch.object(collapse_mod, "CollapseMiddleware", mock_cls),
    ):
        result = build_collapse_middleware(CollapseSettings(collapse_tools=["github__read_file", "grep"]))

    assert result == [mock_mw]
    mock_cls.assert_called_once_with(collapse_tools=frozenset({"read_file", "grep"}), min_group_size=2)


def test_build_collapse_middleware_resolves_spec_keys_to_bound_tool_names() -> None:
    mock_cls = MagicMock()
    with (
        patch.object(collapse_mod, "_COLLAPSE_AVAILABLE", True),
        patch.object(collapse_mod, "CollapseMiddleware", mock_cls),
    ):
        build_collapse_middleware(
            CollapseSettings(collapse_tools=["montecarlo__getAlerts", "read_file"]),
            tool_names=frozenset({"get_alerts", "read_file"}),
        )

    mock_cls.assert_called_once_with(collapse_tools=frozenset({"get_alerts", "read_file"}), min_group_size=2)


def test_bound_tool_names_resolve_spec_keys_and_leave_default_untouched() -> None:
    s = CollapseSettings(collapse_tools=["montecarlo__getAlerts"])
    assert s.resolve_collapse_tools(frozenset({"get_alerts"})) == frozenset({"get_alerts"})
    assert s.bare_collapse_tools == frozenset({"getAlerts"})
    assert CollapseSettings().resolve_collapse_tools(frozenset({"get_alerts"})) is None
