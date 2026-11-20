"""Tool-call interception runs as ``wrap_tool_call`` middleware on real compiled graphs.

Every test builds a genuine LangGraph agent through ``create_agent_from_config`` (LangChain
``create_agent`` for leaves, deepagents ``create_deep_agent`` for supervisors) and drives it
with a scripted fake chat model — no stubbed ``agent.nodes`` or fake ``ToolNode`` objects, which
is how the old post-build patchers silently no-op'd (``PregelNode.bound``).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain.agents import create_agent
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool

from abt.exceptions import RuntimeExecutionError
from abt.infra.llm.constants import ABT_RUN_WARNING_KEY, ABT_RUN_WARNING_TIMEOUT
from abt.infra.llm.tool_result_cache import CACHE_HIT_MARKER, ToolResultCache
from abt.infra.tool_runtime import ToolRuntimePolicy
from abt.runtime.agent_factory import create_agent_from_config
from abt.runtime.config import AgentConfig
from abt.runtime.tool_runtime_middleware import EXECUTION_TIMEOUT_CONTENT_PREFIX, RUN_DEADLINE_CONTENT_PREFIX


class _ScriptedModel(BaseChatModel):
    """Replays *responses* one per model call; ``loop`` instead emits an endless probe call."""

    responses: Sequence[BaseMessage] = []
    loop: bool = False
    calls: int = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.calls += 1
        if self.loop:
            msg: BaseMessage = AIMessage(
                content=f"step {self.calls}",
                tool_calls=[{"name": "probe", "args": {"q": str(self.calls)}, "id": f"p{self.calls}"}],
            )
        else:
            msg = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        return ChatResult(generations=[ChatGeneration(message=msg)])

    @property
    def _llm_type(self) -> str:
        return "scripted"


def _call(name: str, call_id: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _build(config: AgentConfig, model: BaseChatModel, tmp_path: Path) -> Any:
    with (
        patch("abt.runtime.agent_factory.get_model", lambda *a, **k: model),
        patch("abt.runtime.middleware_builder.get_model", lambda *a, **k: model),
        patch("abt.runtime.middleware_builder.get_project_root", lambda: tmp_path),
        patch("abt.runtime.agent_factory.get_project_root", lambda: tmp_path),
        patch("abt.runtime.agent_backend.get_package_root", lambda: tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", lambda: tmp_path / "external"),
    ):
        return create_agent_from_config(config, run_results_dir=tmp_path / "run_results")


def _run(agent: Any, **config: Any) -> list[BaseMessage]:
    out = asyncio.run(agent.ainvoke({"messages": [("user", "go")]}, config=config or None))
    return out["messages"]


def _tool_messages(messages: list[BaseMessage]) -> list[ToolMessage]:
    return [m for m in messages if isinstance(m, ToolMessage)]


def _counting_tool(name: str, body: Callable[..., Any]) -> tuple[Any, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []

    async def _impl(file_path: str) -> str:
        seen.append({"file_path": file_path})
        result = body(file_path)
        return await result if asyncio.iscoroutine(result) else result

    return tool(name, description=f"{name} tool")(_impl), seen


class _ToolStartRecorder(AsyncCallbackHandler):
    def __init__(self) -> None:
        self.started: list[str] = []

    async def on_tool_start(self, serialized: dict[str, Any], input_str: str, **kwargs: Any) -> None:
        self.started.append(serialized.get("name") or kwargs.get("name") or "")


def test_cache_serves_repeat_call_with_its_own_tool_call_id(tmp_path: Path) -> None:
    read_file, seen = _counting_tool("read_file", lambda p: f"contents of {p}")
    model = _ScriptedModel(
        responses=[
            _call("read_file", "c1", file_path="/a"),
            _call("read_file", "c2", file_path="/a"),
            AIMessage("done"),
        ]
    )
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[read_file],
        tool_result_cache=ToolResultCache(cacheable_tools=frozenset({"read_file"})),
    )

    first, second = _tool_messages(_run(_build(config, model, tmp_path)))

    assert len(seen) == 1, "the repeat call must be served from the cache"
    assert (first.tool_call_id, first.content) == ("c1", "contents of /a")
    assert second.tool_call_id == "c2"
    assert second.content.startswith(CACHE_HIT_MARKER)


def test_stacked_cache_and_runtime_cap_timeout_keeps_tool_call_id_and_callbacks(tmp_path: Path) -> None:
    """Cache + runtime cap + a timeout: the terminal message answers the right call, the timeout
    is never cached, and the tool still runs under the graph's callbacks (tracing)."""

    async def _slow(_path: str) -> str:
        await asyncio.sleep(5)
        return "never"

    read_file, seen = _counting_tool("read_file", _slow)
    model = _ScriptedModel(
        responses=[
            _call("read_file", "c1", file_path="/a"),
            _call("read_file", "c2", file_path="/a"),
            AIMessage("done"),
        ]
    )
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[read_file],
        tool_result_cache=ToolResultCache(cacheable_tools=frozenset({"read_file"})),
        tool_runtimes={"read_file": ToolRuntimePolicy(execution_timeout=0.05)},
    )
    recorder = _ToolStartRecorder()

    first, second = _tool_messages(_run(_build(config, model, tmp_path), callbacks=[recorder]))

    assert [first.tool_call_id, second.tool_call_id] == ["c1", "c2"]
    for msg in (first, second):
        assert msg.status == "error"
        assert msg.content.startswith(EXECUTION_TIMEOUT_CONTENT_PREFIX)
    assert len(seen) == 2, "a timed-out result must not be cached"
    assert recorder.started.count("read_file") == 2


