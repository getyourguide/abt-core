"""Tests for typed non-agent configuration models."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from abt.infra.config.config_models import McpSourceJson


def test_mcp_source_json_infers_transport():
    model = McpSourceJson.model_validate({"url": "https://example.com"})
    assert model.url == "https://example.com"


def test_mcp_source_json_rejects_unknown_key():
    with pytest.raises(ValidationError):
        McpSourceJson.model_validate({"type": "http", "url": "https://x", "extra": True})
