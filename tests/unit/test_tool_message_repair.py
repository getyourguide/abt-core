"""Tests for ToolMessageRepairMiddleware and repair_tool_messages."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from abt.infra.llm.tool_message_repair import (
    EMPTY_TOOL_ERROR,
    EMPTY_TOOL_RESULT,
    OFFLOADED_MEDIA_KEY,
    OFFLOADED_MEDIA_UNAVAILABLE,
    ToolMessageRepairMiddleware,
    _find_orphans,
    is_thinking_replay_error,
    repair_tool_messages,
    thinking_replay_fallbacks,
)

# ── _find_orphans ─────────────────────────────────────────────────────────────


class TestFindOrphans:
    def test_returns_none_when_no_tool_calls(self):
        msgs = [HumanMessage(content="hi"), AIMessage(content="hello")]
        assert _find_orphans(msgs) is None

    def test_returns_none_when_all_answered(self):
        ai = AIMessage(content="", tool_calls=[{"id": "x", "name": "fn", "args": {}}])
        tm = ToolMessage(content="r", tool_call_id="x")
        assert _find_orphans([ai, tm]) is None

    def test_returns_index_map_for_orphans(self):
        ai = AIMessage(content="", tool_calls=[{"id": "x", "name": "fn", "args": {}}])
        result = _find_orphans([ai])
        assert result == {0: ["x"]}

    def test_tm_before_ai_is_answered(self):
        # ToolMessage appearing before its AIMessage should still suppress repair
        tm = ToolMessage(content="r", tool_call_id="x")
        ai = AIMessage(content="", tool_calls=[{"id": "x", "name": "fn", "args": {}}])
        assert _find_orphans([tm, ai]) is None


# ── repair_tool_messages ──────────────────────────────────────────────────────────


class TestRepairMessages:
    def test_no_op_on_empty(self):
        assert repair_tool_messages([]) is None

    def test_no_op_on_well_formed(self):
        ai = AIMessage(content="", tool_calls=[{"id": "abc", "name": "fn", "args": {}}])
        tm = ToolMessage(content="result", tool_call_id="abc")
        assert repair_tool_messages([ai, tm]) is None

    def test_no_op_no_tool_calls(self):
        msgs = [HumanMessage(content="hi"), AIMessage(content="hello")]
        assert repair_tool_messages(msgs) is None

    def test_repairs_single_orphan(self):
        ai = AIMessage(content="", tool_calls=[{"id": "x1", "name": "fn", "args": {}}])
        result = repair_tool_messages([ai])
        assert result is not None
        assert len(result) == 2
        assert isinstance(result[0], AIMessage)
        assert isinstance(result[1], ToolMessage)
        assert result[1].tool_call_id == "x1"

    def test_repairs_parallel_orphans(self):
        ai = AIMessage(
            content="",
            tool_calls=[
                {"id": "id1", "name": "fn1", "args": {}},
                {"id": "id2", "name": "fn2", "args": {}},
            ],
        )
        result = repair_tool_messages([ai])
        assert result is not None
        tool_msgs = [m for m in result if isinstance(m, ToolMessage)]
        assert {m.tool_call_id for m in tool_msgs} == {"id1", "id2"}

    def test_repairs_only_orphan_leaves_answered_alone(self):
        ai = AIMessage(
            content="",
            tool_calls=[
                {"id": "answered", "name": "fn1", "args": {}},
                {"id": "orphan", "name": "fn2", "args": {}},
            ],
        )
        tm = ToolMessage(content="ok", tool_call_id="answered")
        result = repair_tool_messages([ai, tm])
        assert result is not None
        new_tool_msgs = [m for m in result if isinstance(m, ToolMessage) and m.tool_call_id == "orphan"]
        assert len(new_tool_msgs) == 1

    def test_skips_tool_calls_without_id(self):
        ai = AIMessage(content="", tool_calls=[{"id": None, "name": "fn", "args": {}}])
        assert repair_tool_messages([ai]) is None

    def test_synthetic_message_inserted_after_ai_message(self):
        ai = AIMessage(content="", tool_calls=[{"id": "z", "name": "fn", "args": {}}])
        human = HumanMessage(content="next turn")
        result = repair_tool_messages([ai, human])
        assert result is not None
        # synthetic ToolMessage injected immediately after the AIMessage
        assert isinstance(result[0], AIMessage)
        assert isinstance(result[1], ToolMessage)
        assert isinstance(result[2], HumanMessage)


# ── ToolMessageRepairMiddleware ──────────────────────────────────────────────────


class TestToolMessageRepairMiddleware:
    def _make_request(self, messages):
        req = MagicMock()
        req.messages = messages
        req.override = lambda **kw: MagicMock(messages=kw["messages"])
        return req

    def test_name(self):
        assert ToolMessageRepairMiddleware().name == "ToolMessageRepairMiddleware"

    def test_wrap_no_repair_needed(self):
        ai = AIMessage(content="", tool_calls=[{"id": "ok", "name": "fn", "args": {}}])
        tm = ToolMessage(content="r", tool_call_id="ok")
        request = self._make_request([ai, tm])
        handler = MagicMock(return_value="sentinel")

        result = ToolMessageRepairMiddleware().wrap_model_call(request, handler)

        # handler called with the original request (no override)
        handler.assert_called_once_with(request)
        assert result == "sentinel"

    def test_wrap_repair_injects_synthetic(self):
        ai = AIMessage(content="", tool_calls=[{"id": "orphan", "name": "fn", "args": {}}])
        request = self._make_request([ai])
        captured: list = []

        def handler(req):
            captured.append(req)
            return "done"

        ToolMessageRepairMiddleware().wrap_model_call(request, handler)

        patched = captured[0]
        tool_msgs = [m for m in patched.messages if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_call_id == "orphan"

    @pytest.mark.asyncio
    async def test_awrap_repair_injects_synthetic(self):
        ai = AIMessage(content="", tool_calls=[{"id": "orphan", "name": "fn", "args": {}}])
        request = self._make_request([ai])
        captured: list = []

        async def handler(req):
            captured.append(req)
            return "done"

        await ToolMessageRepairMiddleware().awrap_model_call(request, handler)

        tool_msgs = [m for m in captured[0].messages if isinstance(m, ToolMessage)]
        assert len(tool_msgs) == 1
        assert tool_msgs[0].tool_call_id == "orphan"


# ── blank tool results ────────────────────────────────────────────────────────


def _call(call_id: str = "c1") -> AIMessage:
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": "pr_review", "args": {}}])


class TestBlankToolResults:
    """A silent tool success (``gh pr review``) must not reach a provider as an empty result."""

    @pytest.mark.parametrize(
        "content",
        ["", "   \n", [], [{"type": "text", "text": ""}], [{"type": "text", "text": "  "}], [""]],
        ids=["empty", "whitespace", "empty-list", "empty-text-block", "blank-text-block", "empty-str-block"],
    )
    def test_blank_content_is_replaced(self, content):
        result = repair_tool_messages([_call(), ToolMessage(content=content, tool_call_id="c1")])
        assert result is not None
        assert result[1].content == EMPTY_TOOL_RESULT

    @pytest.mark.parametrize(
        "content",
        ["done", "0", [{"type": "text", "text": "ok"}], [{"type": "image", "base64": "x", "mime_type": "image/png"}]],
        ids=["text", "zero", "text-block", "image-block"],
    )
    def test_real_content_is_untouched(self, content):
        assert repair_tool_messages([_call(), ToolMessage(content=content, tool_call_id="c1")]) is None

    def test_preserves_identity_fields_and_does_not_mutate_input(self):
        original = ToolMessage(
            content="", tool_call_id="c1", name="pr_review", status="error", artifact={"k": 1}, id="m-1"
        )
        result = repair_tool_messages([_call(), original])
        assert result is not None
        fixed = result[1]
        assert (fixed.tool_call_id, fixed.name, fixed.status, fixed.artifact, fixed.id) == (
            "c1",
            "pr_review",
            "error",
            {"k": 1},
            "m-1",
        )
        # graph state and checkpoints share these objects
        assert original.content == ""

    def test_repairs_blank_and_orphan_in_one_pass(self):
        msgs = [_call("a"), ToolMessage(content="", tool_call_id="a"), _call("b")]
        result = repair_tool_messages(msgs)
        assert result is not None
        tool_msgs = [m for m in result if isinstance(m, ToolMessage)]
        assert {m.tool_call_id for m in tool_msgs} == {"a", "b"}
        assert all(m.content for m in tool_msgs)

    def test_blank_error_result_is_not_phrased_as_success(self):
        """ "returned no output" next to a failed call would read as a silent success."""
        result = repair_tool_messages([_call(), ToolMessage(content="", tool_call_id="c1", status="error")])
        assert result is not None
        assert result[1].content == EMPTY_TOOL_ERROR
        assert result[1].status == "error"
        assert EMPTY_TOOL_ERROR != EMPTY_TOOL_RESULT

    def test_second_pass_is_a_no_op(self):
        first = repair_tool_messages([_call(), ToolMessage(content="", tool_call_id="c1")])
        assert first is not None
        assert repair_tool_messages(first) is None

    def test_middleware_repairs_blank_before_model_call(self):
        request = TestToolMessageRepairMiddleware()._make_request([_call(), ToolMessage(content="", tool_call_id="c1")])
        captured: list = []
        ToolMessageRepairMiddleware().wrap_model_call(request, captured.append)
        assert captured[0].messages[1].content == EMPTY_TOOL_RESULT

    @pytest.mark.asyncio
    async def test_async_middleware_repairs_blank_before_model_call(self):
        request = TestToolMessageRepairMiddleware()._make_request([_call(), ToolMessage(content="", tool_call_id="c1")])
        captured: list = []

        async def handler(req):
            captured.append(req)

        await ToolMessageRepairMiddleware().awrap_model_call(request, handler)
        assert captured[0].messages[1].content == EMPTY_TOOL_RESULT


class TestProviderWireFormat:
    """What actually leaves for OpenAI: no empty ``content`` / ``output`` after repair."""

    @staticmethod
    def _history(content: str) -> list:
        return [HumanMessage(content="review it"), _call(), ToolMessage(content=content, tool_call_id="c1")]

    @pytest.mark.parametrize("use_responses_api", [False, True], ids=["chat-completions", "responses"])
    def test_repaired_history_has_no_empty_tool_output(self, use_responses_api):
        ChatOpenAI = pytest.importorskip("langchain_openai").ChatOpenAI  # optional extra

        model = ChatOpenAI(model="gpt-5.6-luna", api_key="unused", use_responses_api=use_responses_api)
        repaired = repair_tool_messages(self._history(""))
        assert repaired is not None

        def tool_outputs(messages):
            payload = model._get_request_payload(messages)
            items = payload["input"] if use_responses_api else payload["messages"]
            key = "output" if use_responses_api else "content"
            return [i[key] for i in items if i.get("type") == "function_call_output" or i.get("role") == "tool"]

        assert tool_outputs(repaired) == [EMPTY_TOOL_RESULT]


def test_large_real_result_is_not_copied() -> None:
    """Runs on every model call over every tool result — a real result must cost no allocation."""
    big = "x" * 5_000_000
    messages = [_call(), ToolMessage(content=big, tool_call_id="c1")]
    assert repair_tool_messages(messages) is None


class TestOffloadedMedia:
    """A reference left by ``offload_binary_content`` must never reach the provider."""

    @staticmethod
    def _stubbed() -> ToolMessage:
        block = {"type": "file", "mime_type": "application/pdf", OFFLOADED_MEDIA_KEY: "a" * 64}
        return ToolMessage(content=[block], tool_call_id="x")

    def test_unresolved_reference_becomes_a_notice(self):
        repaired = repair_tool_messages([self._stubbed()])
        assert repaired is not None
        assert repaired[0].content == [{"type": "text", "text": OFFLOADED_MEDIA_UNAVAILABLE}]

    def test_only_the_reference_is_replaced(self):
        message = HumanMessage(
            content=[{"type": "text", "text": "look"}, {"type": "image", OFFLOADED_MEDIA_KEY: "b" * 64}]
        )
        repaired = repair_tool_messages([message])
        assert repaired is not None
        assert repaired[0].content == [
            {"type": "text", "text": "look"},
            {"type": "text", "text": OFFLOADED_MEDIA_UNAVAILABLE},
        ]

    def test_the_stored_message_is_not_mutated(self):
        original = self._stubbed()
        repair_tool_messages([original])
        assert OFFLOADED_MEDIA_KEY in original.content[0]

    def test_resolved_media_and_plain_history_need_no_repair(self):
        resolved = ToolMessage(content=[{"type": "file", "base64": "AAAA"}], tool_call_id="x")
        assert repair_tool_messages([resolved, HumanMessage(content="hi")]) is None


# ── blank text parts in a replayed reply ─────────────────────────────────────────


class TestBlankTextParts:
    @staticmethod
    def _thinking_reply() -> AIMessage:
        """A streamed reply from a model that thinks first, as stored in a checkpoint."""
        return AIMessage(content=["", {"type": "thinking", "thinking": "", "signature": "sig"}, "The answer"])

    def test_blank_string_part_is_dropped_and_the_rest_kept(self):
        repaired = repair_tool_messages([HumanMessage(content="q"), self._thinking_reply()])
        assert repaired is not None
        assert repaired[1].content == [{"type": "thinking", "thinking": "", "signature": "sig"}, "The answer"]

    def test_blank_text_block_is_dropped(self):
        message = AIMessage(content=[{"type": "text", "text": " "}, {"type": "text", "text": "ok"}])
        repaired = repair_tool_messages([message])
        assert repaired is not None
        assert repaired[0].content == [{"type": "text", "text": "ok"}]

    def test_the_stored_message_is_not_mutated(self):
        original = self._thinking_reply()
        repair_tool_messages([original])
        assert original.content[0] == ""

    def test_the_provider_payload_has_no_empty_text_block(self):
        pytest.importorskip("langchain_anthropic")
        from langchain_anthropic.chat_models import _format_messages

        repaired = repair_tool_messages([HumanMessage(content="q"), self._thinking_reply(), HumanMessage(content="q2")])
        assert repaired is not None
        _, payload = _format_messages(repaired, model="claude-haiku-5-5")
        blocks = [b for m in payload for b in (m["content"] if isinstance(m["content"], list) else [])]
        assert not [b for b in blocks if b["type"] == "text" and not b["text"]]

    def test_a_reply_that_is_only_blank_is_left_alone(self):
        assert repair_tool_messages([AIMessage(content=["", " "])]) is None

    def test_blank_parts_are_dropped_from_a_reply_that_only_carries_tool_calls(self):
        call = {"id": "x", "name": "fn", "args": {}}
        messages = [AIMessage(content=[""], tool_calls=[call]), ToolMessage(content="r", tool_call_id="x")]
        repaired = repair_tool_messages(messages)
        assert repaired is not None
        assert repaired[0].content == []
        assert [c["id"] for c in repaired[0].tool_calls] == ["x"]

    def test_a_tool_result_with_a_blank_part_next_to_real_content_is_repaired(self):
        call = {"id": "x", "name": "fn", "args": {}}
        result = ToolMessage(content=["", "result text"], tool_call_id="x")
        repaired = repair_tool_messages([AIMessage(content="", tool_calls=[call]), result])
        assert repaired is not None
        assert repaired[1].content == ["result text"]

    def test_clean_replies_need_no_repair(self):
        reply = AIMessage(content=[{"type": "thinking", "thinking": "t", "signature": "s"}, "The answer"])
        assert repair_tool_messages([reply]) is None


# ── provider contract: no blank text reaches any provider's payload ───────────────


def _anthropic_texts(messages: list) -> list[str]:
    pytest.importorskip("langchain_anthropic")
    from langchain_anthropic.chat_models import _format_messages

    _, payload = _format_messages(messages, model="claude-haiku-5-5")
    return [
        b["text"]
        for m in payload
        for b in (m["content"] if isinstance(m["content"], list) else [])
        if b["type"] == "text"
    ]


def _openai_texts(messages: list) -> list[str]:
    pytest.importorskip("langchain_openai")
    from langchain_openai.chat_models.base import _convert_message_to_dict

    texts: list[str] = []
    for message in messages:
        content = _convert_message_to_dict(message)["content"]
        for part in content if isinstance(content, list) else [content]:
            texts.append(part if isinstance(part, str) else part.get("text", "-"))
    return texts


def _gemini_texts(messages: list) -> list[str]:
    pytest.importorskip("langchain_google_genai")
    from langchain_google_genai import chat_models

    _, contents = chat_models._parse_chat_history(messages)
    return [p.text for c in contents for p in c.parts if p.text is not None]


def _bedrock_texts(messages: list) -> list[str]:
    pytest.importorskip("langchain_aws")
    from langchain_aws.chat_models.bedrock_converse import _messages_to_bedrock

    converted, _ = _messages_to_bedrock(messages)
    return [b["text"] for m in converted for b in m["content"] if "text" in b]


PROVIDER_TEXTS = {
    "anthropic": _anthropic_texts,
    "openai": _openai_texts,
    "gemini": _gemini_texts,
    "bedrock": _bedrock_texts,
}

#: Reply shapes a provider can hand back and a checkpoint will replay on the next turn.
BLANK_REPLY_SHAPES = {
    "blank_string_before_answer": ["", "The answer"],
    "blank_string_around_thinking": ["", {"type": "thinking", "thinking": "t", "signature": "s"}, "The answer", ""],
    "blank_text_block_before_answer": [{"type": "text", "text": ""}, {"type": "text", "text": "The answer"}],
    "whitespace_only_part": ["\n", "The answer"],
}


@pytest.mark.parametrize("provider", sorted(PROVIDER_TEXTS))
@pytest.mark.parametrize("shape", sorted(BLANK_REPLY_SHAPES))
def test_no_provider_payload_carries_a_blank_text_part(provider: str, shape: str):
    history = [HumanMessage(content="q"), AIMessage(content=BLANK_REPLY_SHAPES[shape]), HumanMessage(content="q2")]
    repaired = repair_tool_messages(history) or history
    texts = PROVIDER_TEXTS[provider](repaired)
    assert "The answer" in texts
    assert not [t for t in texts if not t.strip()]


# ── end to end: a later turn on a checkpointed thread ────────────────────────────


class _StrictProvider(BaseChatModel):
    """Stands in for a provider that rejects blank text parts, as Anthropic does with a 400.

    The first reply carries a blank part, the way a model that thinks first can return one.
    """

    seen: list = []

    @property
    def _llm_type(self) -> str:
        return "strict-provider"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        for message in messages:
            parts = message.content if isinstance(message.content, list) else [message.content]
            if any(
                (p if isinstance(p, str) else p.get("text", "-") if p.get("type") == "text" else "-").strip() == ""
                for p in parts
            ):
                raise ValueError("messages: text content blocks must be non-empty")
        self.seen.append(len(messages))
        content = ["", "first answer"] if len(self.seen) == 1 else "second answer"
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content=content))])


def _ask(agent, thread_id: str, text: str):
    return agent.invoke({"messages": [HumanMessage(content=text)]}, {"configurable": {"thread_id": thread_id}})


def test_a_second_turn_on_a_checkpointed_thread_survives_a_blank_part_in_the_first_reply():
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    agent = create_agent(
        _StrictProvider(seen=[]), tools=[], middleware=[ToolMessageRepairMiddleware()], checkpointer=InMemorySaver()
    )
    _ask(agent, "thread-1", "first question")
    result = _ask(agent, "thread-1", "follow-up")
    assert result["messages"][-1].content == "second answer"


def test_the_same_turn_fails_without_the_repair():
    from langchain.agents import create_agent
    from langgraph.checkpoint.memory import InMemorySaver

    agent = create_agent(_StrictProvider(seen=[]), tools=[], checkpointer=InMemorySaver())
    _ask(agent, "thread-1", "first question")
    with pytest.raises(ValueError, match="must be non-empty"):
        _ask(agent, "thread-1", "follow-up")


# ── thinking replay recovery ──────────────────────────────────────────────────

THINKING_ERROR = (
    "Error code: 400 - {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': "
    "'messages.5.content.1: `thinking` or `redacted_thinking` blocks in the latest assistant message cannot be "
    "modified. These blocks must remain as they were in the original response.'}}"
)


class _ProviderError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _thinking(sig: str, index: int) -> dict:
    return {"type": "thinking", "thinking": "", "signature": sig, "index": index}


def _tool_turn(call_id: str, *thinking: dict) -> AIMessage:
    """An AI message as streamed: its thinking blocks, then one tool_use (stream index 1 never lands)."""
    tool_use = {"type": "tool_use", "id": call_id, "name": "fn", "input": {}, "index": 4}
    return AIMessage(content=[*thinking, tool_use], tool_calls=[{"id": call_id, "name": "fn", "args": {}}])


def _loop_with_double_thinking() -> list:
    """Human turn, a turn that thought once, then a turn that thought twice (the shape that fails on replay)."""
    return [
        HumanMessage(content="q"),
        _tool_turn("a", _thinking("s1", 0)),
        ToolMessage(content="r", tool_call_id="a"),
        _tool_turn("b", _thinking("s2", 0), _thinking("s3", 2)),
        ToolMessage(content="r", tool_call_id="b"),
    ]


def _thinking_sigs(messages: list) -> list[list[str]]:
    return [
        [b["signature"] for b in m.content if b.get("type") == "thinking"]
        for m in messages
        if isinstance(m, AIMessage) and isinstance(m.content, list)
    ]


class TestThinkingReplayError:
    def test_matches_the_anthropic_400(self):
        assert is_thinking_replay_error(_ProviderError(THINKING_ERROR))

    def test_matches_without_a_status_code(self):
        assert is_thinking_replay_error(Exception(THINKING_ERROR))

    def test_ignores_other_400s(self):
        assert not is_thinking_replay_error(
            _ProviderError("messages.5.content.1: text content blocks must be non-empty")
        )

    def test_ignores_other_statuses(self):
        assert not is_thinking_replay_error(_ProviderError(THINKING_ERROR, status_code=529))


class TestThinkingReplayFallbacks:
    def test_first_rung_keeps_the_first_thinking_block_of_the_loop(self):
        label, messages = next(iter(thinking_replay_fallbacks(_loop_with_double_thinking())))
        assert label == "first_thinking_only"
        assert _thinking_sigs(messages) == [["s1"], ["s2"]]

    def test_second_rung_drops_all_thinking_but_keeps_tool_calls(self):
        label, messages = list(thinking_replay_fallbacks(_loop_with_double_thinking()))[1]
        assert label == "no_thinking"
        assert _thinking_sigs(messages) == [[], []]
        ais = [m for m in messages if isinstance(m, AIMessage)]
        assert [m.tool_calls[0]["id"] for m in ais] == ["a", "b"]
        assert all(any(b["type"] == "tool_use" for b in m.content) for m in ais)

    def test_turns_before_the_last_human_message_are_untouched(self):
        old = _tool_turn("old", _thinking("o1", 0), _thinking("o2", 2))
        loop = [
            HumanMessage(content="first"),
            old,
            ToolMessage(content="r", tool_call_id="old"),
            *_loop_with_double_thinking(),
        ]
        _, messages = next(iter(thinking_replay_fallbacks(loop)))
        assert messages[1] is old

    def test_does_not_mutate_the_input(self):
        loop = _loop_with_double_thinking()
        list(thinking_replay_fallbacks(loop))
        assert _thinking_sigs(loop) == [["s1"], ["s2", "s3"]]

    def test_single_thinking_loop_only_offers_the_no_thinking_rung(self):
        loop = _loop_with_double_thinking()[:3]
        assert [label for label, _ in thinking_replay_fallbacks(loop)] == ["no_thinking"]

    def test_nothing_to_degrade_yields_nothing(self):
        loop = [HumanMessage(content="q"), AIMessage(content="plain")]
        assert list(thinking_replay_fallbacks(loop)) == []


class _Request:
    def __init__(self, messages):
        self.messages = messages

    def override(self, **kw):
        return _Request(kw["messages"])


class TestThinkingReplayRecovery:
    @staticmethod
    def _handler(accepts):
        """Fake provider: raises the thinking 400 unless *accepts(messages)*; records what it was sent."""
        calls: list[list] = []

        def handler(req):
            calls.append(req.messages)
            if not accepts(req.messages):
                raise _ProviderError(THINKING_ERROR)
            return "ok"

        return handler, calls

    @staticmethod
    def _no_double_thinking(messages):
        return all(len(sigs) <= 1 for sigs in _thinking_sigs(messages))

    def test_first_rung_is_enough(self):
        handler, calls = self._handler(self._no_double_thinking)
        result = ToolMessageRepairMiddleware().wrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert result == "ok"
        assert len(calls) == 2
        assert _thinking_sigs(calls[1]) == [["s1"], ["s2"]]

    def test_falls_through_to_no_thinking(self):
        handler, calls = self._handler(lambda m: all(not sigs for sigs in _thinking_sigs(m)))
        result = ToolMessageRepairMiddleware().wrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert result == "ok"
        assert len(calls) == 3

    def test_raises_the_original_error_when_no_rung_is_accepted(self):
        handler, calls = self._handler(lambda m: False)
        with pytest.raises(_ProviderError, match="cannot be modified"):
            ToolMessageRepairMiddleware().wrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert len(calls) == 3

    def test_unrelated_errors_are_not_retried(self):
        calls = []

        def handler(req):
            calls.append(req)
            raise _ProviderError("overloaded", status_code=529)

        with pytest.raises(_ProviderError, match="overloaded"):
            ToolMessageRepairMiddleware().wrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert len(calls) == 1

    def test_a_different_error_on_a_retry_is_raised(self):
        calls = []

        def handler(req):
            calls.append(req)
            raise _ProviderError(THINKING_ERROR) if len(calls) == 1 else _ProviderError("overloaded", 529)

        with pytest.raises(_ProviderError, match="overloaded"):
            ToolMessageRepairMiddleware().wrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert len(calls) == 2

    def test_healthy_history_is_passed_through_once(self):
        handler, calls = self._handler(lambda m: True)
        history = [
            HumanMessage(content="q"),
            _tool_turn("a", _thinking("s1", 0)),
            ToolMessage(content="r", tool_call_id="a"),
        ]
        ToolMessageRepairMiddleware().wrap_model_call(_Request(history), handler)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_async_recovers_with_the_first_rung(self):
        calls: list[list] = []

        async def handler(req):
            calls.append(req.messages)
            if not self._no_double_thinking(req.messages):
                raise _ProviderError(THINKING_ERROR)
            return "ok"

        result = await ToolMessageRepairMiddleware().awrap_model_call(_Request(_loop_with_double_thinking()), handler)
        assert result == "ok"
        assert len(calls) == 2

    @pytest.mark.asyncio
    async def test_async_raises_the_original_error_when_no_rung_is_accepted(self):
        async def handler(req):
            raise _ProviderError(THINKING_ERROR)

        with pytest.raises(_ProviderError, match="cannot be modified"):
            await ToolMessageRepairMiddleware().awrap_model_call(_Request(_loop_with_double_thinking()), handler)
