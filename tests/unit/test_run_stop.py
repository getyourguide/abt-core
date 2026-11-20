"""A guard that ends a run never writes the answer: only the model does.

Covers the contract in :mod:`abt.infra.llm.run_stop` end to end: every guard's closing message,
how it reaches ``RunResult.stop``, and what a downstream agent is told about a stopped upstream.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from abt.contracts.types import RunResult, RunStop
from abt.core.components.dependency_executor import (
    UPSTREAM_STOPPED_NOTICE,
    _upstream_block_for_result,
    upstream_stopped_notice,
)
from abt.core.orchestrator.head_execution import _build_head_run_result
from abt.core.orchestrator.workflow_executor import execute_workflow
from abt.infra.llm.constants import (
    ABT_RUN_WARNING_BUDGET,
    ABT_RUN_WARNING_LOOP,
    ABT_RUN_WARNING_TIMEOUT,
)
from abt.infra.llm.loop_detection import LoopDetectionMiddleware, LoopDetectionSettings
from abt.infra.llm.loop_detection_handlers import DetectorHit, HandlerRuntime, handle_detector_hit_async
from abt.infra.llm.progress_tracker import (
    ABT_RUN_WARNING_STAGNATION,
    ProgressTrackerMiddleware,
    ProgressTrackerSettings,
)
from abt.infra.llm.run_stop import (
    GUARD_SUMMARY_KEY,
    SYNTHESIS_TRIGGER,
    finalize_stopped_run,
    stop_from_message,
    stop_message,
)
from abt.infra.llm.run_timeout_middleware import RunTimeoutMiddleware
from abt.infra.llm.synthesis import SynthesisSettings, invoke_synthesis
from abt.infra.llm.token_budget_middleware import AbtModelCallLimitMiddleware, TokenBudgetMiddleware
from abt.infra.stream_adapter import StreamRunState, apply_stream_chunk
from abt.workflows import WorkflowResource
from abt.workflows.desugar import desugar_steps

# What an operator reads in logs; none of it may reach the answer text.
_GUARD_PROSE = ("loop detected", "rollback", "token budget", "budget exhausted", "progress stalled", "limits exceeded")


def _assert_no_guard_prose(message: Any) -> None:
    text = str(message.content).lower()
    assert not any(phrase in text for phrase in _GUARD_PROSE), text


def _runtime() -> None:
    return None


class _SynthesisModel:
    """Stands in for the synthesis chat model; records what it was asked."""

    def __init__(self, answer: str = "The group lacks the grant; a PR is needed.") -> None:
        self.answer = answer
        self.prompts: list[str] = []

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        self.prompts.append("\n".join(str(m.content) for m in messages))
        return AIMessage(content=self.answer)


def _synthesis(model: _SynthesisModel) -> dict[str, Any]:
    return {"synthesis_model_factory": lambda: model, "synthesis_settings": SynthesisSettings(model="fake")}


# --------------------------------------------------------------------------- #
# The primitives
# --------------------------------------------------------------------------- #


def test_stop_message_carries_typed_metadata_and_only_the_given_text() -> None:
    msg = stop_message(ABT_RUN_WARNING_LOOP, detector="ping_pong", reason="a<->b 6x")
    assert msg.content == ""
    assert stop_from_message(msg) == RunStop(kind="loop_detected", detector="ping_pong", reason="a<->b 6x")


def test_stop_from_message_is_none_for_an_ordinary_message() -> None:
    assert stop_from_message(AIMessage(content="hello")) is None


@pytest.mark.asyncio
async def test_finalize_stopped_run_asks_the_model_without_the_guard_reason() -> None:
    model = _SynthesisModel()
    result = await finalize_stopped_run(
        kind=ABT_RUN_WARNING_LOOP,
        detector="thread_chars",
        reason="Thread size is 303506 chars",
        messages=[HumanMessage(content="why did I lose access?")],
        **_synthesis(model),
    )
    closing = result["messages"][0]
    assert result["jump_to"] == "end"
    assert closing.content == model.answer
    assert stop_from_message(closing).reason == "Thread size is 303506 chars"
    assert SYNTHESIS_TRIGGER in model.prompts[0]
    assert "303506" not in model.prompts[0], "the operator-facing reason must not reach the model"


@pytest.mark.asyncio
async def test_finalize_stopped_run_without_a_synthesis_model_ends_with_no_answer() -> None:
    result = await finalize_stopped_run(
        kind=ABT_RUN_WARNING_BUDGET,
        messages=[],
        synthesis_model_factory=None,
        synthesis_settings=None,
    )
    assert result["messages"][0].content == ""
    assert stop_from_message(result["messages"][0]).kind == "budget_exhausted"


def _unresolvable_model() -> Any:
    raise ValueError("unknown model id")


@pytest.mark.asyncio
async def test_a_synthesis_model_that_cannot_be_resolved_gives_no_answer_instead_of_crashing() -> None:
    """A guard is already ending the run; a bad ``synthesis_model`` id must not turn that into an exception."""
    text = await invoke_synthesis(
        model_factory=_unresolvable_model,
        messages=[HumanMessage(content="q")],
        settings=SynthesisSettings(model="nope"),
        trigger_reason=SYNTHESIS_TRIGGER,
    )
    assert text == ""

    result = await finalize_stopped_run(
        kind=ABT_RUN_WARNING_LOOP,
        messages=[HumanMessage(content="q")],
        synthesis_model_factory=_unresolvable_model,
        synthesis_settings=SynthesisSettings(model="nope"),
    )
    assert result["jump_to"] == "end"
    assert result["messages"][0].content == ""
    assert stop_from_message(result["messages"][0]).kind == ABT_RUN_WARNING_LOOP


# --------------------------------------------------------------------------- #
# Every guard's exit, with and without a synthesis model
# --------------------------------------------------------------------------- #


def _loop_middleware(on_critical: str, **kwargs: Any) -> LoopDetectionMiddleware:
    settings = LoopDetectionSettings(
        enabled=True,
        warn_threshold=2,
        critical_threshold=3,
        on_warning="advise",
        on_critical=on_critical,  # type: ignore[arg-type]
        generic_repeat=False,
        poll_no_progress=False,
        ping_pong=False,
        tool_error_repeat=False,
        empty_tool_output=True,
        same_tool_repeat=False,
    )
    return LoopDetectionMiddleware(settings, **kwargs)


def _empty_results(n: int = 4) -> dict[str, Any]:
    msgs: list[Any] = [HumanMessage(content="q", id="h")]
    for i in range(n):
        msgs.append(AIMessage(content="", tool_calls=[{"id": f"c{i}", "name": "grep", "args": {"i": i}}], id=f"a{i}"))
        msgs.append(ToolMessage(content="", tool_call_id=f"c{i}", name="grep", id=f"t{i}"))
    return {"messages": msgs}


@pytest.mark.asyncio
@pytest.mark.parametrize("on_critical", ["terminate", "rollback"])
async def test_loop_exit_without_synthesis_has_no_prose(on_critical: str) -> None:
    mw = _loop_middleware(on_critical)
    state = _empty_results()
    state.update(mw.before_agent(state, _runtime()) or {})
    state["loop_detection_rolled_back"] = ["empty_tool_output"]  # rollback already spent
    result = await mw.abefore_model(state, _runtime())
    assert result is not None
    closing = result["messages"][-1]
    _assert_no_guard_prose(closing)
    assert closing.content == ""
    assert stop_from_message(closing).kind == ABT_RUN_WARNING_LOOP
    assert stop_from_message(closing).detector == "empty_tool_output"


@pytest.mark.asyncio
async def test_synthesize_exit_ends_with_the_models_answer() -> None:
    model = _SynthesisModel()
    mw = _loop_middleware("synthesize", **_synthesis(model))
    state = _empty_results()
    state.update(mw.before_agent(state, _runtime()) or {})
    result = await mw.abefore_model(state, _runtime())
    assert result is not None
    assert result["jump_to"] == "end"
    assert result["messages"][-1].content == model.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("on_critical", ["terminate", "rollback"])
async def test_terminate_and_an_exhausted_rollback_make_no_model_call(on_critical: str) -> None:
    """``terminate`` is documented as zero LLM calls; a configured synthesis model must not change its cost."""
    model = _SynthesisModel()
    mw = _loop_middleware(on_critical, **_synthesis(model))
    state = _empty_results()
    state.update(mw.before_agent(state, _runtime()) or {})
    state["loop_detection_rolled_back"] = ["empty_tool_output"]
    result = await mw.abefore_model(state, _runtime())
    assert result is not None and result["jump_to"] == "end"
    assert result["messages"][-1].content == ""
    assert model.prompts == []


@pytest.mark.asyncio
async def test_executor_synthesis_turn_closes_with_the_detector_recorded() -> None:
    mw = _loop_middleware("synthesize")
    state = _empty_results()
    state.update(mw.before_agent(state, _runtime()) or {})
    first = await mw.abefore_model(state, _runtime())
    assert first is not None and "jump_to" not in first
    # The injected prompt is an instruction to answer, not a notice for the model to report.
    prompt = first["messages"][-1].content
    assert "detected" not in prompt.lower() and "empty_tool_output" not in prompt
    state.update(first)
    closing = (await mw.aafter_model(state, _runtime()))["messages"][0]
    assert closing.content == ""
    assert stop_from_message(closing).detector == "empty_tool_output"


@pytest.mark.asyncio
async def test_reflect_failure_exit_has_no_prose() -> None:
    hit = DetectorHit(level="critical", detector="ping_pong", reason="a<->b", mode="reflect")
    result = await handle_detector_hit_async(
        hit,
        [],
        runtime=HandlerRuntime(),
        reflection_model=None,
        reflection_settings=None,
    )
    assert result is not None
    _assert_no_guard_prose(result["messages"][-1])


def test_token_budget_exit_has_no_prose() -> None:
    mw = TokenBudgetMiddleware(max_total_tokens=10)
    ai = AIMessage(content="x", usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25})
    result = mw.after_model({"messages": [ai], "_abt_total_tokens": 0}, _runtime())
    assert result is not None
    closing = result["messages"][-1]
    _assert_no_guard_prose(closing)
    assert stop_from_message(closing).kind == ABT_RUN_WARNING_BUDGET


@pytest.mark.asyncio
async def test_token_budget_exit_with_synthesis_ends_with_the_models_answer() -> None:
    model = _SynthesisModel()
    mw = TokenBudgetMiddleware(max_total_tokens=10, **_synthesis(model))
    result = await mw.aafter_model({"messages": [_crossing_tool_turn()], "_abt_total_tokens": 0}, _runtime())
    assert result is not None
    assert result["messages"][-1].content == model.answer
    assert result["_abt_total_tokens"] == 25


@pytest.mark.asyncio
async def test_a_budget_crossed_by_the_final_answer_records_the_stop_and_leaves_the_answer_alone() -> None:
    """The answer is already written; a synthesis turn on top of it would only restate or contradict it."""
    model = _SynthesisModel()
    mw = TokenBudgetMiddleware(max_total_tokens=10, **_synthesis(model))
    final = AIMessage(
        content="The group lacks the grant.",
        usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
    )
    result = await mw.aafter_model({"messages": [final], "_abt_total_tokens": 0}, _runtime())
    assert result is not None
    assert model.prompts == []
    assert stop_from_message(result["messages"][-1]).kind == ABT_RUN_WARNING_BUDGET
    assert result["messages"][-1].content == ""


@pytest.mark.asyncio
async def test_progress_stagnation_on_a_substantive_final_answer_does_not_synthesize() -> None:
    model = _SynthesisModel()
    state = {"messages": [*_stalled_state()["messages"][:-1], AIMessage(content="The group lacks the grant. " * 20)]}
    result = await _stalling_tracker(**_synthesis(model)).aafter_model(state, _runtime())
    assert result is not None
    assert model.prompts == []
    assert stop_from_message(result["messages"][0]).kind == ABT_RUN_WARNING_STAGNATION


@pytest.mark.asyncio
async def test_model_call_limit_exit_with_synthesis_ends_with_the_models_answer() -> None:
    model = _SynthesisModel()
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end", **_synthesis(model))
    state = {"messages": [HumanMessage(content="q")], "run_model_call_count": 1, "thread_model_call_count": 0}
    result = await mw.abefore_model(state, _runtime())
    assert result is not None and result["jump_to"] == "end"
    closing = result["messages"][-1]
    assert closing.content == model.answer
    stop = stop_from_message(closing)
    assert stop.detector == "model_call_limit" and stop.reason.startswith("Model call limits exceeded")


def test_model_call_limit_exit_has_no_prose() -> None:
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end")
    state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    result = mw.before_model(state, _runtime())
    assert result is not None
    closing = result["messages"][0]
    _assert_no_guard_prose(closing)
    assert stop_from_message(closing).detector == "model_call_limit"


@pytest.mark.asyncio
async def test_model_call_limit_async_path_keeps_the_original_reason() -> None:
    """LangChain's async hook calls ``before_model``, so the exit was tagged twice and lost its reason."""
    mw = AbtModelCallLimitMiddleware(run_limit=1, exit_behavior="end")
    state = {"messages": [], "run_model_call_count": 1, "thread_model_call_count": 0}
    result = await mw.abefore_model(state, _runtime())
    assert result is not None
    assert stop_from_message(result["messages"][0]).reason.startswith("Model call limits exceeded")


