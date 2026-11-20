"""Tests for WriteTodosRepairMiddleware and _repair_todos_args."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from abt.infra.llm.write_todos_repair import WriteTodosRepairMiddleware, _repair_todos_args
from abt.runtime.config import AgentConfig

# ── _repair_todos_args ──────────────────────────────────────────────────────


class TestRepairTodosArgs:
    def test_none_for_other_tool(self):
        assert _repair_todos_args({"name": "search", "args": {"todos": [{"content": "x"}]}}) is None

    def test_none_when_args_missing(self):
        assert _repair_todos_args({"name": "write_todos"}) is None

    def test_none_when_todos_not_list(self):
        assert _repair_todos_args({"name": "write_todos", "args": {"todos": "nope"}}) is None

    def test_none_when_all_statuses_valid(self):
        args = {"todos": [{"content": "a", "status": "pending"}, {"content": "b", "status": "completed"}]}
        assert _repair_todos_args({"name": "write_todos", "args": args}) is None

    def test_defaults_missing_status(self):
        args = {"todos": [{"content": "a"}]}
        result = _repair_todos_args({"name": "write_todos", "args": args})
        assert result is not None
        assert result["todos"][0]["status"] == "pending"

    def test_defaults_invalid_status(self):
        args = {"todos": [{"content": "a", "status": "done"}]}
        result = _repair_todos_args({"name": "write_todos", "args": args})
        assert result["todos"][0]["status"] == "pending"

    def test_only_repairs_bad_entries(self):
        args = {"todos": [{"content": "a", "status": "in_progress"}, {"content": "b"}]}
        result = _repair_todos_args({"name": "write_todos", "args": args})
        assert result["todos"][0]["status"] == "in_progress"
        assert result["todos"][1]["status"] == "pending"


# ── WriteTodosRepairMiddleware ───────────────────────────────────────────────


class TestWriteTodosRepairMiddleware:
    def _make_request(self, tool_call):
        req = MagicMock()
        req.tool_call = tool_call
        req.override = lambda **kw: MagicMock(tool_call=kw["tool_call"])
        return req

    def test_name(self):
        assert WriteTodosRepairMiddleware().name == "WriteTodosRepairMiddleware"

    def test_wrap_no_repair_needed(self):
        tool_call = {"name": "write_todos", "args": {"todos": [{"content": "a", "status": "pending"}]}}
        request = self._make_request(tool_call)
        handler = MagicMock(return_value="sentinel")

        result = WriteTodosRepairMiddleware().wrap_tool_call(request, handler)

        handler.assert_called_once_with(request)
        assert result == "sentinel"

    def test_wrap_repairs_missing_status(self):
        tool_call = {"name": "write_todos", "args": {"todos": [{"content": "a"}]}}
        request = self._make_request(tool_call)
        captured: list = []

        def handler(req):
            captured.append(req)
            return "done"

        WriteTodosRepairMiddleware().wrap_tool_call(request, handler)

        assert captured[0].tool_call["args"]["todos"][0]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_awrap_repairs_missing_status(self):
        tool_call = {"name": "write_todos", "args": {"todos": [{"content": "a"}]}}
        request = self._make_request(tool_call)
        captured: list = []

        async def handler(req):
            captured.append(req)
            return "done"

        await WriteTodosRepairMiddleware().awrap_tool_call(request, handler)

        assert captured[0].tool_call["args"]["todos"][0]["status"] == "pending"


# ── Live create_agent_from_config integration ───────────────────────────────
#
# Regression coverage for a bug where WriteTodosRepairMiddleware was attached
# on the deep-agent-supervisor branch of create_agent_from_config but not the
# leaf-agent branch — and subagents are always built via the leaf-agent branch
# (abt.runtime.agent_build.delegation_graph.build_subagent_from_node), so any
# agent with `middleware: [{todo_list: {}}]` and no subagents of its own never
# got the repair, and write_todos raised a raw Pydantic ValidationError for a
# missing `status` field instead of defaulting it.


class _FakeToolCallingModel(BaseChatModel):
    """Minimal fake chat model that replays canned tool-calling responses."""

    responses: list[AIMessage] = []
    idx: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        # Clamp to the last canned response so an extra round-trip (e.g. a safety/loop
        # step) fails the test on its own assertions instead of an unrelated IndexError.
        msg = self.responses[min(self.idx, len(self.responses) - 1)]
        self.idx += 1
        return ChatResult(generations=[ChatGeneration(message=msg)])

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return self._generate(messages, stop, run_manager, **kwargs)

    @property
    def _llm_type(self) -> str:
        return "fake-tool-calling"


def _write_todos_call_with_missing_status() -> dict:
    return {
        "name": "write_todos",
        "args": {
            "todos": [
                {"content": "step 1", "status": "pending"},
                {"content": "step 2 missing status"},
            ]
        },
        "id": "call_1",
        "type": "tool_call",
    }


class TestWriteTodosRepairLiveAgent:
    """Drives a real `create_agent_from_config` agent through a missing-status write_todos call."""

    @pytest.mark.asyncio
    async def test_leaf_agent_with_todo_list_middleware_repairs_missing_status(self, monkeypatch, tmp_path):
        from abt.runtime import agent_factory

        fake_model = _FakeToolCallingModel(
            responses=[
                AIMessage(content="", tool_calls=[_write_todos_call_with_missing_status()]),
                AIMessage(content="done"),
            ]
        )
        monkeypatch.setattr(agent_factory, "get_model", lambda *a, **kw: fake_model)

        config = AgentConfig(
            name="leaf-todo-agent",
            system_prompt="You are a test agent.",
            middleware_declarations=[{"todo_list": {}}],
            subagents=[],
        )
        agent = agent_factory.create_agent_from_config(config, run_results_dir=tmp_path / "run_results")

        result = await agent.ainvoke({"messages": [HumanMessage("do stuff")]})

        tool_messages = [m for m in result["messages"] if getattr(m, "name", None) == "write_todos"]
        assert len(tool_messages) == 1
        assert tool_messages[0].status == "success"
        assert "ValidationError" not in tool_messages[0].content

    def test_leaf_agent_without_todo_list_does_not_attach_repair(self, monkeypatch, tmp_path):
        """WriteTodosRepairMiddleware must be gated on `todo_list` being enabled.

        A `wrap_tool_call` middleware forces LangChain's `create_agent` to add a
        "tools" graph node even for an agent with zero tools, which bumps
        the per-round-trip node count `abt compile` checks recursion_limit against — attaching the
        repair unconditionally broke recursion_limit/model_call_limit pairings
        that were valid for a tool-less agent before this middleware existed.
        """
        from abt.runtime import agent_factory

        fake_model = _FakeToolCallingModel(responses=[AIMessage(content="done")])
        monkeypatch.setattr(agent_factory, "get_model", lambda *a, **kw: fake_model)

        config = AgentConfig(
            name="leaf-no-todo-agent",
            system_prompt="You are a test agent.",
            middleware_declarations=[],
            subagents=[],
        )
        agent = agent_factory.create_agent_from_config(config, run_results_dir=tmp_path / "run_results")

        # No tools and no wrap_tool_call middleware attached -> no "tools" graph node.
        # A regression back to unconditionally attaching WriteTodosRepairMiddleware
        # (which defines wrap_tool_call) would force this node into existence.
        assert "tools" not in agent.nodes
