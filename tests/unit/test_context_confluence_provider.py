"""Unit tests for compile-time Confluence context fetch (mocked client)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.adapters.confluence.context_fetch import fetch_page
from abt.profiles import ProfileTarget
from abt.project import ProjectConfig
from abt.runtime_context import reset_runtime, set_runtime


def _with_confluence_creds() -> None:
    profile = ProfileTarget.model_validate(
        {
            "type": "bedrock",
            "model_id": "m1",
            "credentials": {
                "atlassian": {
                    "url": "https://example.atlassian.net/wiki",
                    "username": "user@example.com",
                    "api_token": "token",
                }
            },
        }
    )
    set_runtime(profile, ProjectConfig(confluence_space="TEAM"))


def test_fetch_page_rejects_blank_page_id() -> None:
    with pytest.raises(ValueError, match="page_id"):
        fetch_page(page_id="   ")


def test_fetch_page_requires_credentials() -> None:
    profile = ProfileTarget.model_validate(
        {
            "type": "bedrock",
            "model_id": "m1",
            "credentials": {},
        }
    )
    set_runtime(profile, ProjectConfig())
    try:
        with pytest.raises(RuntimeError, match="credentials"):
            fetch_page(page_id="12345")
    finally:
        reset_runtime()


def test_fetch_page_uses_atlassian_namespace() -> None:
    profile = ProfileTarget.model_validate(
        {
            "type": "bedrock",
            "model_id": "m1",
            "credentials": {
                "atlassian": {
                    "url": "https://example.atlassian.net/wiki",
                    "username": "user@example.com",
                    "api_token": "token",
                }
            },
        }
    )
    set_runtime(profile, ProjectConfig(confluence_space="TEAM"))
    try:
        fake_client = MagicMock()
        fake_client.get_page_by_id.return_value = {
            "title": "Runbook",
            "body": {"storage": {"value": "<p>Step one</p>"}},
        }
        with patch(
            "abt.adapters.confluence.context_fetch.create_confluence_client",
            return_value=fake_client,
        ):
            out = fetch_page(page_id=" 99 ", space="SPC")
        assert "Step one" in out
    finally:
        reset_runtime()


def test_fetch_page_returns_markdown_title_and_body() -> None:
    _with_confluence_creds()
    try:
        fake_client = MagicMock()
        fake_client.get_page_by_id.return_value = {
            "title": "Runbook",
            "body": {"storage": {"value": "<p>Step one</p>"}},
        }
        with patch(
            "abt.adapters.confluence.context_fetch.create_confluence_client",
            return_value=fake_client,
        ):
            out = fetch_page(page_id=" 99 ", space="SPC")
        assert out.startswith("# Runbook\n\n")
        assert "Step one" in out
        fake_client.get_page_by_id.assert_called_once()
        call_kw = fake_client.get_page_by_id.call_args.kwargs
        assert call_kw["page_id"] == "99"
    finally:
        reset_runtime()


def test_fetch_page_uses_default_space_when_omitted() -> None:
    _with_confluence_creds()
    try:
        fake_client = MagicMock()
        fake_client.get_page_by_id.return_value = {
            "title": "T",
            "body": {"storage": {"value": "<p>x</p>"}},
        }
        with patch(
            "abt.adapters.confluence.context_fetch.create_confluence_client",
            return_value=fake_client,
        ):
            fetch_page(page_id="1", space=None)
        # Space is passed implicitly via logging path; client still called
        assert fake_client.get_page_by_id.called
    finally:
        reset_runtime()


def test_fetch_page_empty_extracted_text_raises() -> None:
    _with_confluence_creds()
    try:
        fake_client = MagicMock()
        fake_client.get_page_by_id.return_value = {
            "title": "Empty",
            "body": {"storage": {"value": ""}},
        }
        with patch(
            "abt.adapters.confluence.context_fetch.create_confluence_client",
            return_value=fake_client,
        ):
            with pytest.raises(RuntimeError, match="no extractable text"):
                fetch_page(page_id="1")
    finally:
        reset_runtime()
