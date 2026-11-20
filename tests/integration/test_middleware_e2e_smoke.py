"""Real-compile regression coverage for tool_call_limit and model_call_limit.

(The tool result cache's real-graph coverage lives in tests/unit/test_tool_call_middleware_stack.py.)

Unlike these features' unit tests (which mock ``agent.nodes``/``request``/``handler``
directly), these build a genuinely compiled LangGraph agent via ``create_agent_from_config``,
so they exercise the real graph wiring that a stubbed node object bypasses.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from abt.infra.llm.run_stop import stop_from_message
from abt.runtime.agent_factory import create_agent_from_config
from abt.runtime.config import AgentConfig

pytestmark = pytest.mark.integration


class _ScriptedChatModel(BaseChatModel):
    """Minimal fake chat model that replays a canned response list, one per model call."""

    responses: Sequence[BaseMessage] = []
    _i: int = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedChatModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        msg = self.responses[min(self._i, len(self.responses) - 1)]
        self._i += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


@tool
def read_file(file_path: str) -> str:
    """Read a file."""
    return "contents"


@tool
def echo_big(text: str) -> str:
    """Echo the given text back."""
    return text


class _CapturingScriptedChatModel(_ScriptedChatModel):
    """``_ScriptedChatModel`` that also records every message list it was invoked with."""

    calls: list[Sequence[BaseMessage]] = []

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _build(config: AgentConfig, tmp_path: Path, model: Any = None, **agent_kwargs: Any) -> Any:
    with (
        patch("abt.runtime.agent_factory.get_model", lambda *a, **k: model or object()),
        # Middleware factories (e.g. compaction) resolve their own model via
        # abt.runtime.middleware_builder's separately-bound `get_model` import,
        # which also needs an active profile unless patched here too.
        patch("abt.runtime.middleware_builder.get_model", lambda *a, **k: model or object()),
        patch("abt.runtime.agent_factory.get_project_root", lambda: tmp_path),
    ):
        return create_agent_from_config(config, run_results_dir=tmp_path / "run_results", **agent_kwargs)


def test_tool_call_limit_blocks_on_real_compiled_agent(tmp_path: Path) -> None:
    """Drives a real compiled graph through two model round-trips; the 2nd read_file call
    must be blocked by ToolCallLimitMiddleware's real wrap_tool_call chain on the ToolNode
    (not a mocked request/handler pair, per test_tool_call_limit.py's unit tests)."""
    responses = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": "/x"}, "id": "1"}]),
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": "/y"}, "id": "2"}]),
        AIMessage(content="done"),
    ]
    model = _ScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="limit-smoke",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=150,
        middleware_declarations=[{"tool_call_limit": {"read_file": 1}}],
    )
    agent = _build(config, tmp_path, model=model)
    out = agent.invoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    tool_messages = [m for m in out["messages"] if getattr(m, "type", None) == "tool"]
    assert len(tool_messages) == 2
    assert tool_messages[0].status == "success"
    assert tool_messages[1].status == "error"
    assert "reached its per-run limit" in tool_messages[1].content