def test_run_timeout_exit_has_no_prose() -> None:
    mw = RunTimeoutMiddleware(graceful_timeout_seconds=10.0)
    closing = mw.after_model({"messages": [], "run_timeout_synthesis_requested": True}, _runtime())["messages"][0]
    _assert_no_guard_prose(closing)
    assert stop_from_message(closing).kind == ABT_RUN_WARNING_TIMEOUT


def _crossing_tool_turn() -> AIMessage:
    """A model turn that crosses a 10-token budget while still investigating (it is not the answer)."""
    return AIMessage(
        content="",
        tool_calls=[{"id": "c", "name": "grep", "args": {}}],
        usage_metadata={"input_tokens": 20, "output_tokens": 5, "total_tokens": 25},
    )


def _stalled_state() -> dict[str, Any]:
    return {"messages": [AIMessage(content="ok") for _ in range(4)]}


def _stalling_tracker(**kwargs: Any) -> ProgressTrackerMiddleware:
    settings = ProgressTrackerSettings(warmup_calls=4, check_interval=1, min_progress_rate=0.9)
    return ProgressTrackerMiddleware(settings, **kwargs)


def test_progress_tracker_exit_has_no_prose() -> None:
    result = _stalling_tracker().after_model(_stalled_state(), _runtime())
    assert result is not None
    closing = result["messages"][0]
    _assert_no_guard_prose(closing)
    assert stop_from_message(closing).kind == ABT_RUN_WARNING_STAGNATION


