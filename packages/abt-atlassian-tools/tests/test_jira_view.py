"""Unit tests for Confluence page ref parsing and jira_view integration."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from abt.integrations._resilience import IntegrationError
from abt.integrations.atlassian.search import fetch_jira_issue, parse_confluence_page_ref


def test_parse_confluence_page_ref_bare_id() -> None:
    assert parse_confluence_page_ref("123456") == "123456"


def test_parse_confluence_page_ref_from_url() -> None:
    url = "https://acme.atlassian.net/wiki/spaces/DP/pages/987654321/Title"
    assert parse_confluence_page_ref(url) == "987654321"


def test_parse_confluence_page_ref_invalid() -> None:
    with pytest.raises(ValueError, match="Could not parse"):
        parse_confluence_page_ref("not-a-url")


@patch("abt.integrations.atlassian.search.jira_client")
@patch("abt.integrations.atlassian.search._atlassian_call")
def test_fetch_jira_issue_formats(mock_call, mock_client) -> None:
    issue = MagicMock()
    issue.key = "ENG-1"
    issue.fields.summary = "Test"
    issue.fields.status.name = "Open"
    issue.fields.assignee.displayName = "Alice"
    issue.fields.priority.name = "High"
    issue.fields.description = "Body"
    mock_client.return_value = (MagicMock(), "https://jira.example.com")
    mock_call.side_effect = [issue, []]  # the issue, then its newest comments
    out = fetch_jira_issue("ENG-1")
    assert "ENG-1" in out
    assert "Test" in out


@patch("abt.integrations.atlassian.search.jira_client")
@patch("abt.integrations.atlassian.search._atlassian_call")
def test_fetch_jira_issue_raises_integration_error(mock_call, mock_client) -> None:
    mock_client.return_value = (MagicMock(), "https://jira.example.com")
    mock_call.side_effect = IntegrationError("jira_view failed: not found", status_code=404)
    with pytest.raises(IntegrationError):
        fetch_jira_issue("ENG-404")
