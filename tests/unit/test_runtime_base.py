"""Tests for ``abt.runtime.base`` helpers."""

from __future__ import annotations

from unittest.mock import patch

from abt.profiles import ProfileTarget
from abt.project import ProjectConfig
from abt.runtime.base import get_model
from abt.runtime_context import reset_runtime, set_runtime


def _profile() -> ProfileTarget:
    return ProfileTarget.model_validate(
        {
            "type": "bedrock",
            "model_id": "anthropic.claude-v2",
            "region": "us-east-1",
            "max_tokens": 4096,
            "temperature": 0.35,
        }
    )


def test_get_model_forwards_kwargs_to_create_model() -> None:
    set_runtime(_profile(), ProjectConfig())
    try:
        with patch("abt.runtime.base.create_model", autospec=True) as cm:
            get_model()
            cm.assert_called_once()
            assert cm.call_args.kwargs["model_id"] is None
            assert cm.call_args.kwargs["subagent"] is False
            assert cm.call_args.kwargs["extra_model_kwargs"] is None
    finally:
        reset_runtime()


def test_get_model_passes_extra_model_kwargs() -> None:
    set_runtime(_profile(), ProjectConfig())
    try:
        with patch("abt.runtime.base.create_model", autospec=True) as cm:
            get_model(extra_model_kwargs={"temperature": 0.9})
            assert cm.call_args.kwargs["extra_model_kwargs"] == {"temperature": 0.9}
    finally:
        reset_runtime()