@pytest.mark.asyncio
async def test_progress_tracker_exit_with_synthesis_ends_with_the_models_answer() -> None:
    model = _SynthesisModel()
    result = await _stalling_tracker(**_synthesis(model)).aafter_model(_stalled_state(), _runtime())
    assert result is not None
    assert result["messages"][0].content == model.answer


# --------------------------------------------------------------------------- #
# From the closing message to RunResult.stop
# --------------------------------------------------------------------------- #


def test_stream_adapter_records_the_stop_from_a_supervisor_closing_message() -> None:
    state = StreamRunState()
    closing = stop_message(ABT_RUN_WARNING_LOOP, text="partial", detector="ping_pong", reason="a<->b")
    sink = SimpleNamespace(append_supervisor_token=lambda _t: None)
    apply_stream_chunk({"type": "messages", "data": (closing, {}), "ns": ()}, state, sink)  # type: ignore[arg-type]
    assert state.middleware_warning == ABT_RUN_WARNING_LOOP
    assert state.middleware_stop == RunStop(kind="loop_detected", detector="ping_pong", reason="a<->b")


class _TokenSink:
    def __init__(self) -> None:
        self.tokens: list[str] = []

    def append_supervisor_token(self, text: str) -> None:
        self.tokens.append(text)


def _messages_chunk(msg: Any) -> dict[str, Any]:
    return {"type": "messages", "data": (msg, {}), "ns": ()}