def test_tool_exception_is_formatted_with_its_tool_call_id(tmp_path: Path) -> None:
    def _boom(_path: str) -> str:
        raise ExceptionGroup("unhandled errors in a TaskGroup", [ConnectionError("Cannot connect to host x")])

    read_file, _ = _counting_tool("read_file", _boom)
    model = _ScriptedModel(responses=[_call("read_file", "e1", file_path="/a"), AIMessage("done")])
    config = AgentConfig(name="leaf", system_prompt="sys", tools=[read_file])

    (msg,) = _tool_messages(_run(_build(config, model, tmp_path)))

    assert msg.tool_call_id == "e1"
    assert msg.status == "error"
    assert msg.content.startswith("Tool failed: connection error (ConnectionError)")


def test_supervisor_recovers_partial_findings_when_subagent_hits_recursion_limit(tmp_path: Path) -> None:
    @tool
    def probe(q: str) -> str:
        """Probe."""
        return f"found {q}"

    worker = create_agent(model=_ScriptedModel(loop=True), tools=[probe], name="worker").with_config(
        {"recursion_limit": 12}
    )
    model = _ScriptedModel(
        responses=[_call("task", "t1", description="dig", subagent_type="worker"), AIMessage("final")]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[{"name": "worker", "description": "digs", "runnable": worker}],
        general_purpose_enabled=False,
        recursion_limit=40,
    )

    (msg,) = _tool_messages(_run(_build(config, model, tmp_path)))

    assert msg.tool_call_id == "t1"
    assert '"status": "partial"' in msg.content
    assert '"subagent": "worker"' in msg.content
    assert "probe: found" in msg.content, "findings come from the subagent's own history"


