"""Tests for ``abt.contracts.credentials`` (Atlassian triple helpers)."""

from __future__ import annotations

from abt.contracts.credentials import atlassian_triple, atlassian_triple_complete


def test_atlassian_triple_accepts_url_or_server() -> None:
    assert atlassian_triple({"url": "https://x.net", "username": "u", "api_token": "t"}) == (
        "https://x.net",
        "u",
        "t",
    )
    assert atlassian_triple({"server": "https://x.net", "email": "e@x.com", "api_token": "t"}) == (
        "https://x.net",
        "e@x.com",
        "t",
    )


def test_atlassian_triple_complete_requires_all_three() -> None:
    assert atlassian_triple_complete({"url": "https://x", "username": "u", "api_token": "t"})
    assert not atlassian_triple_complete({"url": "https://x", "username": "u"})