@pytest.mark.asyncio
async def test_synthesis_is_not_streamed_live_so_the_answer_reaches_the_user_once() -> None:
    """The closing message carries the synthesized answer; a live token stream as well printed it twice."""
    from langgraph.constants import TAG_NOSTREAM

    class _Tagged(_SynthesisModel):
        def __init__(self) -> None:
            super().__init__()
            self.tags: list[str] = []

        def with_config(self, **kwargs: Any) -> _Tagged:
            self.tags += kwargs.get("tags", [])
            return self

    model = _Tagged()
    await finalize_stopped_run(kind=ABT_RUN_WARNING_LOOP, messages=[HumanMessage(content="q")], **_synthesis(model))
    assert TAG_NOSTREAM in model.tags


def test_a_closing_message_with_text_that_was_not_streamed_is_kept() -> None:
    state, sink = StreamRunState(), _TokenSink()
    apply_stream_chunk(
        _messages_chunk(stop_message(ABT_RUN_WARNING_LOOP, text="Partial answer.")),
        state,
        sink,  # type: ignore[arg-type]
    )
    assert "".join(state.text_parts) == "Partial answer."


@pytest.mark.asyncio
async def test_synthesis_excerpt_leaves_out_the_runtime_notices() -> None:
    """The model summarises evidence; a guard's advisory in the excerpt got reported as a finding."""
    model = _SynthesisModel()
    await finalize_stopped_run(
        kind=ABT_RUN_WARNING_LOOP,
        messages=[
            HumanMessage(content="why did I lose access?"),
            HumanMessage(content="[loop_detection:empty_tool_output] Loop detected: tool 'grep' returned empty"),
            HumanMessage(content="[run_timeout] Stop calling tools."),
            ToolMessage(content="group has no grant", tool_call_id="c", name="query"),
        ],
        **_synthesis(model),
    )
    excerpt = model.prompts[0].split("Conversation excerpt:")[1]
    assert "why did I lose access?" in excerpt and "group has no grant" in excerpt
    assert "[loop_detection:" not in excerpt and "[run_timeout]" not in excerpt


