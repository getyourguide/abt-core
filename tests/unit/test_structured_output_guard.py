"""A ``ToolStrategy`` agent whose final turn is prose is asked once for the schema call.

Every test but the unit-level ones builds a real graph through ``create_agent_from_config`` and drives it
with a scripted model whose ``bind_tools`` ignores ``tool_choice`` — the provider behaviour that lets a
model answer in prose when the schema tool call was meant to be forced.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from pydantic import BaseModel

from abt.infra.llm.constants import ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_KEY
from abt.infra.llm.structured_output_guard import _NUDGE_MARKER, StructuredOutputGuardMiddleware
from abt.runtime import agent_factory
from abt.runtime.agent_factory import create_agent_from_config
from abt.runtime.config import AgentConfig

PROSE = "The capital of France is Paris."


class Answer(BaseModel):
    summary: str


class _ScriptedModel(BaseChatModel):
    """Replays *responses* one per model call and records the messages each call received."""

    responses: Sequence[BaseMessage] = []
    seen: list[list[BaseMessage]] = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> _ScriptedModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> ChatResult:
        self.seen.append(list(messages))
        return ChatResult(generations=[ChatGeneration(message=self.responses[len(self.seen) - 1])])

    @property
    def _llm_type(self) -> str:
        return "scripted"


def _usage(tokens: int) -> dict[str, int] | None:
    return {"input_tokens": tokens, "output_tokens": 0, "total_tokens": tokens} if tokens else None


def _call(name: str, call_id: str, **args: Any) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


def _prose(text: str = PROSE, *, tokens: int = 0) -> AIMessage:
    return AIMessage(content=text, usage_metadata=_usage(tokens))


def _answer(*, tokens: int = 0) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": "Answer", "args": {"summary": "Paris"}, "id": "a1"}],
        usage_metadata=_usage(tokens),
    )


PROBE = _call("probe", "p1", q="x")


@tool
def probe(q: str) -> str:
    """Probe."""
    return q


def _build(model: BaseChatModel, tmp_path: Path, **overrides: Any) -> Any:
    fields = {"tools": [probe], "output_schema": Answer, **overrides}
    config = AgentConfig(name="guarded", system_prompt="sys", **fields)
    with (
        patch("abt.runtime.agent_factory.get_model", lambda *a, **k: model),
        patch("abt.runtime.middleware_builder.get_model", lambda *a, **k: model),
        patch("abt.runtime.middleware_builder.get_project_root", lambda: tmp_path),
        patch("abt.runtime.agent_factory.get_project_root", lambda: tmp_path),
        patch("abt.runtime.agent_backend.get_package_root", lambda: tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", lambda: tmp_path / "external"),
    ):
        return create_agent_from_config(config, run_results_dir=tmp_path / "run_results")


def _invoke_sync(agent: Any) -> dict[str, Any]:
    return agent.invoke({"messages": [("user", "go")]})


def _invoke_async(agent: Any) -> dict[str, Any]:
    return asyncio.run(agent.ainvoke({"messages": [("user", "go")]}))


@pytest.fixture(params=[_invoke_sync, _invoke_async], ids=["sync", "async"])
def invoke(request: pytest.FixtureRequest) -> Callable[[Any], dict[str, Any]]:
    return request.param


def _model(*responses: BaseMessage) -> _ScriptedModel:
    return _ScriptedModel(responses=responses, seen=[])


def _nudges(messages: Sequence[BaseMessage]) -> list[BaseMessage]:
    return [m for m in messages if isinstance(m, HumanMessage) and m.additional_kwargs.get(_NUDGE_MARKER)]


def _run_warnings(messages: Sequence[BaseMessage]) -> list[Any]:
    return [m.additional_kwargs[ABT_RUN_WARNING_KEY] for m in messages if m.additional_kwargs.get(ABT_RUN_WARNING_KEY)]


# ── recovery ─────────────────────────────────────────────────────────────────


def test_prose_final_turn_is_answered_with_one_instruction_and_recovers(
    tmp_path: Path, invoke: Callable[..., Any]
) -> None:
    model = _model(PROBE, _prose(), _answer())

    state = invoke(_build(model, tmp_path))

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 3
    (nudge,) = _nudges(state["messages"])
    assert "`Answer`" in nudge.content
    assert model.seen[2][-1] == nudge, "the retry is shown the instruction right after its own prose turn"
    assert model.seen[2][-2].content == PROSE


def test_second_prose_turn_ends_the_run_as_before(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _prose(), _prose("Still no tool call."))

    state = invoke(_build(model, tmp_path))

    assert state.get("structured_response") is None
    assert len(model.seen) == 3, "exactly one retry"
    assert len(_nudges(state["messages"])) == 1
    assert state["messages"][-1].content == "Still no tool call."


def test_schema_call_on_the_first_try_is_not_retried(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _answer())

    state = invoke(_build(model, tmp_path))

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 2
    assert not _nudges(state["messages"])


def test_invalid_schema_args_stay_with_handle_errors(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _call("Answer", "a0"), _answer())

    state = invoke(_build(model, tmp_path))

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 3
    assert not _nudges(state["messages"])


def test_agent_without_tools_gets_the_instruction_on_langchains_own_retry(
    tmp_path: Path, invoke: Callable[..., Any]
) -> None:
    """LangChain already loops back on prose for a tool-less agent; the retry must carry the instruction."""
    model = _model(_prose(), _answer())

    state = invoke(_build(model, tmp_path, tools=[]))

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 2
    assert len(_nudges(state["messages"])) == 1
    assert model.seen[1][-1] == _nudges(state["messages"])[0]


def test_tool_call_after_the_instruction_that_ends_in_prose_is_not_asked_again(
    tmp_path: Path, invoke: Callable[..., Any]
) -> None:
    model = _model(PROBE, _prose(), _call("probe", "p2", q="y"), _prose("Done, no schema."))

    state = invoke(_build(model, tmp_path))

    assert len(_nudges(state["messages"])) == 1, "once per user turn, not once per prose slip"
    assert state.get("structured_response") is None


@pytest.mark.parametrize("final", [_prose, lambda: _prose("Still no tool call.")], ids=["recovers", "second-prose"])
def test_strict_tools_agent_on_a_model_without_native_structured_output_is_guarded(
    tmp_path: Path, invoke: Callable[..., Any], final: Callable[[], BaseMessage]
) -> None:
    """``strict_tools: true`` hands LangChain the bare schema; with no ``structured_output`` in the model's
    profile it falls back to ``ToolStrategy`` — the same prose failure, so the same guard."""
    recovers = final is _prose
    model = _model(PROBE, _prose(), _answer() if recovers else final())

    state = invoke(_build(model, tmp_path, strict_tools=True))

    assert (state.get("structured_response") == Answer(summary="Paris")) is recovers
    assert len(model.seen) == 3
    assert len(_nudges(state["messages"])) == 1


def test_native_structured_output_is_untouched_by_the_guard(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    """``ProviderStrategy`` (the model's profile advertises it) parses the reply itself; the guard stays out."""
    model = _model(PROBE, AIMessage('{"summary": "Paris"}'))
    model.profile = {"structured_output": True}

    state = invoke(_build(model, tmp_path, strict_tools=True))

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 2
    assert not _nudges(state["messages"])


def test_supervisor_recovers_too(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    worker = create_agent(model=_model(AIMessage("x")), tools=[probe], name="worker")
    model = _model(_prose(), _answer())

    state = invoke(
        _build(
            model,
            tmp_path,
            subagents=[{"name": "worker", "description": "d", "runnable": worker}],
            general_purpose_enabled=False,
        )
    )

    assert state["structured_response"] == Answer(summary="Paris")
    assert len(model.seen) == 2


# ── the retry is an ordinary model call to the run's guardrails ──────────────


def test_spent_model_call_limit_ends_the_run_instead_of_retrying(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _prose(), _answer())

    state = invoke(_build(model, tmp_path, middleware_declarations=[{"model_call_limit": {"max_model_calls": 2}}]))

    assert len(model.seen) == 2, "the retry would be a third call"
    assert state.get("structured_response") is None
    assert _run_warnings(state["messages"]), "the limit ended the run with its own closing message"


def test_retry_that_fits_under_the_model_call_limit_recovers(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _prose(), _answer())

    state = invoke(_build(model, tmp_path, middleware_declarations=[{"model_call_limit": {"max_model_calls": 3}}]))

    assert len(model.seen) == 3
    assert state["structured_response"] == Answer(summary="Paris")


def test_retry_is_charged_to_the_token_budget(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    """Two 600-token attempts are 1200 tokens: the prose turn must not drop out of the total."""
    model = _model(PROBE, _prose(tokens=600), _answer(tokens=600))

    state = invoke(_build(model, tmp_path, middleware_declarations=[{"token_budget": {"max_total_tokens": 1000}}]))

    assert _run_warnings(state["messages"]) == [ABT_RUN_WARNING_BUDGET]


def test_retry_within_the_token_budget_ends_normally(tmp_path: Path, invoke: Callable[..., Any]) -> None:
    model = _model(PROBE, _prose(tokens=100), _answer(tokens=100))

    state = invoke(_build(model, tmp_path, middleware_declarations=[{"token_budget": {"max_total_tokens": 1000}}]))

    assert state["structured_response"] == Answer(summary="Paris")
    assert not _run_warnings(state["messages"])


# ── attachment ───────────────────────────────────────────────────────────────


def _middleware_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: BaseChatModel, **overrides: Any
) -> list[str]:
    """Middleware handed to ``create_agent`` (LangChain's for a leaf, deepagents' for a supervisor)."""
    import deepagents.graph as deepagents_graph

    captured: list[list[Any]] = []

    def _spy(real: Callable[..., Any]) -> Callable[..., Any]:
        def _inner(*args: Any, **kwargs: Any) -> Any:
            captured.append(list(kwargs["middleware"]))
            return real(*args, **kwargs)

        return _inner

    monkeypatch.setattr(agent_factory, "lc_create_agent", _spy(agent_factory.lc_create_agent))
    monkeypatch.setattr(deepagents_graph, "create_agent", _spy(deepagents_graph.create_agent))
    _build(model, tmp_path, **overrides)
    return [type(m).__name__ for m in captured[0]]


def _native(model: _ScriptedModel) -> _ScriptedModel:
    model.profile = {"structured_output": True}
    return model


@pytest.mark.parametrize(
    ("overrides", "native", "attached"),
    [
        pytest.param({}, False, True, id="tool-strategy"),
        pytest.param({}, True, True, id="tool-strategy-ignores-the-native-profile"),
        pytest.param({"strict_tools": True}, False, True, id="strict-tools-falls-back-to-tool-strategy"),
        pytest.param({"strict_tools": True}, True, False, id="strict-tools-native-provider-strategy"),
        pytest.param({"output_schema": None}, False, False, id="no-schema"),
    ],
)
def test_guard_is_attached_only_where_the_final_turn_can_be_prose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, Any], native: bool, attached: bool
) -> None:
    model = _native(_model(_answer())) if native else _model(_answer())

    names = _middleware_names(tmp_path, monkeypatch, model, **overrides)

    assert ("StructuredOutputGuardMiddleware" in names) is attached
    if attached:
        assert names.index("ToolErrorMiddleware") < names.index("StructuredOutputGuardMiddleware")
        assert names.index("StructuredOutputGuardMiddleware") < names.index("ToolMessageRepairMiddleware")