@pytest.fixture()
def capture_middleware(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    """Record the middleware list handed to ``create_agent`` (leaf and deepagents' main agent)."""
    import deepagents.graph as deepagents_graph

    import abt.runtime.agent_factory as factory

    captured: list[list[Any]] = []

    def _spy(real: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            captured.append(list(kwargs["middleware"]))
            return real(*args, **kwargs)

        return _inner

    monkeypatch.setattr(factory, "lc_create_agent", _spy(factory.lc_create_agent))
    monkeypatch.setattr(deepagents_graph, "create_agent", _spy(deepagents_graph.create_agent))
    return captured


def test_leaf_and_supervisor_share_one_builtin_tail(tmp_path: Path, capture_middleware: list[list[Any]]) -> None:
    @tool
    def probe(q: str) -> str:
        """Probe."""
        return q

    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[probe], name="worker")
    common = {
        "system_prompt": "sys",
        "tools": [probe],
        "tool_result_cache": ToolResultCache(),
        "tool_runtimes": {"probe": ToolRuntimePolicy(execution_timeout=5)},
    }
    model = _ScriptedModel(responses=[AIMessage("x")])
    _build(AgentConfig(name="leaf", **common), model, tmp_path)
    _build(
        AgentConfig(
            name="sup",
            subagents=[{"name": "worker", "description": "d", "runnable": worker}],
            general_purpose_enabled=False,
            **common,
        ),
        model,
        tmp_path,
    )
    leaf, supervisor = ([type(m).__name__ for m in mw] for mw in capture_middleware)

    assert leaf[0] == "ToolErrorMiddleware"
    tail = ["ToolNameRepairMiddleware", "ToolResultCacheMiddleware"]
    assert leaf[leaf.index("ToolMessageRepairMiddleware") :][1:3] == tail
    assert leaf.index("ToolRuntimeCapMiddleware") == leaf.index("ToolResultCacheMiddleware") + 1
    # Supervisor: same tail, with task recovery between cache and the innermost runtime cap.
    i = supervisor.index("ToolResultCacheMiddleware")
    assert supervisor[i - 1 : i + 3] == [
        "ToolNameRepairMiddleware",
        "ToolResultCacheMiddleware",
        "TaskRecursionRecoveryMiddleware",
        "ToolRuntimeCapMiddleware",
    ]
    assert supervisor.index("ToolErrorMiddleware") < supervisor.index("ToolMessageRepairMiddleware")


def test_compaction_replaces_deepagents_summarization_on_supervisor(
    tmp_path: Path, capture_middleware: list[list[Any]]
) -> None:
    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    model = _ScriptedModel(responses=[AIMessage("x")])

    def _supervisor(declarations: list[dict[str, Any]]) -> list[str]:
        capture_middleware.clear()
        _build(
            AgentConfig(
                name="sup",
                system_prompt="sys",
                subagents=[{"name": "worker", "description": "d", "runnable": worker}],
                middleware_declarations=declarations,
            ),
            model,
            tmp_path,
        )
        return [getattr(m, "name", type(m).__name__) for mw in capture_middleware for m in mw]

    assert "SummarizationMiddleware" in _supervisor([])
    names = _supervisor([{"compaction": {}}])
    assert "SummarizationMiddleware" not in names, "general-purpose subagent and main agent alike"
    assert "CompactionSummarizationMiddleware" in names


def test_duplicate_middleware_name_fails_the_build(tmp_path: Path) -> None:
    from langchain.agents.middleware import AgentMiddleware

    class ToolMessageRepairMiddleware(AgentMiddleware):  # same .name as abt's builtin
        pass

    model = _ScriptedModel(responses=[AIMessage("x")])
    config = AgentConfig(name="leaf", system_prompt="sys", middleware_declarations=[{"dup": {}}])
    with (
        patch(
            "abt.runtime.middleware_builder.get_middleware_factory",
            lambda *a, **k: lambda c, ctx: [ToolMessageRepairMiddleware()],
        ),
        pytest.raises(RuntimeExecutionError, match="ToolMessageRepairMiddleware"),
    ):
        _build(config, model, tmp_path)


@pytest.fixture()
def capture_gp_middleware(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    """Record the middleware deepagents builds the general-purpose subagent with."""
    import deepagents.middleware.subagents as deepagents_subagents

    captured: list[list[Any]] = []
    real = deepagents_subagents.create_agent

    def _spy(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("name") == "general-purpose":
            captured.append(list(kwargs["middleware"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(deepagents_subagents, "create_agent", _spy)
    return captured


def test_graceful_deadline_interrupts_a_hanging_tool_and_the_run_still_answers(tmp_path: Path) -> None:
    """A tool that outlives the graceful deadline must not starve the synthesis turn; siblings keep their results."""

    async def _hang(q: str) -> str:
        await asyncio.sleep(30)
        return "never"

    async def _fast(q: str) -> str:
        return "fast result"

    hang = tool("hang", description="hangs")(_hang)
    fast = tool("fast", description="returns at once")(_fast)
    model = _ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "fast", "args": {"q": "a"}, "id": "c-fast"},
                    {"name": "hang", "args": {"q": "b"}, "id": "c-hang"},
                ],
            ),
            AIMessage("synthesized answer"),
        ]
    )
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[fast, hang],
        graceful_timeout_seconds=0.5,
        middleware_declarations=[{"run_timeout": {"graceful_timeout_seconds": 0.5}}],
    )

    started = time.monotonic()
    messages = _run(_build(config, model, tmp_path))

    assert time.monotonic() - started < 10, "the hanging tool must be cut off, not awaited"
    by_call = {m.tool_call_id: m for m in _tool_messages(messages)}
    assert by_call["c-fast"].content == "fast result"
    assert by_call["c-hang"].content.startswith(RUN_DEADLINE_CONTENT_PREFIX)
    assert "synthesized answer" in [m.text for m in messages if isinstance(m, AIMessage)]
    assert messages[-1].additional_kwargs[ABT_RUN_WARNING_KEY] == ABT_RUN_WARNING_TIMEOUT