@pytest.mark.asyncio
async def test_synthesis_excerpt_keeps_a_notice_that_carries_the_threads_summary() -> None:
    """A reflect/rollback notice embeds a summary of the work so far; dropping it loses evidence."""
    model = _SynthesisModel()
    summary = HumanMessage(
        content="[loop_detection:ping_pong] Recovery summary: the grant is missing on group X.",
        additional_kwargs={GUARD_SUMMARY_KEY: True},
    )
    await finalize_stopped_run(
        kind=ABT_RUN_WARNING_LOOP,
        messages=[HumanMessage(content="q"), summary, HumanMessage(content="[loop_detection:x] stop repeating")],
        **_synthesis(model),
    )
    excerpt = model.prompts[0].split("Conversation excerpt:")[1]
    assert "the grant is missing on group X" in excerpt
    assert "stop repeating" not in excerpt


def test_run_results_json_records_the_stop() -> None:
    from abt.core.components.artifact_writer import run_result_to_jsonable

    stop = RunStop(kind="loop_detected", detector="ping_pong", reason="a<->b")
    assert run_result_to_jsonable(RunResult(ok=True, text="partial", stop=stop))["stop"] == {
        "kind": "loop_detected",
        "detector": "ping_pong",
        "reason": "a<->b",
    }
    assert run_result_to_jsonable(RunResult(ok=True, text="done"))["stop"] is None


