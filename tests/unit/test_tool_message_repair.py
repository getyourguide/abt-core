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
    repair_tool_messages,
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