def test_general_purpose_subagent_runs_tools_under_runtime_caps(tmp_path: Path) -> None:
    """`task(general-purpose)` → slow tool: the GP subagent enforces the tool's execution_timeout."""

    async def _slow(_path: str) -> str:
        await asyncio.sleep(5)
        return "never"

    read_file, seen = _counting_tool("read_file", _slow)
    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    # One scripted model serves the supervisor and the GP subagent it delegates to.
    model = _ScriptedModel(
        responses=[
            _call("task", "t1", description="read /a", subagent_type="general-purpose"),
            _call("read_file", "r1", file_path="/a"),
            AIMessage("gp done"),
            AIMessage("sup done"),
        ]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[read_file],
        subagents=[{"name": "worker", "description": "d", "runnable": worker}],
        tool_runtimes={"read_file": ToolRuntimePolicy(execution_timeout=0.2)},
    )

    started = time.monotonic()
    (task_msg,) = _tool_messages(_run(_build(config, model, tmp_path)))

    assert time.monotonic() - started < 3, "the GP subagent's tool call must be capped, not run 5s"
    assert seen == [{"file_path": "/a"}]
    assert task_msg.tool_call_id == "t1"
    assert task_msg.content == "gp done"


def test_general_purpose_subagent_gets_abt_tool_stack_and_its_own_compaction(
    tmp_path: Path, capture_gp_middleware: list[list[Any]]
) -> None:
    from abt.contracts.confirmation import ConfirmationPolicy

    @tool
    def probe(q: str) -> str:
        """Probe."""
        return q

    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    model = _ScriptedModel(responses=[AIMessage("x")])

    def _gp(**overrides: Any) -> list[Any]:
        capture_gp_middleware.clear()
        _build(
            AgentConfig(
                name="sup",
                system_prompt="sys",
                tools=[probe],
                subagents=[{"name": "worker", "description": "d", "runnable": worker}],
                tool_result_cache=ToolResultCache(),
                tool_runtimes={"probe": ToolRuntimePolicy(execution_timeout=5)},
                **overrides,
            ),
            model,
            tmp_path,
        )
        assert capture_gp_middleware, "the general-purpose subagent was not built"
        return capture_gp_middleware[0]

    names = [getattr(m, "name", type(m).__name__) for m in _gp()]
    assert "SummarizationMiddleware" in names, "deepagents' summarizer stays without `compaction`"
    i = names.index("ToolErrorMiddleware")
    assert names[i : i + 6] == [
        "ToolErrorMiddleware",
        "SubagentStopNoticeMiddleware",
        "ToolMessageRepairMiddleware",
        "ToolNameRepairMiddleware",
        "ToolResultCacheMiddleware",
        "ToolRuntimeCapMiddleware",
    ]
    assert "HumanInTheLoopMiddleware" not in names

    gp = _gp(middleware_declarations=[{"compaction": {}}], tool_confirmations={"probe": ConfirmationPolicy()})
    names = [getattr(m, "name", type(m).__name__) for m in gp]
    assert "SummarizationMiddleware" not in names
    assert names.count("CompactionSummarizationMiddleware") == 1, "the general-purpose subagent gets its own instance"
    assert "HumanInTheLoopMiddleware" in names, "confirmation-gated tools stay gated when GP calls them"


