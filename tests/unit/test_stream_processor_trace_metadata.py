"""Verify meta:/tags: frontmatter values reach agent.astream's RunnableConfig."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from abt.core.components.stream_processor import run_agent_stream
from abt.infra.llm.logging_callback import TokenAuditCallback
from abt.output.sink import NullRunOutputSink


@pytest.mark.asyncio
async def test_run_agent_stream_passes_metadata_and_tags_to_astream_config() -> None:
    captured: dict[str, object] = {}

    async def astream(_graph_input, *, config, **_kw):
        captured["config"] = config
        return
        yield {}  # pragma: no cover

    await run_agent_stream(
        agent=SimpleNamespace(astream=astream),
        initial_messages=[],
        skill_files={},
        sink=NullRunOutputSink(),
        thread_id="t1",
        stream_callbacks=[TokenAuditCallback()],
        run_id="run-meta",
        agent_name="agent-a",
        metadata={"team": "growth"},
        tags=["finance", "tier-1"],
    )

    config = captured["config"]
    assert config["metadata"] == {"team": "growth"}
    assert config["tags"] == ["finance", "tier-1"]


@pytest.mark.asyncio
async def test_run_agent_stream_defaults_metadata_and_tags_empty() -> None:
    captured: dict[str, object] = {}

    async def astream(_graph_input, *, config, **_kw):
        captured["config"] = config
        return
        yield {}  # pragma: no cover

    await run_agent_stream(
        agent=SimpleNamespace(astream=astream),
        initial_messages=[],
        skill_files={},
        sink=NullRunOutputSink(),
        thread_id="t1",
        stream_callbacks=[TokenAuditCallback()],
        run_id="run-meta-default",
        agent_name="agent-a",
    )

    config = captured["config"]
    assert config["metadata"] == {}
    assert config["tags"] == []
