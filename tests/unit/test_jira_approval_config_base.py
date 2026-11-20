"""Unit tests for :class:`abt.adapters.jira._common.JiraApprovalConfigBase`."""

from __future__ import annotations

from abt.adapters.jira._common import JiraApprovalConfigBase


def test_server_field_strips_wiki_suffix() -> None:
    """credentials.atlassian.url is shared with Confluence; Jira's client 404s on the /wiki base."""
    cfg = JiraApprovalConfigBase(
        url="https://example.atlassian.net/wiki",
        username="user@example.com",
        api_token="token123",
        project="OPS",
    )
    assert cfg.server == "https://example.atlassian.net"


def test_server_field_tolerates_bare_root() -> None:
    cfg = JiraApprovalConfigBase(
        server="https://example.atlassian.net",
        email="user@example.com",
        api_token="token123",
        project="OPS",
    )
    assert cfg.server == "https://example.atlassian.net"
