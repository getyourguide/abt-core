"""Unit tests for dispatch-only flag parsing and validation."""

from __future__ import annotations

import pytest

from abt.commands.dispatch_flags import (
    parse_mock_sources,
    validate_mock_sources_for_agent,
)


def test_validate_mock_sources_rejects_unknown_keys() -> None:
    with pytest.raises(ValueError, match="Unknown mock source name\\(s\\): pagerduty"):
        validate_mock_sources_for_agent(
            {"slack_thread": "stub", "pagerduty": "other"},
            agent_source_names={"slack_thread"},
        )


def test_validate_mock_sources_allows_subset() -> None:
    validate_mock_sources_for_agent(
        {"slack_thread": "stub"},
        agent_source_names={"slack_thread", "pagerduty"},
    )


def test_parse_mock_sources_rewords_template_var_errors() -> None:
    with pytest.raises(ValueError, match="--mock-sources must be"):
        parse_mock_sources("not-a-dict")


def test_parse_mock_sources_parses_yaml_dict() -> None:
    assert parse_mock_sources('{jira_ticket: "body"}') == {"jira_ticket": "body"}