def _stream_result(**overrides: Any) -> SimpleNamespace:
    base = {
        "run_warning": "",
        "recursion_limited": False,
        "stop": None,
        "had_text": True,
        "full_text": "partial answer",
        "footnote": "",
        "tools_used": (),
        "skills_used": (),
        "agents_used": (),
        "total_in": 0,
        "total_out": 0,
        "guardrails": None,
        "contract_fallback_text": "",
    }
    return SimpleNamespace(**{**base, **overrides})


def _head_result(stream_result: SimpleNamespace) -> RunResult:
    return _build_head_run_result(
        stream_result,
        head_elapsed=0.1,
        config=SimpleNamespace(output_schema=None, name="a"),
        config_name="a",
        stream_state=SimpleNamespace(deps_for_head=()),
        rid="r",
    )


def test_run_result_carries_the_stop_and_only_the_models_text() -> None:
    stop = RunStop(kind="loop_detected", detector="ping_pong", reason="a<->b")
    result = _head_result(_stream_result(run_warning="loop_detected", stop=stop))
    assert result.stop == stop
    assert result.warning == "loop_detected"
    assert result.text == "partial answer"


def test_a_stop_with_no_answer_fails_the_run_instead_of_relaying_a_guard_sentence() -> None:
    stop = RunStop(kind="loop_detected", detector="thread_chars")
    result = _head_result(_stream_result(run_warning="loop_detected", stop=stop, had_text=False, full_text=""))
    assert not result.ok
    assert result.text == ""
    assert result.stop == stop


def test_a_stop_without_a_closing_message_is_still_recorded() -> None:
    """The wall-clock deadline and the recursion limit end the stream without a guard message."""
    result = _head_result(_stream_result(run_warning="timeout"))
    assert result.stop == RunStop(kind="timeout")


def test_a_pause_is_not_a_stop() -> None:
    result = _head_result(_stream_result(run_warning="paused_for_approval"))
    assert result.stop is None


# --------------------------------------------------------------------------- #
# What the next agent is told
# --------------------------------------------------------------------------- #


def test_upstream_block_marks_a_stopped_agent_without_leaking_the_diagnostics() -> None:
    stopped = RunResult(
        ok=True, text="partial", stop=RunStop(kind="loop_detected", detector="thread_chars", reason="303506")
    )
    block = _upstream_block_for_result("manager", stopped)
    assert block.startswith('<upstream_agent name="manager" status="stopped" stop="loop_detected">')
    assert "thread_chars" not in block and "303506" not in block


def test_upstream_block_of_a_finished_agent_is_unchanged() -> None:
    assert (
        _upstream_block_for_result("a", RunResult(ok=True, text="done"))
        == '<upstream_agent name="a">\ndone\n</upstream_agent>'
    )


def test_the_notice_appears_only_when_an_upstream_stopped() -> None:
    assert upstream_stopped_notice([RunResult(ok=True, text="done")]) is None
    assert upstream_stopped_notice([RunResult(ok=True, stop=RunStop(kind="timeout"))]) == UPSTREAM_STOPPED_NOTICE