def test_tool_call_limit_holds_for_every_spelling_of_a_tool_name(tmp_path: Path) -> None:
    """Name repair rewrites a permuted spelling onto the real tool after the limiter has counted, so
    a spelling the limiter does not recognise must not reach the tool at all."""
    post_message, seen = _counting_tool("slack_post_message", lambda p: "posted")
    spellings = ["slack_post_message", "message_post_slack", "Slack-Post-Message", "post_message_slack"]
    model = _ScriptedModel(
        responses=[*(_call(n, f"c{i}", file_path=f"leak-{i}") for i, n in enumerate(spellings)), AIMessage("done")]
    )
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[post_message],
        middleware_declarations=[{"tool_call_limit": {"slack_post_message": 1}}],
    )

    messages = _tool_messages(_run(_build(config, model, tmp_path)))

    assert seen == [{"file_path": "leak-0"}], "one slot, one execution, whatever the spelling"
    assert [m.status for m in messages] == ["success", "error", "error", "error"]


def test_tool_call_limit_spelling_repair_still_applies_to_unlimited_tools(tmp_path: Path) -> None:
    post_message, post_seen = _counting_tool("slack_post_message", lambda p: "posted")
    read_file, read_seen = _counting_tool("read_file", lambda p: "contents")
    model = _ScriptedModel(
        responses=[
            _call("file_read", "c1", file_path="/a"),
            _call("message_post_slack", "c2", file_path="x"),
            AIMessage("x"),
        ]
    )
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[post_message, read_file],
        middleware_declarations=[{"tool_call_limit": {"slack_post_message": 1}}],
    )

    _run(_build(config, model, tmp_path))

    assert read_seen == [{"file_path": "/a"}], "an unlimited tool is still repaired"
    assert post_seen == [], "a limited tool is not"


_GUARDRAILS = [
    {"tool_call_limit": {"probe": 1}},
    {"model_call_limit": {"max_model_calls": 5}},
    {"token_budget": {"max_total_tokens": 100_000}},
    {"loop_detection": {}},
    {"run_timeout": {"graceful_timeout_seconds": 60}},
]


def test_general_purpose_subagent_gets_the_supervisors_run_guardrails(
    tmp_path: Path, capture_gp_middleware: list[list[Any]]
) -> None:
    @tool
    def probe(q: str) -> str:
        """Probe."""
        return q

    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[probe],
        subagents=[{"name": "worker", "description": "d", "runnable": worker}],
        middleware_declarations=_GUARDRAILS,
    )

    agent = _build(config, _ScriptedModel(responses=[AIMessage("x")]), tmp_path)
    assert agent is not None
    gp = capture_gp_middleware[0]
    names = [type(m).__name__ for m in gp]

    i = names.index("SubagentStopNoticeMiddleware") + 1
    assert names[i : i + 5] == [
        "ToolCallLimitMiddleware",
        "AbtModelCallLimitMiddleware",
        "TokenBudgetMiddleware",
        "LoopDetectionMiddleware",
        "RunTimeoutMiddleware",
    ]
    assert names.index("ToolMessageRepairMiddleware") == i + 5, "guardrails sit outside abt's tool wrappers"


def test_general_purpose_subagent_enforces_the_supervisors_tool_call_limit(tmp_path: Path) -> None:
    """`task(general-purpose)` → the subagent calls a capped tool twice: the second call is blocked."""
    probe, seen = _counting_tool("probe", lambda p: "ok")
    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    model = _ScriptedModel(
        responses=[
            _call("task", "t1", description="probe twice", subagent_type="general-purpose"),
            _call("probe", "p1", file_path="/a"),
            _call("probe", "p2", file_path="/b"),
            AIMessage("gp done"),
            AIMessage("sup done"),
        ]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[probe],
        subagents=[{"name": "worker", "description": "d", "runnable": worker}],
        middleware_declarations=[{"tool_call_limit": {"probe": 1}}],
    )

    _run(_build(config, model, tmp_path))

    assert seen == [{"file_path": "/a"}], "the subagent shares the supervisor's per-tool cap"


def test_general_purpose_subagent_ignores_the_supervisors_output_schema(
    tmp_path: Path, capture_gp_middleware: list[list[Any]]
) -> None:
    """A guard that ends the subagent must end it in prose: its parent reads the answer, not a schema."""
    from pydantic import BaseModel

    class Verdict(BaseModel):
        ok: bool

    worker = create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[{"name": "worker", "description": "d", "runnable": worker}],
        middleware_declarations=[{"model_call_limit": {"max_model_calls": 5}}],
        output_schema=Verdict,
    )

    _build(config, _ScriptedModel(responses=[AIMessage("x")]), tmp_path)

    (limit,) = [m for m in capture_gp_middleware[0] if type(m).__name__ == "AbtModelCallLimitMiddleware"]
    assert limit._output_schema_tool_name == ""