@pytest.mark.parametrize(("native", "attached"), [(True, False), (False, True)], ids=["native", "fallback"])
def test_supervisor_with_strict_tools_follows_the_same_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool, attached: bool
) -> None:
    worker = create_agent(model=_model(AIMessage("x")), tools=[probe], name="worker")
    model = _native(_model(_answer())) if native else _model(_answer())

    names = _middleware_names(
        tmp_path,
        monkeypatch,
        model,
        strict_tools=True,
        subagents=[{"name": "worker", "description": "d", "runnable": worker}],
        general_purpose_enabled=False,
    )

    assert ("StructuredOutputGuardMiddleware" in names) is attached


def _round_trip_nodes(agent: Any) -> int:
    """Graph nodes visited per model round-trip: ``model``, ``tools`` and one per model hook."""
    return sum(1 for n in agent.nodes if n in ("model", "tools") or n.endswith((".before_model", ".after_model")))


@pytest.mark.parametrize(
    ("overrides", "native", "extra_nodes"),
    [
        pytest.param({}, False, 1, id="tool-strategy"),
        pytest.param({"strict_tools": True}, False, 1, id="strict-tools-fallback"),
        pytest.param({"strict_tools": True}, True, 0, id="strict-tools-native"),
    ],
)
def test_guard_node_is_counted_by_the_recursion_floor_only_when_attached(
    tmp_path: Path, overrides: dict[str, Any], native: bool, extra_nodes: int
) -> None:
    """A native-provider agent must keep every step it had: an inert hook would still cost one per call."""
    model = _native(_model(_answer())) if native else _model(_answer())
    agent = _build(model, tmp_path, **overrides)
    baseline = _build(_model(_answer()), tmp_path, output_schema=None)

    assert _round_trip_nodes(agent) == _round_trip_nodes(baseline) + extra_nodes