@pytest.mark.asyncio
async def test_a_writer_downstream_of_a_stopped_agent_is_told_so(tmp_path: Path) -> None:
    """The shape of the original incident: a stopped investigator feeding a final writer."""
    contexts: dict[str, str | None] = {}

    async def run(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        contexts[config.name] = kwargs.get("thread_context")
        if config.name == "investigator":
            return RunResult(
                ok=True,
                text="USE_SCHEMA is missing for the requester's group.",
                warning="loop_detected",
                stop=RunStop(kind="loop_detected", detector="thread_chars"),
                agent_name="investigator",
            )
        return RunResult(ok=True, text="reply", agent_name=config.name)

    async def get_config(name: str) -> Any:
        return SimpleNamespace(name=name, tags=[])

    workflow = WorkflowResource(
        unique_id="workflow.test.w",
        name="w",
        edges=tuple(desugar_steps(["investigator", "writer"], workflow_name="w")),
        source_path="workflows/w.yaml",
    )
    await execute_workflow(
        workflow, "go", get_config=get_config, run_in_workspace=run, run_results_dir=tmp_path, run_id="rid"
    )
    ctx = contexts["writer"] or ""
    assert 'status="stopped" stop="loop_detected"' in ctx
    assert "USE_SCHEMA is missing" in ctx
    assert UPSTREAM_STOPPED_NOTICE in ctx
    assert "thread_chars" not in ctx
    assert contexts["investigator"] is None or UPSTREAM_STOPPED_NOTICE not in (contexts["investigator"] or "")


# --------------------------------------------------------------------------- #
# Structural: nothing but run_stop may write the stop markers
# --------------------------------------------------------------------------- #

_SRC = Path(__file__).resolve().parents[2] / "src" / "abt"
_WRITERS_ALLOWED = {_SRC / "infra" / "llm" / "run_stop.py"}
_MARKERS = {"ABT_RUN_WARNING_KEY", "ABT_RUN_STOP_KEY"}


def _writes_a_marker(tree: ast.AST) -> list[int]:
    """Lines that build a dict keyed by a stop marker, or assign ``x[MARKER] = ...``."""
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            if any(isinstance(k, ast.Name) and k.id in _MARKERS for k in node.keys):
                lines.append(node.lineno)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Name)
                    and target.slice.id in _MARKERS
                ):
                    lines.append(node.lineno)
    return lines


def test_only_run_stop_writes_the_stop_markers() -> None:
    """A guard that builds its own closing message can put its own prose in the answer again."""
    offenders = {
        f"{path.relative_to(_SRC)}:{line}"
        for path in _SRC.rglob("*.py")
        if path not in _WRITERS_ALLOWED
        for line in _writes_a_marker(ast.parse(path.read_text()))
    }
    assert not offenders, f"build guard exits with abt.infra.llm.run_stop, not by hand: {sorted(offenders)}"


def test_the_marker_writer_check_catches_a_hand_built_exit() -> None:
    tree = ast.parse("AIMessage(content='x', additional_kwargs={ABT_RUN_WARNING_KEY: 'loop_detected'})")
    assert _writes_a_marker(tree) == [1]


# --------------------------------------------------------------------------- #
# Review follow-ups
# --------------------------------------------------------------------------- #


def test_run_result_positional_arguments_are_unchanged() -> None:
    """``stop`` was added last so callers that construct ``RunResult`` positionally keep binding the same fields."""
    result = RunResult(True, "answer", "foot", "err", "warn", ("tool",), ("skill",))
    assert (result.footnote, result.error, result.warning) == ("foot", "err", "warn")
    assert result.tools_used == ("tool",) and result.skills_used == ("skill",)
    assert result.stop is None


def test_a_truncated_answer_is_not_a_stop() -> None:
    result = _head_result(_stream_result(run_warning="output_truncated"))
    assert result.stop is None
    assert result.warning == "output_truncated"


