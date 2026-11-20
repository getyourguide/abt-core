"""Loop reflect injection when the agent has an output_schema contract."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel

from abt.core.components.output_schema_step import apply_output_schema_validation
from abt.core.components.types import RunResult
from abt.infra.llm.loop_detection import LoopDetectionMiddleware, LoopDetectionSettings
from abt.infra.llm.loop_detection_handlers import (
    DetectorHit,
    HandlerRuntime,
    handle_detector_hit_async,
    reflect_injection_body,
)
from abt.infra.stream_adapter import StreamRunState, apply_stream_chunk, finalize_stream_text
from abt.runtime import AgentConfig


def _empty_only_settings(**overrides: Any) -> LoopDetectionSettings:
    return LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        on_warning="reflect",
        on_critical="terminate",
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        same_tool_repeat=False,
        **overrides,
    )


def _empty_tool_msg(name: str, content: str = "") -> SimpleNamespace:
    return SimpleNamespace(type="tool", name=name, content=content, status="success")


def test_reflect_injection_body_with_output_schema_uses_directive() -> None:
    hit = DetectorHit(level="warn", detector="same_tool_repeat", reason="task x5", mode="reflect")
    body = reflect_injection_body(
        hit,
        "## Summary of Verified Findings\nWorkflow lag confirmed.\n\n## Concrete Next Step\nCheck Airflow DAG.",
        output_schema_tool_name="DataPlatformResponse",
    )
    assert "[loop_detection:same_tool_repeat]" in body
    assert "DataPlatformResponse" in body
    assert "do not write slack markdown" in body.lower()
    assert "## Summary" not in body
    assert "Workflow lag confirmed" in body


def test_reflect_injection_body_without_output_schema_keeps_full_reflection() -> None:
    hit = DetectorHit(level="warn", detector="same_tool_repeat", reason="task x5", mode="reflect")
    reflection = "Early reflection summary."
    body = reflect_injection_body(hit, reflection, output_schema_tool_name=None)
    assert body == "[loop_detection:same_tool_repeat] Early reflection summary."


@pytest.mark.asyncio
async def test_on_warning_reflect_with_output_schema_injects_directive() -> None:
    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                content="## Summary\n\n## Next Step\nDo not make further task calls.",
            )

    settings = _empty_only_settings()
    mw = LoopDetectionMiddleware(
        settings,
        reflection_model=_FakeModel(),
        output_schema_tool_name="SmokeAnswer",
    )
    msgs = [_empty_tool_msg("git_exec", "")] * 4
    result = await mw.abefore_model({"messages": msgs}, None)
    assert result is not None
    injected = result["messages"][0].content
    assert "SmokeAnswer" in injected
    assert "do not write slack markdown" in injected.lower()
    assert "## Summary" not in injected
    assert "Do not make further task calls." in injected


@pytest.mark.asyncio
async def test_on_critical_reflect_with_output_schema_defers_exit_for_structured_turn() -> None:
    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(
                content="## Summary\nWorkflow lag confirmed.\n\n## Next Step\nCheck DAG.",
            )

    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        on_warning="reflect",
        on_critical="reflect",
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        same_tool_repeat=False,
    )
    mw = LoopDetectionMiddleware(
        settings,
        reflection_model=_FakeModel(),
        output_schema_tool_name="SmokeAnswer",
    )
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = await mw.abefore_model({"messages": msgs}, None)
    assert result is not None
    assert result.get("jump_to") != "end"
    injected = result["messages"][0].content
    assert "SmokeAnswer" in injected
    assert "do not write slack markdown" in injected.lower()
    assert "## Summary" not in injected
    assert "Workflow lag confirmed" in injected
    assert result["loop_detection_synthesis_requested"] is True
    assert result["loop_detection_synthesis_exits_run"] is True
    assert result["loop_detection_run_blocked"] is True

    # `messages` uses LangGraph's `add_messages` append reducer in the real graph — merge
    # it that way here too, rather than letting `**result` clobber the prior history, so
    # this test doesn't hide a bug that only shows up with the full message list present.
    non_message_updates = {k: v for k, v in result.items() if k != "messages"}
    state_after_abefore_model = {"messages": [*msgs, *result.get("messages", [])], **non_message_updates}
    exit_update = mw.after_model(state_after_abefore_model, None)
    assert exit_update is not None
    assert exit_update.get("jump_to") == "end"


@pytest.mark.asyncio
async def test_on_critical_reflect_without_output_schema_still_jumps_to_end() -> None:
    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(content="Partial findings from reflection.")

    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=3,
        critical_threshold=5,
        on_warning="reflect",
        on_critical="reflect",
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        same_tool_repeat=False,
    )
    mw = LoopDetectionMiddleware(settings, reflection_model=_FakeModel())
    msgs = [_empty_tool_msg("git_exec", "")] * 7
    result = await mw.abefore_model({"messages": msgs}, None)
    assert result is not None
    assert result.get("jump_to") == "end"
    assert "Partial findings" in result["messages"][0].content


class _SmokeAnswer(BaseModel):
    message: str
    score: float


@pytest.mark.asyncio
async def test_critical_reflect_output_schema_final_turn_validates_structured_output() -> None:
    """Critical reflect defers exit; structured tool call from the final turn validates."""

    class _FakeModel:
        async def ainvoke(self, messages: list[Any]) -> SimpleNamespace:
            return SimpleNamespace(content="## Summary\nUse evidence above.")

    hit = DetectorHit(
        level="critical",
        detector="empty_tool_output",
        reason="git_exec x7",
        mode="reflect",
    )
    runtime = HandlerRuntime()
    update = await handle_detector_hit_async(
        hit,
        [],
        runtime=runtime,
        reflection_model=_FakeModel(),
        reflection_settings=None,
        output_schema_tool_name="SmokeAnswer",
    )
    assert update is not None
    assert update.get("jump_to") != "end"
    assert runtime.synthesis_requested is True

    state = StreamRunState(output_schema_tool_name="SmokeAnswer")

    class _FakeSink:
        def tick(self) -> None:
            pass

        def append_supervisor_token(self, text: str) -> None:
            pass

        def append_progress_markdown(self, markdown: str) -> None:
            pass

    sink = _FakeSink()
    tc = SimpleNamespace(name="SmokeAnswer", args={"message": "final", "score": 0.99})
    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    run_text, fallback = finalize_stream_text(state)
    assert run_text == '{"message":"final","score":0.99}'

    cfg = AgentConfig(name="smoke", system_prompt="s", output_schema=_SmokeAnswer)
    result = apply_output_schema_validation(
        cfg,
        RunResult(ok=True, text=run_text, warning="loop_detected"),
        contract_fallback_text=fallback,
    )
    assert result.ok is True
    assert result.structured == {"message": "final", "score": 0.99}