def test_tool_call_limit_survives_an_approval_resume_on_a_rebuilt_agent(tmp_path: Path) -> None:
    """What ran this turn is read back from the checkpointed messages, so an agent rebuilt for the resume
    (a new process for ``abt dispatch``) keeps counting where the paused run stopped, through abt's full
    middleware stack."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command, interrupt

    ran: list[str] = []

    @tool
    def lookup(q: str) -> str:
        """Look something up."""
        ran.append(q)
        return q

    @tool
    def approve() -> str:
        """Ask a human for approval."""
        return str(interrupt("approve?"))

    saver = InMemorySaver()
    thread = {"configurable": {"thread_id": "t-resume"}}

    def agent(responses: list[AIMessage]) -> Any:
        config = AgentConfig(
            name="limit-resume-smoke",
            system_prompt="sys",
            tools=[lookup, approve],
            recursion_limit=150,
            middleware_declarations=[{"tool_call_limit": {"lookup": 1}}],
        )
        return _build(config, tmp_path, model=_ScriptedChatModel(responses=responses), checkpointer=saver)

    paused = agent(
        [
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "first"}, "id": "1"}]),
            AIMessage(content="", tool_calls=[{"name": "approve", "args": {}, "id": "2"}]),
        ]
    )
    # A message object, as production builds it: the graph gives it the id the turn boundary is read from
    # (the ``("user", ...)`` tuple form is left id-less, which would leave only the in-memory count).
    paused.invoke({"messages": [HumanMessage("go")]}, config=thread)

    rebuilt = agent(
        [
            AIMessage(content="", tool_calls=[{"name": "lookup", "args": {"q": "second"}, "id": "3"}]),
            AIMessage(content="done"),
        ]
    )
    out = rebuilt.invoke(Command(resume="yes"), config=thread)

    tool_messages = [m for m in out["messages"] if getattr(m, "type", None) == "tool"]
    assert ran == ["first"]
    assert [m.status for m in tool_messages] == ["success", "success", "error"]
    assert "reached its per-run limit" in tool_messages[2].content


def test_tool_call_limit_caps_a_tool_that_always_raises_on_the_real_stack(tmp_path: Path) -> None:
    """A call that raised used its slot, and abt's outermost error wrapper still renders the failure."""
    ran: list[str] = []

    @tool
    def flaky(job: str) -> str:
        """Always fails."""
        ran.append(job)
        raise RuntimeError("upstream is down")

    responses = [
        AIMessage(content="", tool_calls=[{"name": "flaky", "args": {"job": str(i)}, "id": str(i)}]) for i in range(3)
    ] + [AIMessage(content="done")]
    config = AgentConfig(
        name="limit-raise-smoke",
        system_prompt="sys",
        tools=[flaky],
        recursion_limit=150,
        middleware_declarations=[{"tool_call_limit": {"flaky": 1}}],
    )
    agent = _build(config, tmp_path, model=_ScriptedChatModel(responses=responses))

    out = agent.invoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t-raise"}})

    tool_messages = [m for m in out["messages"] if getattr(m, "type", None) == "tool"]
    assert ran == ["0"]
    assert tool_messages[0].content.startswith("Tool failed")
    assert all("reached its per-run limit" in m.content for m in tool_messages[1:])
    assert [m.name for m in tool_messages] == ["flaky", "flaky", "flaky"]


def test_model_call_limit_stops_real_compiled_agent(tmp_path: Path) -> None:
    """Regression test.

    ``AbtModelCallLimitMiddleware.before_model``/``abefore_model`` override
    ``ModelCallLimitMiddleware``'s hooks (to add ``_abt_model_calls`` bookkeeping) without
    re-applying ``@hook_config(can_jump_to=["end"])``. LangChain's graph builder reads
    ``__can_jump_to__`` off ``middleware.__class__.before_model`` to decide whether that
    middleware's node gets a conditional edge (checks ``state["jump_to"]``) or a plain
    unconditional one. Losing the decorator on the override meant the edge was
    unconditional: the middleware still wrote ``jump_to: "end"`` into state once the limit
    was hit, but the graph never read it and kept calling the model anyway — forever, since
    the model here always requests another tool call. Real Anthropic rejects the resulting
    conversation (ends on a bare injected assistant message) with a 400; this fake model
    just keeps going until ``GraphRecursionError`` fires. Either way, the guardrail did
    nothing.
    """
    responses = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": f"/{i}"}, "id": str(i)}])
        for i in range(20)
    ]
    model = _ScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="call-limit-smoke",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=60,
        middleware_declarations=[{"model_call_limit": {"max_model_calls": 2}}],
    )
    agent = _build(config, tmp_path, model=model)
    out = agent.invoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    assert model._i == 2, f"expected exactly 2 real model calls (run_limit), got {model._i}"
    ai_messages = [m for m in out["messages"] if getattr(m, "type", None) == "ai"]
    # The stock limit sentence is a diagnostic, not an answer: it rides in the typed stop, not the text.
    closing = stop_from_message(ai_messages[-1])
    assert closing is not None and closing.detector == "model_call_limit"
    assert "limits exceeded" in closing.reason.lower()
    assert ai_messages[-1].content == ""