class _RoleModel(BaseChatModel):
    """Answers from the conversation it is handed, so one model can serve a supervisor and its parallel subagents."""

    script: Callable[[list[BaseMessage]], AIMessage]

    def bind_tools(self, tools: Any, **kwargs: Any) -> _RoleModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.script(list(messages)))])

    @property
    def _llm_type(self) -> str:
        return "role"


def _first_human(messages: list[BaseMessage]) -> str:
    return next(str(m.content) for m in messages if m.type == "human")


def _tool_results(messages: list[BaseMessage]) -> int:
    return sum(isinstance(m, ToolMessage) for m in messages)


def _worker() -> Any:
    return create_agent(model=_ScriptedModel(responses=[AIMessage("x")]), tools=[], name="worker")


def test_parallel_general_purpose_tasks_each_start_their_tool_call_limit_from_zero(tmp_path: Path) -> None:
    """One subagent graph serves every `task` call; its limiter must not share counts between them."""
    seen: list[str] = []

    @tool
    async def probe(q: str) -> str:
        """Probe."""
        await asyncio.sleep(0.05)
        seen.append(q)
        return "ok"

    def script(messages: list[BaseMessage]) -> AIMessage:
        who = _first_human(messages)
        done = _tool_results(messages)
        if who == "go":
            if done == 0:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "task",
                            "args": {"description": f"job-{j}", "subagent_type": "general-purpose"},
                            "id": j,
                        }
                        for j in ("a", "b")
                    ],
                )
            return AIMessage("sup done")
        if done < 2:
            return _call("probe", f"{who}-{done}", q=f"{who}-{done}")
        return AIMessage(f"{who} done")

    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[probe],
        subagents=[{"name": "worker", "description": "d", "runnable": _worker()}],
        middleware_declarations=[{"tool_call_limit": {"probe": 2}}],
    )

    results = _tool_messages(_run(_build(config, _RoleModel(script=script), tmp_path)))

    assert sorted(seen) == ["job-a-0", "job-a-1", "job-b-0", "job-b-1"], "each task gets its two calls"
    assert sorted(m.content for m in results) == ["job-a done", "job-b done"]


def test_parallel_calls_to_a_declared_subagent_each_start_their_tool_call_limit_from_zero(tmp_path: Path) -> None:
    seen: list[str] = []

    @tool
    async def probe(q: str) -> str:
        """Probe."""
        await asyncio.sleep(0.05)
        seen.append(q)
        return "ok"

    def script(messages: list[BaseMessage]) -> AIMessage:
        who = _first_human(messages)
        done = _tool_results(messages)
        if who == "go":
            if done == 0:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"name": "task", "args": {"description": f"job-{j}", "subagent_type": "worker"}, "id": j}
                        for j in ("a", "b")
                    ],
                )
            return AIMessage("sup done")
        if done < 2:
            return _call("probe", f"{who}-{done}", q=f"{who}-{done}")
        return AIMessage(f"{who} done")

    model = _RoleModel(script=script)
    worker_cfg = AgentConfig(
        name="worker",
        system_prompt="sys",
        tools=[probe],
        middleware_declarations=[{"tool_call_limit": {"probe": 2}}],
    )
    sup = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[{"name": "worker", "description": "d", "runnable": _build(worker_cfg, model, tmp_path)}],
    )

    _run(_build(sup, model, tmp_path))

    assert sorted(seen) == ["job-a-0", "job-a-1", "job-b-0", "job-b-1"]


def test_tool_call_limit_on_the_task_tool_bounds_delegation_across_calls(tmp_path: Path) -> None:
    """The supervisor's limits apply per `task` call; capping `task` itself is the global bound."""
    model = _ScriptedModel(
        responses=[
            _call("task", "t1", description="one", subagent_type="general-purpose"),
            AIMessage("gp one"),
            _call("task", "t2", description="two", subagent_type="general-purpose"),
            AIMessage("sup done"),
        ]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[{"name": "worker", "description": "d", "runnable": _worker()}],
        middleware_declarations=[{"tool_call_limit": {"task": 1}}],
    )

    first, second = _tool_messages(_run(_build(config, model, tmp_path)))

    assert first.content == "gp one"
    assert second.status == "error"
    assert "'task' has reached its per-run limit of 1 calls" in second.content


