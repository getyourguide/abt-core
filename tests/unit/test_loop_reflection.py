"""Unit tests for loop reflection context curation and model invoke."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from abt.infra.llm.loop_reflection import ReflectionSettings, curate_messages_for_reflection, invoke_loop_reflection


def test_curate_messages_truncates_oversized_single_message() -> None:
    huge = SimpleNamespace(type="human", content="x" * 10_000, name="")
    settings = ReflectionSettings(max_context_messages=5, max_context_chars=500)
    curated = curate_messages_for_reflection([huge], settings)
    assert len(curated) == 1
    assert len(curated[0].content) <= 500


def test_curate_messages_respects_char_budget_across_messages() -> None:
    msgs = [SimpleNamespace(type="human", content="a" * 200, name="") for _ in range(5)]
    settings = ReflectionSettings(max_context_messages=5, max_context_chars=450)
    curated = curate_messages_for_reflection(msgs, settings)
    assert len(curated[0].content) <= 450


@pytest.mark.asyncio
async def test_invoke_loop_reflection_bind_typeerror_falls_back_to_unbound() -> None:
    class _BindRejectModel:
        def bind(self, **kwargs):  # type: ignore[no-untyped-def]
            raise TypeError("unsupported kwargs")

        ainvoke = AsyncMock(return_value=SimpleNamespace(content="reflection ok"))

    model = _BindRejectModel()
    text = await invoke_loop_reflection(
        model=model,
        messages=[SimpleNamespace(type="human", content="hi", name="")],
        settings=ReflectionSettings(max_tokens=128),
        loop_reason="loop",
        detector="empty_tool_output",
        level="critical",
    )
    assert text == "reflection ok"
    model.ainvoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_invoke_loop_reflection_extracts_text_from_list_content() -> None:
    class _ListContentModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                content=[{"type": "text", "text": "Workflow lag confirmed. Check DAG next."}],
            )

    text = await invoke_loop_reflection(
        model=_ListContentModel(),
        messages=[],
        settings=ReflectionSettings(),
        loop_reason="empty x4",
        detector="empty_tool_output",
        level="critical",
    )
    assert text == "Workflow lag confirmed. Check DAG next."


def test_curate_messages_drops_reasoning_blocks_but_keeps_tool_calls() -> None:
    ai = SimpleNamespace(
        type="ai",
        name="",
        content=[
            {"type": "thinking", "thinking": "", "signature": "CAQSuREK"},
            {"type": "reasoning_content", "reasoning_content": {"text": "hmm", "signature": "EtwH"}},
            {"type": "text", "text": "Checking the DAG."},
            {"type": "tool_use", "name": "get_dag", "input": {"dag": "x"}},
        ],
    )
    out = curate_messages_for_reflection([ai], ReflectionSettings())[0].content
    assert "Checking the DAG." in out
    assert "get_dag" in out
    assert "signature" not in out
    assert "hmm" not in out