@pytest.mark.asyncio
async def test_grace_turn_stops_real_compiled_agent_on_async_path(tmp_path: Path) -> None:
    """Regression test: ``AbtModelCallLimitMiddleware`` must exit after the grace turn on the async path.

    The grace-turn flag must live on graph state, not on a ``ContextVar``-backed instance attribute:
    LangGraph's Pregel executor runs each ``before_model``/``abefore_model`` invocation in its own
    copied ``contextvars.Context``, so a value set on the first limit hit is invisible on the next call.
    An ``UntrackedValue`` field also keeps the flag from leaking across separate runs on the same
    thread.
    """
    responses = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": f"/{i}"}, "id": str(i)}])
        for i in range(20)
    ]
    model = _ScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="grace-turn-smoke",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=60,
        middleware_declarations=[{"model_call_limit": {"max_model_calls": 2, "grace_turn": True}}],
    )
    agent = _build(config, tmp_path, model=model)
    out = await agent.ainvoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    assert model._i <= 3, f"expected the run to stop within one grace turn past the limit, got {model._i}"
    ai_messages = [m for m in out["messages"] if getattr(m, "type", None) == "ai"]
    # The stock limit sentence is a diagnostic, not an answer: it rides in the typed stop, not the text.
    closing = stop_from_message(ai_messages[-1])
    assert closing is not None and closing.detector == "model_call_limit"
    assert "limits exceeded" in closing.reason.lower()
    assert ai_messages[-1].content == ""


def test_recursion_limit_floor_passes_when_sized_correctly(tmp_path: Path) -> None:
    config = AgentConfig(
        name="floor-smoke-ok",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=150,
        middleware_declarations=[{"model_call_limit": {"max_model_calls": 30}}],
    )
    agent = _build(config, tmp_path)
    assert agent is not None


@pytest.mark.asyncio
async def test_run_timeout_stops_real_compiled_agent_on_async_path(tmp_path: Path) -> None:
    """Regression test: ``RunTimeoutMiddleware`` must stop the real compiled agent on the async path.

    Its clock and synthesis-requested flag must live on graph state, not on a ``ContextVar``-backed
    instance attribute: LangGraph runs each hook in its own copied ``contextvars.Context``, so a value
    set in ``abefore_model`` is invisible to ``after_model``/``aafter_model`` on the next step of the
    same run. This is the async-path counterpart of ``test_model_call_limit_stops_real_compiled_agent``.
    """
    responses = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": f"/{i}"}, "id": str(i)}])
        for i in range(20)
    ]
    model = _ScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="run-timeout-smoke",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=60,
        middleware_declarations=[{"run_timeout": {"graceful_timeout_seconds": 1e-6}}],
    )
    agent = _build(config, tmp_path, model=model)
    out = await agent.ainvoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    assert model._i <= 2, f"expected the run to stop within ~1 model call after the deadline, got {model._i}"
    ai_messages = [m for m in out["messages"] if getattr(m, "type", None) == "ai"]
    assert ai_messages, "run must exit with an AI message, not GraphRecursionError"