def test_a_reply_that_merely_ends_like_the_closing_message_is_not_dropped() -> None:
    """An earlier answer ending in "No." must not swallow a synthesized answer that also ends in "No."."""
    state, sink = StreamRunState(), _TokenSink()
    apply_stream_chunk(_messages_chunk(AIMessage(content="Was it the grant? No.")), state, sink)  # type: ignore[arg-type]
    apply_stream_chunk(_messages_chunk(stop_message(ABT_RUN_WARNING_LOOP, text="No.")), state, sink)  # type: ignore[arg-type]
    assert "".join(state.text_parts) == "Was it the grant? No.No."


@pytest.mark.asyncio
async def test_budget_and_progress_synthesis_follow_the_output_schema() -> None:
    from pydantic import BaseModel

    class Reply(BaseModel):
        summary: str

    for build in (
        lambda m: TokenBudgetMiddleware(max_total_tokens=10, output_schema=Reply, **_synthesis(m)),
        lambda m: _stalling_tracker(output_schema=Reply, **_synthesis(m)),
    ):
        model = _SynthesisModel()
        mw = build(model)
        state = {
            "messages": [_crossing_tool_turn()]
            if isinstance(mw, TokenBudgetMiddleware)
            else _stalled_state()["messages"]
        }
        await mw.aafter_model({**state, "_abt_total_tokens": 0}, _runtime())
        assert "`Reply` schema" in model.prompts[0]


@pytest.mark.asyncio
async def test_loop_exit_synthesizes_from_the_whole_thread_not_only_this_turn() -> None:
    """A follow-up question is often only answerable from earlier turns, which the detectors rightly ignore."""
    model = _SynthesisModel()
    mw = _loop_middleware("synthesize", **_synthesis(model))
    state = _empty_results()
    state["messages"] = [
        HumanMessage(content="EARLIER-TURN-QUESTION", id="h0"),
        AIMessage(content="EARLIER-TURN-ANSWER", id="a0"),
        *state["messages"],
    ]
    state.update(mw.before_agent(state, _runtime()) or {})
    result = await mw.abefore_model(state, _runtime())
    assert result is not None and result["jump_to"] == "end"
    assert "EARLIER-TURN-ANSWER" in model.prompts[0]


@pytest.mark.asyncio
async def test_a_stop_is_not_lost_across_a_prompt_node_that_inlines_the_output(tmp_path: Path) -> None:
    """stopped agent -> prompt node (``upstream('x')``) -> writer: the writer gets the partial text as its task."""
    seen: dict[str, Any] = {}

    async def run(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        if config.name == "investigator":
            return RunResult(
                ok=True,
                text="PARTIAL-FINDING",
                stop=RunStop(kind="loop_detected", detector="thread_chars"),
                agent_name="investigator",
            )
        seen["prompt"], seen["context"] = prompt, kwargs.get("thread_context")
        return RunResult(ok=True, text="reply", agent_name=config.name)

    async def get_config(name: str) -> Any:
        return SimpleNamespace(name=name, tags=[])

    async def render_prompt_node(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        return RunResult(ok=True, text="Write the update:\n" + upstream_outputs["investigator"], agent_name=name)

    workflow = WorkflowResource(
        unique_id="workflow.test.w",
        name="w",
        edges=tuple(desugar_steps(["investigator", "task", "writer"], workflow_name="w")),
        source_path="workflows/w.yaml",
    )
    await execute_workflow(
        workflow,
        "go",
        get_config=get_config,
        run_in_workspace=run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"investigator": "agent", "task": "prompt", "writer": "agent"},
        render_prompt_node=render_prompt_node,
    )
    assert "PARTIAL-FINDING" in seen["prompt"]
    assert UPSTREAM_STOPPED_NOTICE in (seen["context"] or "")
    assert "thread_chars" not in (seen["context"] or "")


def test_a_prompt_node_result_inherits_the_stop_of_its_inputs() -> None:
    from abt.core.components.dependency_executor import inherited_stop

    stop = RunStop(kind="timeout")
    assert inherited_stop([RunResult(ok=True), RunResult(ok=True, stop=stop)]) == stop
    assert inherited_stop([RunResult(ok=True)]) is None
