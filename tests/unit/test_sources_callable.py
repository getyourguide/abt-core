"""Unit tests for Jinja ``source()``/``upstream()`` placeholder callables."""

from __future__ import annotations

import pytest

from abt.sources.callable import WorkflowRefPlaceholderCallable


def test_workflow_ref_placeholder_reconstructs_literal_call_syntax() -> None:
    assert WorkflowRefPlaceholderCallable("upstream")("jira_ticket") == "{{ upstream('jira_ticket') }}"
    assert WorkflowRefPlaceholderCallable("source")("slack_thread") == "{{ source('slack_thread') }}"


def test_workflow_ref_placeholder_rejects_empty_name() -> None:
    ph = WorkflowRefPlaceholderCallable("source")
    with pytest.raises(ValueError, match="non-empty name"):
        ph("")
    with pytest.raises(ValueError, match="non-empty name"):
        ph("   ")


def test_workflow_ref_placeholder_strips_whitespace() -> None:
    assert WorkflowRefPlaceholderCallable("source")(" my_source ") == "{{ source('my_source') }}"
