"""Unit tests for thread_id resolution (full precedence matrix)."""

from __future__ import annotations

import pytest

from abt.checkpoint.thread_id import CheckpointConfigError, resolve_thread_id


def test_explicit_beats_all():
    result = resolve_thread_id(
        explicit="my-session",
        source_keys=["slack:C0123:1234", "jira:DATA-1"],
        agent_name="assistant",
        backend="sqlite",
    )
    assert result == "my-session"


def test_explicit_whitespace_stripped():
    result = resolve_thread_id(
        explicit="  padded  ",
        source_keys=[],
        agent_name="assistant",
        backend="memory",
    )
    assert result == "padded"


def test_source_keys_sorted_and_joined():
    result = resolve_thread_id(
        explicit=None,
        source_keys=["jira:DATA-42", "slack:C0123:1234567890.123"],
        agent_name="assistant",
        backend="sqlite",
    )
    assert result == "jira:DATA-42|slack:C0123:1234567890.123"


def test_source_keys_single():
    result = resolve_thread_id(
        explicit=None,
        source_keys=["slack:C0123:1234567890.123"],
        agent_name="assistant",
        backend="sqlite",
    )
    assert result == "slack:C0123:1234567890.123"


def test_source_keys_sorted_deterministically():
    # Same source_keys in different order → same result.
    keys_a = ["slack:C0123:111", "jira:PROJ-1"]
    keys_b = ["jira:PROJ-1", "slack:C0123:111"]
    assert resolve_thread_id(explicit=None, source_keys=keys_a, agent_name="a", backend="sqlite") == resolve_thread_id(
        explicit=None, source_keys=keys_b, agent_name="a", backend="sqlite"
    )


def test_empty_source_keys_filtered():
    result = resolve_thread_id(
        explicit=None,
        source_keys=["", None, "   ", "valid:key"],  # type: ignore[list-item]
        agent_name="assistant",
        backend="sqlite",
    )
    assert result == "valid:key"


def test_agent_name_fallback_for_memory_backend():
    result = resolve_thread_id(
        explicit=None,
        source_keys=[],
        agent_name="my-agent",
        backend="memory",
    )
    assert result == "my-agent"


def test_persistent_backend_no_thread_id_raises():
    with pytest.raises(CheckpointConfigError, match="Backend 'sqlite' requires a thread_id"):
        resolve_thread_id(
            explicit=None,
            source_keys=[],
            agent_name="my-agent",
            backend="sqlite",
        )


def test_persistent_backend_no_thread_id_bedrock_raises():
    with pytest.raises(CheckpointConfigError, match="Backend 'bedrock_agentcore' requires a thread_id"):
        resolve_thread_id(
            explicit=None,
            source_keys=[],
            agent_name="my-agent",
            backend="bedrock_agentcore",
        )


def test_explicit_empty_string_ignored():
    """Empty string explicit is treated as no explicit (falls through to sources)."""
    result = resolve_thread_id(
        explicit="",
        source_keys=["slack:C0123:111"],
        agent_name="assistant",
        backend="sqlite",
    )
    assert result == "slack:C0123:111"