# ── the strategy decision is LangChain's, so pin what it answers ─────────────


class _Profiled(_ScriptedModel):
    model_name: str = "scripted"


@pytest.mark.parametrize(
    ("profile", "name", "has_tools", "expected"),
    [
        pytest.param({"structured_output": True}, "claude-x", True, True, id="profile-advertises-it"),
        pytest.param({"structured_output": True}, "claude-x", False, True, id="profile-advertises-it-without-tools"),
        pytest.param(None, "claude-x", True, False, id="no-profile-unknown-model"),
        pytest.param({"structured_output": False}, "claude-x", True, False, id="profile-denies-it"),
        pytest.param(None, "gpt-4o", True, True, id="name-fallback-list"),
        pytest.param(None, "eu.anthropic.claude-opus-4-7", True, True, id="native-by-name-only-no-profile-flag"),
        pytest.param({"structured_output": False}, "eu.anthropic.claude-sonnet-5-5", True, False, id="sonnet-5-5"),
        pytest.param(None, "eu.amazon.nova-lite-v1:0", True, False, id="nova-lite"),
        pytest.param({"structured_output": True}, "gemini-2.5-pro", True, False, id="gemini-2-with-tools-has-none"),
        pytest.param({"structured_output": True}, "gemini-2.5-pro", False, True, id="gemini-2-without-tools-has-it"),
        pytest.param({"structured_output": True}, "gemini-3-pro", True, True, id="gemini-3-with-tools-has-it"),
    ],
)
def test_native_structured_output_matches_what_langchain_picks(
    profile: dict[str, Any] | None, name: str, has_tools: bool, expected: bool
) -> None:
    """Delegating to a private LangChain function is only safe while its answers stay these; a
    LangChain upgrade that changes one fails here, not in a user's run."""
    model = _Profiled(responses=[], seen=[], model_name=name)
    model.profile = profile

    assert agent_factory._native_structured_output(model, has_tools=has_tools) is expected


