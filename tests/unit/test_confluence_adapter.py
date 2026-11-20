from __future__ import annotations

import sys
from types import SimpleNamespace

from abt.adapters.confluence.client import (
    build_page_url,
    confluence_credentials_configured,
    create_confluence_client,
    default_confluence_space,
    extract_page_text,
    extract_storage_text,
)
from abt.profiles import ProfileTarget
from abt.project import ProjectConfig
from abt.runtime_context import reset_runtime, set_runtime


def test_confluence_adapter_uses_runtime_profile_and_project_config() -> None:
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
    project_cfg = ProjectConfig(confluence_space="MOCK")
    set_runtime(profile, project_cfg)
    try:
        assert default_confluence_space() == "MOCK"
        assert confluence_credentials_configured() is True
    finally:
        reset_runtime()


def test_extract_storage_text_handles_empty() -> None:
    assert extract_storage_text("") == ""


def test_extract_storage_text_strips_html() -> None:
    out = extract_storage_text("<p>Hello <b>world</b></p>")
    assert "Hello" in out
    assert "world" in out


def test_extract_page_text_reads_storage_path() -> None:
    page = {"body": {"storage": {"value": "<p>Runbook content</p>"}}}
    assert "Runbook content" in extract_page_text(page)


def test_build_page_url_uses_configured_base() -> None:
    url = build_page_url(space="MOCK", page_id="123", base_url="https://example.atlassian.net")
    assert url == "https://example.atlassian.net/wiki/spaces/MOCK/pages/123"


def test_create_confluence_client_passes_timeout(monkeypatch) -> None:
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
    project_cfg = ProjectConfig(confluence_space="MOCK")
    set_runtime(profile, project_cfg)

    calls: list[dict] = []

    class _FakeConfluence:
        def __init__(self, **kwargs):
            calls.append(kwargs)

    monkeypatch.setitem(sys.modules, "atlassian", SimpleNamespace(ConfluenceServer=_FakeConfluence))
    try:
        create_confluence_client(timeout=5)
    finally:
        reset_runtime()

    assert len(calls) == 1
    assert calls[0]["timeout"] == 5