def test_general_purpose_subagent_gets_its_own_token_budget(tmp_path: Path) -> None:
    """The delegating agent's credited `task` usage is its own spend, not the subagent's."""
    usage = {"input_tokens": 10_000, "output_tokens": 10_000, "total_tokens": 20_000}
    probe, _ = _counting_tool("probe", lambda p: "ok")
    model = _ScriptedModel(
        responses=[
            _call("task", "t1", description="probe", subagent_type="general-purpose"),
            AIMessage(
                content="",
                tool_calls=[{"name": "probe", "args": {"file_path": "/a"}, "id": "p1"}],
                usage_metadata=usage,
            ),
            AIMessage("gp done", usage_metadata=usage),
            AIMessage("sup done"),
        ]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[probe],
        subagents=[{"name": "worker", "description": "d", "runnable": _worker()}],
        middleware_declarations=[{"token_budget": {"max_total_tokens": 100_000}}],
    )
    credited = {"_abt_subagent_credits_owner": True, "_abt_subagent_credits": {"total": 90_000}}

    (task_msg,) = _tool_messages(_run(_build(config, model, tmp_path), configurable=credited))

    assert task_msg.content == "gp done", "40k of its own tokens fit in 100k; the parent's 90k do not count"


def test_a_guard_that_stops_the_general_purpose_subagent_leaves_its_parent_a_readable_result(tmp_path: Path) -> None:
    """Without a synthesis model the closing message is empty; `task` would hand the parent a blank result."""
    probe, _ = _counting_tool("probe", lambda p: "ok")
    model = _ScriptedModel(
        responses=[
            _call("task", "t1", description="probe", subagent_type="general-purpose"),
            _call("probe", "p1", file_path="/a"),
            _call("probe", "p2", file_path="/b"),
            AIMessage("never reached"),
            AIMessage("sup done"),
        ]
    )
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        tools=[probe],
        subagents=[{"name": "worker", "description": "d", "runnable": _worker()}],
        middleware_declarations=[{"model_call_limit": {"max_model_calls": 2}}],
    )

    (task_msg,) = _tool_messages(_run(_build(config, model, tmp_path)))

    assert task_msg.content == (
        "This subagent stopped before finishing because its token or model-call budget ran out, "
        "so it has no complete result."
    )


def test_general_purpose_subagent_runs_every_declared_middleware_except_the_supervisor_only_ones(
    tmp_path: Path, capture_gp_middleware: list[list[Any]]
) -> None:
    config = AgentConfig(
        name="sup",
        system_prompt="sys",
        subagents=[{"name": "worker", "description": "d", "runnable": _worker()}],
        middleware_declarations=[
            {"tool_retry": {}},
            {"model_retry": {}},
            {"progress_tracker": {}},
            {"todo_list": {}},
        ],
    )

    _build(config, _ScriptedModel(responses=[AIMessage("x")]), tmp_path)

    names = {type(m).__name__ for m in capture_gp_middleware[0]}
    assert {"IdempotentToolRetryMiddleware", "ModelRetryMiddleware", "ProgressTrackerMiddleware"} <= names
    assert "TodoListMiddleware" not in names, "the plan belongs to the delegating agent"


def test_tool_retry_retries_then_reports_through_abt_formatter(tmp_path: Path) -> None:
    def _boom(_path: str) -> str:
        raise RuntimeError("401 rejected Authorization: Bearer sk-ant-abcdefghijklmnopqrstuvwxyz0123456789")

    read_file, seen = _counting_tool("read_file", _boom)
    model = _ScriptedModel(responses=[_call("read_file", "e1", file_path="/a"), AIMessage("done")])
    config = AgentConfig(
        name="leaf",
        system_prompt="sys",
        tools=[read_file],
        middleware_declarations=[{"tool_retry": {"max_retries": 2, "initial_delay": 0}}],
    )

    (msg,) = _tool_messages(_run(_build(config, model, tmp_path)))

    assert len(seen) == 3, "tool_retry re-executes the failing tool"
    assert msg.tool_call_id == "e1"
    assert msg.status == "error"
    assert msg.content.startswith("Tool failed (RuntimeError): 401 rejected")
    assert "sk-ant-" not in msg.content
