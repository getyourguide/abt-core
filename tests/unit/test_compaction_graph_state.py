"""Compaction on a plain LangChain agent (no ``create_deep_agent``), against a scripted model.

Real ``langchain.agents.create_agent`` graph: the compaction event must be checkpointed with the
thread, must not leak into a different run of the same compiled graph, must keep tool calls and
their results together in what the model sees, and must offload summarized history to the run
results dir behind the agent's own backend.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from abt.infra.compaction import CompactionSettings, build_compaction_middleware
from abt.runtime.agent_backend import build_agent_backend
from abt.runtime_context import activate_project


class _Model(BaseChatModel):
    """Issues two parallel ``echo`` calls with a large payload per turn, then answers.

    Summarization sub-calls are recognised by their prompt and answered with a stub.
    """

    calls: list[list[BaseMessage]] = []
    turns: int = 0
    rounds: int = 3

    def bind_tools(self, tools: Any, **kwargs: Any) -> _Model:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls.append(list(messages))
        if "summar" in str(messages[-1].content).lower():
            msg: BaseMessage = AIMessage(content="stub summary")
        elif self.turns < self.rounds:
            self.turns += 1
            msg = AIMessage(
                content="",
                tool_calls=[
                    {"name": "echo", "args": {"text": "x" * 20_000}, "id": f"t{self.turns}a"},
                    {"name": "echo", "args": {"text": "y" * 20_000}, "id": f"t{self.turns}b"},
                ],
            )
        else:
            msg = AIMessage(content="done")
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


@tool
def echo(text: str) -> str:
    """Echo."""
    return text


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    (tmp_path / "abt.yaml").write_text("name: p\n", encoding="utf-8")
    activate_project(tmp_path, profile={"model_id": "bedrock_converse:x"})
    path = tmp_path / "target" / "run_results" / "r1"
    path.mkdir(parents=True)
    return path


class _FailingSummarizer(_Model):
    """Answers the agent turns but raises on every summarization call."""

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        if "summar" in str(messages[-1].content).lower():
            raise RuntimeError("429 throttled")
        return super()._generate(messages, stop, run_manager, **kwargs)


def _agent(model: _Model, run_dir: Path, checkpointer: Any = None, summarizer: Any = None, **settings: Any) -> Any:
    middleware = build_compaction_middleware(
        CompactionSettings(trigger=2_000, keep_messages=3, truncate_args={"enabled": False}, **settings),
        model=summarizer or model,
        backend=build_agent_backend(run_dir),
    )
    return create_agent(model=model, tools=[echo], middleware=middleware, checkpointer=checkpointer)


def test_compaction_event_is_checkpointed_graph_state(run_dir: Path) -> None:
    agent = _agent(_Model(), run_dir, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t1"}}

    agent.invoke({"messages": [("user", "go")]}, config=config)

    assert agent.get_state(config).values["_summarization_event"]["cutoff_index"] > 0


def test_compaction_state_does_not_leak_into_another_run_without_thread_id(run_dir: Path) -> None:
    model = _Model()
    agent = _agent(model, run_dir)

    agent.invoke({"messages": [("user", "first")]})
    model.calls.clear()
    model.turns = model.rounds
    agent.invoke({"messages": [("user", "second")]})

    assert [m.content for m in model.calls[0]] == ["second"], "run 1's compaction cutoff must not apply to run 2"


def test_model_never_sees_a_tool_call_without_its_result_or_the_reverse(run_dir: Path) -> None:
    """A message-count cutoff can land between the parallel calls of one AIMessage and their results."""
    model = _Model()
    _agent(model, run_dir).invoke({"messages": [("user", "go")]})

    agent_calls = [c for c in model.calls if "summar" not in str(c[-1].content).lower()]
    assert any("stub summary" in str(m.content) for c in agent_calls for m in c), "compaction never fired"
    for call in agent_calls:
        used = {tc["id"] for m in call if isinstance(m, AIMessage) for tc in m.tool_calls}
        answered = {m.tool_call_id for m in call if isinstance(m, ToolMessage)}
        assert used == answered


def test_summarized_history_is_offloaded_under_the_run_results_dir(run_dir: Path) -> None:
    """The write must land on the agent backend's FilesystemBackend route, not its ephemeral default."""
    _agent(_Model(), run_dir).invoke({"messages": [("user", "go")]})

    (history,) = run_dir.glob("conversation_history/*.md")
    assert "xxxx" in history.read_text(encoding="utf-8")


def test_failing_summarizer_does_not_abort_the_run(run_dir: Path) -> None:
    """Compaction is housekeeping: a throttled or misconfigured summary model must not kill the agent."""
    model = _Model()
    agent = _agent(model, run_dir, summarizer=_FailingSummarizer())

    result = agent.invoke({"messages": [("user", "go")]})

    assert result["messages"][-1].content == "done"


async def test_failing_summarizer_does_not_abort_an_async_run(run_dir: Path) -> None:
    model = _Model()
    agent = _agent(model, run_dir, summarizer=_FailingSummarizer())

    result = await agent.ainvoke({"messages": [("user", "go")]})

    assert result["messages"][-1].content == "done"


def test_summary_and_history_keep_the_original_tool_results_when_clearing_is_on(run_dir: Path) -> None:
    """Clearing runs on what the model is sent, after the summarizer has read and offloaded the originals."""
    model = _Model()
    clear = {"enabled": True, "trigger": 1_000, "keep_recent": 1}
    _agent(model, run_dir, clear_tool_results=clear).invoke({"messages": [("user", "go")]})

    summary_prompts = [str(c[-1].content) for c in model.calls if "summar" in str(c[-1].content).lower()]
    assert any("xxxx" in p for p in summary_prompts), "summarizer saw cleared results"
    (history,) = run_dir.glob("conversation_history/*.md")
    assert "xxxx" in history.read_text(encoding="utf-8")