def test_native_structured_output_assumes_no_native_when_langchain_moved_the_function(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fail towards the guard: an inert hook costs a graph step, a missing one costs the run."""
    monkeypatch.delattr("langchain.agents.factory._supports_provider_strategy")
    model = _native(_model())

    with caplog.at_level("WARNING", logger="abt.runtime.agent_factory"):
        assert agent_factory._native_structured_output(model, has_tools=True) is False

    assert "native structured output" in caplog.text


# ── the hook's decision, in isolation ────────────────────────────────────────

_GUARD = StructuredOutputGuardMiddleware(tool_name="Answer")


def _nudge() -> HumanMessage:
    return HumanMessage("n", additional_kwargs={_NUDGE_MARKER: True})


def _decide(messages: list[BaseMessage], **state: Any) -> dict[str, Any] | None:
    return _GUARD.after_model({"messages": messages, **state}, None)


def test_retries_a_prose_turn_with_a_jump_back_to_the_model() -> None:
    update = _decide([HumanMessage("go"), _prose()])

    assert update is not None
    assert update["jump_to"] == "model"
    assert len(_nudges(update["messages"])) == 1


def test_a_nudge_from_an_earlier_user_turn_does_not_block_a_new_turn() -> None:
    history = [HumanMessage("first"), _prose(), _nudge(), _prose("again"), HumanMessage("second"), _prose("third")]

    assert _decide(history) is not None
    assert _decide(history[:4]) is None, "same user turn: already asked once"


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param([], id="no-messages"),
        pytest.param([HumanMessage("go")], id="no-model-turn-yet"),
        pytest.param([HumanMessage("go"), _call("probe", "p1", q="x")], id="model-called-a-tool"),
        pytest.param(
            [HumanMessage("go"), AIMessage("closing", additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET})],
            id="ended-by-a-limit-or-budget",
        ),
    ],
)
def test_leaves_every_other_state_alone(messages: list[BaseMessage]) -> None:
    assert _decide(messages) is None


def test_a_structured_response_is_never_retried() -> None:
    assert _decide([HumanMessage("go"), _prose()], structured_response=Answer(summary="x")) is None