@pytest.mark.asyncio
async def test_loop_detection_on_critical_synthesize_stops_real_compiled_agent_on_async_path(
    tmp_path: Path,
) -> None:
    """``LoopDetectionMiddleware`` with ``on_critical: synthesize`` must exit on the async path.

    The two-phase nudge-then-exit flow relies on ``synthesis_requested``/``run_blocked``
    surviving from ``abefore_model`` to ``aafter_model``. Without a synthesis model configured,
    it falls back to the same nudge-then-exit shape as the sync path.
    """
    responses = [
        AIMessage(content="", tool_calls=[{"name": "read_file", "args": {"file_path": "/x"}, "id": str(i)}])
        for i in range(20)
    ]
    model = _ScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="loop-detect-smoke",
        system_prompt="sys",
        tools=[read_file],
        recursion_limit=60,
        middleware_declarations=[
            {
                "loop_detection": {
                    "warn_threshold": 3,
                    "critical_threshold": 5,
                    "on_critical": "synthesize",
                }
            }
        ],
    )
    agent = _build(config, tmp_path, model=model)
    out = await agent.ainvoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    assert model._i <= 6, f"expected the run to stop shortly after the critical threshold, got {model._i}"
    ai_messages = [m for m in out["messages"] if getattr(m, "type", None) == "ai"]
    assert ai_messages, "run must exit with an AI message, not GraphRecursionError"


def test_compaction_never_leaves_a_model_call_with_an_orphaned_tool_use(tmp_path: Path) -> None:
    """A message-count cutoff must never leave a model call with an orphaned tool_use.

    A cutoff between an ``AIMessage``'s parallel tool_calls and one of its ToolMessages would send
    Anthropic an orphaned tool_use, which is rejected with a 400.

    Drives a real compiled graph: turn 1 issues 2 parallel large tool_calls (to blow past the token
    trigger), then compaction's ``keep_messages: 1`` is sized so the cutoff would land right after the
    first of the two matching ToolMessages. Asserts no model call in the whole run -- including the
    summarization sub-call -- ever receives a tool_use with no matching tool_result.
    """
    big_a = "a" * 20_000
    big_b = "b" * 20_000
    responses = [
        AIMessage(
            content="",
            tool_calls=[
                {"name": "echo_big", "args": {"text": big_a}, "id": "toolu_A"},
                {"name": "echo_big", "args": {"text": big_b}, "id": "toolu_B"},
            ],
        ),
        AIMessage(content="<summary>Conversation summarized for test.</summary>"),
        AIMessage(content="done"),
    ]
    model = _CapturingScriptedChatModel(responses=responses)
    config = AgentConfig(
        name="compaction-pairing-smoke",
        system_prompt="sys",
        tools=[echo_big],
        recursion_limit=60,
        middleware_declarations=[
            {
                "compaction": {
                    "trigger": 2000,
                    "keep_messages": 1,
                    "truncate_args": {"enabled": False},
                }
            }
        ],
    )
    # Compaction offloads pre-summary history to a backend; a real backend needs an active
    # project config (out of scope here), so stub the minimal write/download contract
    # _offload_to_backend touches.
    fake_backend = SimpleNamespace(
        download_files=lambda paths: [SimpleNamespace(content=None, error="not found")],
        write=lambda path, content: SimpleNamespace(error=None),
        edit=lambda path, old, new: SimpleNamespace(error=None),
    )
    with patch("abt.runtime.agent_backend.build_agent_backend", lambda *a, **k: fake_backend):
        agent = _build(config, tmp_path, model=model)
        out = agent.invoke({"messages": [("user", "go")]}, config={"configurable": {"thread_id": "t1"}})

    assert model._i == 3, f"expected 2 agent turns plus 1 summarization sub-call, got {model._i}"
    for call_messages in model.calls:
        tool_use_ids = {tc["id"] for m in call_messages if isinstance(m, AIMessage) for tc in m.tool_calls}
        tool_result_ids = {m.tool_call_id for m in call_messages if getattr(m, "type", None) == "tool"}
        orphans = tool_use_ids - tool_result_ids
        assert not orphans, f"model call received orphaned tool_use ids: {orphans}"

    ai_messages = [m for m in out["messages"] if getattr(m, "type", None) == "ai"]
    assert ai_messages[-1].content == "done"
