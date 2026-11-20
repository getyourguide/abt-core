"""Tests for LangGraph v2 stream chunk handling."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import orjson
import pytest
from pydantic import BaseModel

from abt.infra.llm.constants import ABT_RUN_WARNING_BUDGET, ABT_RUN_WARNING_KEY
from abt.infra.stream_adapter import (
    FootnoteConfig,
    StreamRunState,
    _extract_skill_name,
    apply_stream_chunk,
    chunk_namespace_is_middleware,
    chunk_namespace_is_subagent,
    emit_final_structured_to_sink,
    extract_text,
    finalize_stream_text,
    flush_pending_subagent_credits,
    stream_footnote,
    structured_response_to_stream_text,
    tool_call_name_and_args,
)


def test_stream_footnote_agents_tools_and_tokens():
    assert "Agents called: sub-a · sub-b" in stream_footnote([], ["sub-a", "sub-b"], [], 0, 0)
    assert "Tools used: a · b" in stream_footnote(["a", "b"], [], [], 0, 0)
    assert "Agents called: x" in stream_footnote(["t"], ["x"], [], 0, 0)
    assert "Tools used: t" in stream_footnote(["t"], ["x"], [], 0, 0)
    assert "Tokens used: 10 in · 20 out" in stream_footnote([], [], [], 10, 20)
    assert "Skills used: caveman" in stream_footnote([], [], ["caveman"], 0, 0)
    assert "Skills used: a · b" in stream_footnote([], [], ["a", "b"], 0, 0)


def test_extract_text():
    assert extract_text("plain") == "plain"
    assert extract_text([{"type": "text", "text": "x"}]) == "x"
    assert extract_text([{"type": "image", "url": "u"}]) == ""


def test_extract_text_drops_reasoning_blocks_and_honours_sep():
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "s"},
        {"type": "reasoning_content", "reasoning_content": {"text": "r"}},
        {"type": "text", "text": "a"},
        "b",
        {"type": "text", "text": "c"},
    ]
    assert extract_text(blocks) == "abc"
    assert extract_text(blocks, sep="\n") == "a\nb\nc"


def test_extract_text_tolerates_malformed_text_blocks():
    assert extract_text([{"type": "text", "text": None}, {"type": "text", "text": 5}, {"type": "text"}]) == ""
    assert extract_text([{"text": "untyped"}, {"type": "image", "text": "no"}]) == "untyped"


def test_tool_call_name_and_args():
    assert tool_call_name_and_args({"name": "t", "args": {"k": 1}}) == ("t", {"k": 1})
    tc = SimpleNamespace(name="n", args={"a": 2})
    assert tool_call_name_and_args(tc) == ("n", {"a": 2})


def test_chunk_namespace_is_subagent():
    assert chunk_namespace_is_subagent(("tools:sub",)) is True
    assert chunk_namespace_is_subagent(("other",)) is False
    assert chunk_namespace_is_subagent(()) is False


class _FakeSink:
    def __init__(self) -> None:
        self.tokens: list[str] = []
        self.progress: list[str] = []

    def tick(self) -> None:
        pass

    def append_supervisor_token(self, text: str) -> None:
        self.tokens.append(text)

    def append_progress_markdown(self, markdown: str) -> None:
        self.progress.append(markdown)

    def append_markdown(self, text: str, **kwargs: object) -> None:
        del kwargs
        self.tokens.append(text)

    def stop_stream(self, markdown_text: str | None = None) -> None:
        del markdown_text

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        del name, index, total

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        del name, elapsed_s, input_tokens, output_tokens, ok, error


def test_apply_stream_chunk_supervisor_text():
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="Hello", tool_call_chunks=None)
    chunk = {"type": "messages", "data": (token, {}), "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.had_text
    assert state.text_parts == ["Hello"]
    assert sink.tokens == ["Hello"]


def test_apply_stream_chunk_skips_subagent_text():
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="Hidden", tool_call_chunks=None)
    chunk = {"type": "messages", "data": (token, {}), "ns": ("tools:github-investigator",)}
    apply_stream_chunk(chunk, state, sink)
    assert not state.had_text
    assert sink.tokens == []


def test_apply_stream_chunk_custom_status():
    state = StreamRunState()
    sink = _FakeSink()
    chunk = {"type": "custom", "data": {"status": "working"}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert "\n_working_\n" in sink.progress[0]


def test_extract_text_non_str_non_list_returns_empty() -> None:
    assert extract_text(42) == ""
    assert extract_text(None) == ""


def test_extract_text_dict_serializes_to_json() -> None:
    assert extract_text({"message": "a", "score": 1.0}) == '{"message":"a","score":1.0}'


def test_extract_text_dict_non_jsonable_returns_empty() -> None:
    assert extract_text({"x": object()}) == ""


def test_structured_response_to_stream_text_plain_str() -> None:
    assert structured_response_to_stream_text("ok") == "ok"


def test_structured_response_to_stream_text_int_json() -> None:
    assert structured_response_to_stream_text(7) == "7"


def test_structured_response_to_stream_text_dict_non_serializable_keys_falls_back_str() -> None:
    d = {1: "x"}
    assert structured_response_to_stream_text(d) == str(d)


def test_structured_response_to_stream_text_typeerror_falls_back_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_a: object, **_kw: object) -> str:
        raise TypeError("not serializable")

    monkeypatch.setattr("abt.infra.stream_adapter.orjson.dumps", _boom)
    assert structured_response_to_stream_text(True) == "True"


def test_structured_response_to_stream_text_pydantic() -> None:
    class _M(BaseModel):
        message: str
        score: float

    s = structured_response_to_stream_text(_M(message="x", score=2.0))
    assert '"message":"x"' in s.replace(" ", "")
    assert '"score":2.0' in s


def test_apply_stream_chunk_updates_structured_response_emits_text() -> None:
    """Mirrors LangChain agent graph ``updates`` when ``response_format`` is set."""
    state = StreamRunState()
    state.output_schema_tool_name = "_Out"
    sink = _FakeSink()

    class _Out(BaseModel):
        message: str
        score: float

    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": _Out(message="hi", score=4.0)}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    assert state.had_text
    assert state.structured_text
    assert len(state.text_parts) == 0
    assert '"message":"hi"' in state.structured_text.replace(" ", "")
    assert '"score":4.0' in state.structured_text
    emit_final_structured_to_sink(sink, state)
    # The sink gets an indented rendering for terminal display; state.structured_text
    # (used for contract validation) stays compact.
    assert len(sink.tokens) == 1
    assert sink.tokens[0] != state.structured_text
    assert orjson.loads(sink.tokens[0]) == orjson.loads(state.structured_text)


def test_apply_stream_chunk_updates_structured_response_skipped_for_subagent_ns() -> None:
    state = StreamRunState()
    sink = _FakeSink()

    class _Out(BaseModel):
        message: str

    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": _Out(message="hidden")}},
        "ns": ("tools:sub",),
    }
    apply_stream_chunk(chunk, state, sink)
    assert not state.had_text
    assert sink.tokens == []


def test_apply_stream_chunk_ignores_structured_response_without_output_schema() -> None:
    """Regression for GH-211: a rubric grader's ``GraderResponse`` must not clobber a
    no-output_schema agent's real answer just because it landed in the same non-``tools:``
    namespace ``updates`` chunk.
    """
    state = StreamRunState()  # no output_schema declared for this run
    sink = _FakeSink()

    class _GraderResponse(BaseModel):
        result: str
        explanation: str
        criteria: list

    token = SimpleNamespace(type="ai", content="Root cause found: X because Y.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)

    chunk = {
        "type": "updates",
        "data": {
            "after_agent:rubric": {
                "messages": [],
                "structured_response": _GraderResponse(result="satisfied", explanation="ok", criteria=[]),
            }
        },
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)

    assert state.structured_text == ""
    assert state.text_parts == ["Root cause found: X because Y."]
    assert finalize_stream_text(state)[0] == "Root cause found: X because Y."


def test_apply_stream_chunk_ignores_rubric_grader_when_agent_has_output_schema() -> None:
    """Regression for GH-211 (Copilot follow-up): even when the run *does* declare an
    ``output_schema``, a rubric grader's ``GraderResponse`` arriving on its own
    ``<Middleware>.after_agent`` node must not overwrite the real ``model`` node's
    ``structured_response``.
    """
    state = StreamRunState()
    state.output_schema_tool_name = "_Out"
    sink = _FakeSink()

    class _Out(BaseModel):
        message: str

    class _GraderResponse(BaseModel):
        result: str
        explanation: str
        criteria: list

    real_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": _Out(message="real-answer")}},
        "ns": (),
    }
    apply_stream_chunk(real_chunk, state, sink)
    assert '"message":"real-answer"' in state.structured_text

    grader_chunk = {
        "type": "updates",
        "data": {
            "RubricMiddleware.after_agent": {
                "messages": [],
                "structured_response": _GraderResponse(result="satisfied", explanation="ok", criteria=[]),
            }
        },
        "ns": (),
    }
    apply_stream_chunk(grader_chunk, state, sink)

    assert '"message":"real-answer"' in state.structured_text
    assert "satisfied" not in state.structured_text


_GRADER_NS = ("RubricMiddleware.after_agent:00000000-0000-0000-0000-000000000007",)


def _grader_tool_call_chunk() -> dict:
    """What the rubric grader's inner ``create_agent`` streams: its own ``model`` node, whose
    ``GraderResponse`` tool call (``ToolStrategy``) is followed by the tool's result."""
    grader_msg = SimpleNamespace(type="ai", content="", tool_calls=[{"name": "GraderResponse", "args": {}, "id": "g1"}])
    return {
        "type": "updates",
        "data": {
            "model": {"messages": [grader_msg, SimpleNamespace(type="tool", content="ok", name="GraderResponse")]}
        },
        "ns": _GRADER_NS,
    }


def test_apply_stream_chunk_rubric_grader_tool_call_keeps_answer_text() -> None:
    """The grader's ``GraderResponse`` tool call lands in the same ``model`` node name as the
    run's own, under a ``<Middleware>.after_agent:<id>`` namespace. It is not a tool-calling
    turn of the run, so it must not clear the answer streamed just before it (else the run
    ends as "Empty response" although the agent answered).
    """
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="The final answer.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)

    apply_stream_chunk(_grader_tool_call_chunk(), state, sink)

    assert state.had_text
    assert finalize_stream_text(state)[0] == "The final answer."


def test_apply_stream_chunk_rubric_grader_text_is_not_answer_text() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="grader reasoning", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": _GRADER_NS}, state, sink)
    assert not state.had_text
    assert sink.tokens == []


def test_apply_stream_chunk_rubric_revision_prompt_is_not_answer_text() -> None:
    """The rubric's revision request is a ``HumanMessage`` the middleware injects; streamed
    back, it must not be glued onto the agent's answer."""
    state = StreamRunState()
    sink = _FakeSink()
    revision = SimpleNamespace(type="human", content="Address every failing criterion.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (revision, {}), "ns": ()}, state, sink)
    answer = SimpleNamespace(type="AIMessageChunk", content="The revised answer.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (answer, {}), "ns": ()}, state, sink)
    assert finalize_stream_text(state)[0] == "The revised answer."
    assert sink.tokens == ["The revised answer."]


def test_apply_stream_chunk_rubric_revision_drops_the_rejected_draft() -> None:
    """When the grader asks for a revision the first draft is superseded: the run's text is
    the revised answer only, not draft + revision glued together."""
    state = StreamRunState()
    sink = _FakeSink()
    draft = SimpleNamespace(type="AIMessageChunk", content="First draft.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (draft, {}), "ns": ()}, state, sink)
    revision = SimpleNamespace(type="human", content="Address every failing criterion.")
    update = {
        "type": "updates",
        "data": {"RubricMiddleware.after_agent": {"messages": [revision], "jump_to": "model"}},
        "ns": (),
    }
    apply_stream_chunk(update, state, sink)
    assert not state.had_text
    revised = SimpleNamespace(type="AIMessageChunk", content="Revised answer.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (revised, {}), "ns": ()}, state, sink)
    assert finalize_stream_text(state)[0] == "Revised answer."


@pytest.mark.parametrize(
    ("ns", "expected"),
    [
        ((), False),
        (None, False),
        (("tools:abc",), False),
        (("RubricMiddleware.after_agent:abc",), True),
        (("_BoundedRubricMiddleware.after_agent:abc",), True),
        (("SomeMiddleware.before_model:abc",), True),
        (("tools:abc", "RubricMiddleware.after_agent:def"), True),
        (("model:abc",), False),
        (("my_workflow_node",), False),
    ],
)
def test_chunk_namespace_is_middleware(ns: object, expected: bool) -> None:
    assert chunk_namespace_is_middleware(ns) is expected


def test_apply_stream_chunk_rubric_revision_drops_the_rejected_structured_draft() -> None:
    """With an ``output_schema`` the draft lives in the structured caches too. A revision that
    stops (timeout, recursion limit) before a replacement arrives must not fall back to it."""
    state = StreamRunState()
    state.output_schema_tool_name = "_Out"
    sink = _FakeSink()

    class _Out(BaseModel):
        message: str

    draft = {"type": "updates", "data": {"model": {"messages": [], "structured_response": _Out(message="draft")}}}
    apply_stream_chunk({**draft, "ns": ()}, state, sink)
    tool_call = SimpleNamespace(
        type="ai", content="", tool_calls=[{"name": "_Out", "args": {"message": "draft"}, "id": "o1"}]
    )
    apply_stream_chunk({"type": "updates", "data": {"model": {"messages": [tool_call]}}, "ns": ()}, state, sink)
    assert state.structured_text and state.schema_tool_call_text

    revision = SimpleNamespace(type="human", content="Address every failing criterion.")
    update = {
        "type": "updates",
        "data": {"RubricMiddleware.after_agent": {"messages": [revision], "jump_to": "model"}},
        "ns": (),
    }
    apply_stream_chunk(update, state, sink)

    assert not state.had_text
    assert finalize_stream_text(state) == ("", "")
    emit_final_structured_to_sink(sink, state)
    assert sink.tokens == [], "the rejected draft must never reach the terminal"

    # the revised answer is emitted even when it is byte-identical to the rejected one
    apply_stream_chunk({**draft, "ns": ()}, state, sink)
    assert '"message":"draft"' in state.structured_text
    emit_final_structured_to_sink(sink, state)
    assert sink.tokens


def test_apply_stream_chunk_own_tool_call_still_clears_narration() -> None:
    """Counterpart: the run's own tool-calling turn still drops its narration."""
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="Let me check.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)
    own = SimpleNamespace(type="ai", content="", tool_calls=[{"name": "search", "args": {}, "id": "c1"}])
    apply_stream_chunk({"type": "updates", "data": {"model": {"messages": [own]}}, "ns": ()}, state, sink)
    assert not state.had_text
    assert state.text_parts == []


def test_apply_stream_chunk_ignores_subagent_middleware_warning() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(
        type="ai",
        content="",
        tool_call_chunks=None,
        additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET},
    )
    chunk = {"type": "messages", "data": (token, {}), "ns": ("tools:sub",)}
    apply_stream_chunk(chunk, state, sink)
    assert state.middleware_warning == ""


def test_apply_stream_chunk_supervisor_middleware_warning() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(
        type="ai",
        content="wrap",
        tool_call_chunks=None,
        additional_kwargs={ABT_RUN_WARNING_KEY: ABT_RUN_WARNING_BUDGET},
    )
    chunk = {"type": "messages", "data": (token, {}), "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.middleware_warning == ABT_RUN_WARNING_BUDGET


def test_flush_pending_subagent_credits_on_timeout_path() -> None:
    state = StreamRunState()
    state._subagent_credits = {"total": 0}
    state._pending_task_totals["tc-1"] = 100
    state.total_in = 250
    state.total_out = 50
    flush_pending_subagent_credits(state)
    assert state._subagent_credits["total"] == 200
    assert state._pending_task_totals == {}


def test_apply_stream_chunk_task_return_credits_subagent_tokens() -> None:
    state = StreamRunState()
    state._subagent_credits = {"total": 0}
    sink = _FakeSink()
    tc = SimpleNamespace(name="task", args={"subagent_type": "worker"}, id="tc-1")
    dispatch = {
        "type": "updates",
        "data": {"model_request": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(dispatch, state, sink)
    state.total_in = 80
    state.total_out = 20
    tool_msg = SimpleNamespace(name="task", tool_call_id="tc-1")
    complete = {
        "type": "updates",
        "data": {"tools": {"messages": [tool_msg]}},
        "ns": (),
    }
    apply_stream_chunk(complete, state, sink)
    assert state._subagent_credits["total"] == 100


def test_apply_stream_chunk_messages_accumulates_usage() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    token = SimpleNamespace(
        type="ai",
        content="",
        tool_call_chunks=None,
        usage_metadata={"input_tokens": 100, "output_tokens": 50},
    )
    chunk = {"type": "messages", "data": (token, {}), "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.total_in == 100
    assert state.total_out == 50


def test_apply_stream_chunk_discards_pre_tool_call_narration() -> None:
    """Regression for GH-214: text streamed before a tool call (narration on a non-final
    turn, e.g. "Let me check the API first.") must not survive into the run's final text --
    it was getting concatenated with no separator onto the actual final turn's answer.
    """
    state = StreamRunState()
    sink = _FakeSink()

    # Turn 1: the model narrates, then calls a tool -- this turn is not the final answer.
    token = SimpleNamespace(type="ai", content="Let me check the API first.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)

    tc = SimpleNamespace(name="lookup", args={"query": "demo"})
    ai_msg = SimpleNamespace(tool_calls=[tc])
    apply_stream_chunk(
        {"type": "updates", "data": {"model": {"messages": [ai_msg]}}, "ns": ()},
        state,
        sink,
    )
    assert state.text_parts == []

    # Tool runs (result irrelevant here), then turn 2: the real, tool-call-free final answer.
    tool_msg = SimpleNamespace(name="lookup")
    apply_stream_chunk({"type": "updates", "data": {"tools": {"messages": [tool_msg]}}, "ns": ()}, state, sink)

    final_token = SimpleNamespace(type="ai", content="FINAL: done.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (final_token, {}), "ns": ()}, state, sink)
    final_ai_msg = SimpleNamespace(tool_calls=[])
    apply_stream_chunk(
        {"type": "updates", "data": {"model": {"messages": [final_ai_msg]}}, "ns": ()},
        state,
        sink,
    )

    full, _ = finalize_stream_text(state)
    assert full == "FINAL: done."
    # The live terminal/UX stream still shows everything as it happened -- only the
    # persisted/exposed final text is narrowed to the last, tool-call-free turn.
    assert sink.tokens == ["Let me check the API first.", "FINAL: done."]


def test_apply_stream_chunk_clearing_narration_resets_had_text() -> None:
    """Regression for a Copilot review follow-up on GH-214: ``had_text`` must not stay
    stale ``True`` once its backing ``text_parts`` are discarded -- callers
    (``head_execution.py``) use ``had_text`` to distinguish a real answer from an empty
    one when deciding the run's ``ok``/``error`` outcome, so it must track "is there
    currently any persisted output text", not "was any text ever streamed".
    """
    state = StreamRunState()
    sink = _FakeSink()

    token = SimpleNamespace(type="ai", content="Let me check the API first.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)
    assert state.had_text

    tc = SimpleNamespace(name="lookup", args={"query": "demo"})
    ai_msg = SimpleNamespace(tool_calls=[tc])
    apply_stream_chunk(
        {"type": "updates", "data": {"model": {"messages": [ai_msg]}}, "ns": ()},
        state,
        sink,
    )

    # The run stops here (e.g. a guardrail/budget warning) before any tool-call-free
    # turn ever streams real text -- had_text must reflect that there is nothing to show.
    assert state.text_parts == []
    assert not state.had_text
    assert finalize_stream_text(state)[0] == ""


def test_apply_stream_chunk_clearing_narration_preserves_had_text_for_structured_answer() -> None:
    """A tool call that resolves this run's own output-schema answer must not be
    mistaken for "no content" just because it also clears stale narration text.
    """
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()

    token = SimpleNamespace(type="ai", content="Let me think about this.", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)

    tc = SimpleNamespace(name="SmokeAnswer", args={"message": "structured", "score": 0.9})
    ai_msg = SimpleNamespace(tool_calls=[tc])
    apply_stream_chunk(
        {"type": "updates", "data": {"model": {"messages": [ai_msg]}}, "ns": ()},
        state,
        sink,
    )

    assert state.text_parts == []
    assert state.had_text
    assert finalize_stream_text(state)[0] == '{"message":"structured","score":0.9}'


def test_apply_stream_chunk_updates_tracks_tool_usage() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    tool_msg = SimpleNamespace(name="run_query")
    chunk = {
        "type": "updates",
        "data": {"tools": {"messages": [tool_msg]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    assert "run_query" in state.tools_seen
    assert "run_query" in state.seen_tool_names


def test_apply_stream_chunk_skips_invalid_tool_name_in_footnote(caplog: pytest.LogCaptureFixture) -> None:
    """A hallucinated tool name (leaked ``$FUNCTION_NAME`` template) never ran — don't list it."""
    caplog.set_level(logging.WARNING)
    state = StreamRunState()
    sink = _FakeSink()
    tool_msg = SimpleNamespace(
        name="$FUNCTION_NAME",
        status="error",
        content="Error: $FUNCTION_NAME is not a valid tool, try one of [file_read, search].",
    )
    chunk = {"type": "updates", "data": {"tools": {"messages": [tool_msg]}}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.tools_seen == []
    assert state.seen_tool_names == set()
    assert "does not exist: '$FUNCTION_NAME'" in caplog.text


def test_invalid_tool_name_marker_still_matches_langgraph_template() -> None:
    """Pin the marker to the upstream template it was read off — an upstream reword breaks the
    filter silently otherwise."""
    from langgraph.prebuilt.tool_node import INVALID_TOOL_NAME_ERROR_TEMPLATE

    from abt.infra.llm.constants import INVALID_TOOL_NAME_MARKER

    rendered = INVALID_TOOL_NAME_ERROR_TEMPLATE.format(requested_tool="x", available_tools="a, b")
    assert INVALID_TOOL_NAME_MARKER in rendered


def test_apply_stream_chunk_tracks_tool_whose_error_text_quotes_the_short_phrase() -> None:
    """A real tool reporting its own 'is not a valid tool' text still ran — keep it listed."""
    state = StreamRunState()
    sink = _FakeSink()
    tool_msg = SimpleNamespace(
        name="lint",
        status="error",
        content="ruff: 'pyflakes' is not a valid tool for this config",
    )
    chunk = {"type": "updates", "data": {"tools": {"messages": [tool_msg]}}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.tools_seen == ["lint"]


def test_apply_stream_chunk_tracks_tool_that_ran_and_failed() -> None:
    """A real tool that errored *was* used — it stays in the footnote."""
    state = StreamRunState()
    sink = _FakeSink()
    tool_msg = SimpleNamespace(
        name="file_read",
        status="error",
        content="Error: FileNotFoundError('missing.py')",
    )
    chunk = {"type": "updates", "data": {"tools": {"messages": [tool_msg]}}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.tools_seen == ["file_read"]


def test_apply_stream_chunk_updates_supervisor_task_call_emits_progress() -> None:
    """Supervisor `task` tool call should append progress and track subagent name."""
    state = StreamRunState()
    sink = _FakeSink()
    tc = SimpleNamespace(name="task", args={"subagent_type": "github-investigator"})
    ai_msg = SimpleNamespace(tool_calls=[tc])
    chunk = {
        "type": "updates",
        "data": {"model_request": {"messages": [ai_msg]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    assert "github-investigator" in state.agents_seen
    assert state.tools_seen == []
    assert any("Github" in p for p in sink.progress)


def test_apply_stream_chunk_background_subagent_start_is_credited_as_agent() -> None:
    """A `mode: async` delegation counts as an agent call, once, without a token-credit snapshot."""
    state = StreamRunState()
    sink = _FakeSink()
    calls = [
        SimpleNamespace(name="start_subagent_task", args={"subagent_type": "bg-worker"}, id="tc-1"),
        SimpleNamespace(name="start_subagent_task", args={"subagent_type": "bg-worker"}, id="tc-2"),
    ]
    chunk = {"type": "updates", "data": {"model_request": {"messages": [SimpleNamespace(tool_calls=calls)]}}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert state.agents_seen == ["bg-worker"]
    assert not state._pending_task_totals


@pytest.mark.parametrize("bad_name", [["bg-worker"], {"n": 1}, 7, None])
def test_apply_stream_chunk_background_subagent_start_ignores_non_string_name(bad_name: object) -> None:
    """Unvalidated model args must not abort the stream or leak a non-string into the footnote."""
    state = StreamRunState()
    tc = SimpleNamespace(name="start_subagent_task", args={"subagent_type": bad_name}, id="tc-1")
    chunk = {"type": "updates", "data": {"model_request": {"messages": [SimpleNamespace(tool_calls=[tc])]}}, "ns": ()}
    apply_stream_chunk(chunk, state, _FakeSink())
    assert state.agents_seen == []


def test_apply_stream_chunk_background_subagent_start_result_is_not_a_tool() -> None:
    """The start result is reported under Agents called; other background tools stay under Tools used."""
    state = StreamRunState()
    msgs = [SimpleNamespace(name=n, tool_call_id=f"tc-{n}") for n in ("start_subagent_task", "check_subagent_task")]
    chunk = {"type": "updates", "data": {"tools": {"messages": msgs}}, "ns": ()}
    apply_stream_chunk(chunk, state, _FakeSink())
    assert state.tools_seen == ["check_subagent_task"]


def test_apply_stream_chunk_task_tool_logs_debug_args(caplog: pytest.LogCaptureFixture) -> None:
    state = StreamRunState()
    sink = _FakeSink()
    tc = SimpleNamespace(
        name="task",
        args={"subagent_type": "researcher", "description": "Find all references to logging."},
    )
    ai_msg = SimpleNamespace(tool_calls=[tc])
    chunk = {
        "type": "updates",
        "data": {"model_request": {"messages": [ai_msg]}},
        "ns": (),
    }
    with caplog.at_level(logging.DEBUG, logger="abt.infra.debug_log"):
        apply_stream_chunk(chunk, state, sink)
    assert "[STREAM] task_tool" in caplog.text
    assert "researcher" in caplog.text
    assert "logging" in caplog.text


def test_apply_stream_chunk_custom_ignores_blank_status() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    chunk = {"type": "custom", "data": {"status": "  "}, "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert sink.progress == []


def test_apply_stream_chunk_custom_no_data_key() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    chunk = {"type": "custom", "ns": ()}
    apply_stream_chunk(chunk, state, sink)
    assert sink.progress == []


def test_apply_stream_chunk_missing_type_noop() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    apply_stream_chunk({"ns": ()}, state, sink)
    assert not state.had_text
    assert sink.tokens == []


def test_apply_stream_chunk_unknown_stream_type_noop() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    apply_stream_chunk({"type": "future_chunk_kind", "ns": ()}, state, sink)
    assert sink.tokens == []


def test_apply_stream_chunk_messages_bad_data_shape_noop() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    apply_stream_chunk({"type": "messages", "data": "not-a-tuple", "ns": ()}, state, sink)
    assert not state.had_text


def test_apply_stream_chunk_updates_non_dict_data_noop() -> None:
    state = StreamRunState()
    sink = _FakeSink()
    apply_stream_chunk({"type": "updates", "data": [], "ns": ()}, state, sink)
    assert state.tools_seen == []


def test_finalize_stream_text_prefers_structured_over_markdown() -> None:
    state = StreamRunState()
    state.text_parts = ["## Summary\nDo not make further task calls…"]
    state.structured_text = '{"message":"ok","score":1.0}'
    full, fallback = finalize_stream_text(state)
    assert full == '{"message":"ok","score":1.0}'
    assert fallback == ""


def test_finalize_stream_text_prefers_schema_tool_call_over_markdown() -> None:
    state = StreamRunState()
    state.text_parts = ["## Slack markdown synthesis"]
    state.schema_tool_call_text = '{"message":"from tool","score":0.5}'
    full, fallback = finalize_stream_text(state)
    assert full == '{"message":"from tool","score":0.5}'
    assert fallback == "## Slack markdown synthesis"


def test_apply_stream_chunk_captures_output_schema_tool_call() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    token = SimpleNamespace(type="ai", content="Narrating in markdown…", tool_call_chunks=None)
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, sink)
    tc = SimpleNamespace(name="SmokeAnswer", args={"message": "structured", "score": 0.9})
    ai_msg = SimpleNamespace(tool_calls=[tc])
    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [ai_msg]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    full, _ = finalize_stream_text(state)
    # The narration text was streamed before the tool call, but the tool call means this turn
    # isn't final -- it's discarded from text_parts (GH-214), same as for any other tool call.
    # ``schema_tool_call_text`` (asserted via ``full`` below) is what actually carries the answer.
    assert state.text_parts == []
    assert full == '{"message":"structured","score":0.9}'
    emit_final_structured_to_sink(sink, state)
    assert orjson.loads(sink.tokens[-1]) == {"message": "structured", "score": 0.9}


def test_apply_stream_chunk_structured_response_and_tool_call_deduplicates_sink() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    payload = {"message": "same", "score": 1.0}
    tc = SimpleNamespace(name="SmokeAnswer", args=payload)
    sr_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": payload}},
        "ns": (),
    }
    tc_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(sr_chunk, state, sink)
    apply_stream_chunk(tc_chunk, state, sink)
    emit_final_structured_to_sink(sink, state)
    assert len(sink.tokens) == 1
    assert orjson.loads(finalize_stream_text(state)[0]) == orjson.loads(sink.tokens[0])


def test_apply_stream_chunk_structured_response_and_tool_call_deduplicates_equivalent_json() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    tc = SimpleNamespace(
        name="SmokeAnswer",
        args={"score": 1.0, "message": "same"},
    )
    sr_chunk = {
        "type": "updates",
        "data": {
            "model": {
                "messages": [],
                "structured_response": {"message": "same", "score": 1.0},
            }
        },
        "ns": (),
    }
    tc_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(sr_chunk, state, sink)
    apply_stream_chunk(tc_chunk, state, sink)
    emit_final_structured_to_sink(sink, state)
    assert len(sink.tokens) == 1


def test_apply_stream_chunk_does_not_capture_unrelated_tool_as_schema() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    tc = SimpleNamespace(name="git_exec", args={"command": "git log"})
    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    assert state.schema_tool_call_text == ""
    assert sink.tokens == []


def test_apply_stream_chunk_schema_tool_call_appends_to_sink_when_tool_only() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    tc = SimpleNamespace(name="SmokeAnswer", args={"message": "tool_only", "score": 0.5})
    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    emit_final_structured_to_sink(sink, state)
    # The sink gets an indented rendering for terminal display; the state used for
    # contract validation (finalize_stream_text) stays compact.
    assert len(sink.tokens) == 1
    assert orjson.loads(sink.tokens[0]) == {"message": "tool_only", "score": 0.5}
    assert finalize_stream_text(state)[0] == '{"message":"tool_only","score":0.5}'


# ---------------------------------------------------------------------------
# Skill name extraction
# ---------------------------------------------------------------------------


class TestExtractSkillName:
    def test_read_skill_vanilla(self):
        assert _extract_skill_name("read_skill", {"skill_slug": "caveman"}) == "caveman"

    def test_read_skill_empty_slug(self):
        assert _extract_skill_name("read_skill", {"skill_slug": ""}) is None

    def test_read_skill_no_arg(self):
        assert _extract_skill_name("read_skill", {}) is None

    def test_read_file_skill_path(self):
        assert (
            _extract_skill_name("read_file", {"path": "/.remote/github/org--repo--caveman--main/SKILL.md"})
            == "org--repo--caveman--main"
        )

    def test_read_file_local_skill_path(self):
        assert _extract_skill_name("read_file", {"path": "/.agents/skills/investigate-mc/SKILL.md"}) == "investigate-mc"

    def test_read_file_with_deepagents_file_path_arg(self):
        args = {"file_path": "/.agents/skills/investigate-mc/SKILL.md"}
        assert _extract_skill_name("read_file", args) == "investigate-mc"

    def test_read_file_under_default_abt_skills_root(self):
        assert _extract_skill_name("read_file", {"file_path": "/.abt/skills/triage/SKILL.md"}) == "triage"

    def test_file_path_wins_over_path(self):
        args = {"file_path": "/.agents/skills/real/SKILL.md", "path": "/.agents/skills/other/SKILL.md"}
        assert _extract_skill_name("read_file", args) == "real"

    def test_empty_file_path_falls_back_to_path(self):
        args = {"file_path": "", "path": "/.agents/skills/legacy/SKILL.md"}
        assert _extract_skill_name("read_file", args) == "legacy"

    @pytest.mark.parametrize("args", [{}, {"file_path": None}, {"file_path": 7}])
    def test_missing_or_non_string_path_is_not_a_skill(self, args):
        assert _extract_skill_name("read_file", args) is None

    def test_file_path_outside_skill_roots_is_not_a_skill(self):
        assert _extract_skill_name("read_file", {"file_path": "/workspace/repos/foo/SKILL.md"}) is None

    def test_read_file_non_skill_path(self):
        assert _extract_skill_name("read_file", {"path": "/workspace/context/local/readme.md"}) is None

    def test_read_file_workspace_skill_md_rejected(self):
        assert _extract_skill_name("read_file", {"path": "/workspace/repos/foo/SKILL.md"}) is None

    def test_read_file_skill_md_not_basename_rejected(self):
        assert _extract_skill_name("read_file", {"path": "/.agents/skills/foo/SKILL.md.bak"}) is None

    def test_unrelated_tool(self):
        assert _extract_skill_name("run_query", {"sql": "SELECT 1"}) is None


def test_apply_stream_chunk_tracks_skills():
    state = StreamRunState()
    sink = _FakeSink()
    tc = {"name": "read_skill", "args": {"skill_slug": "my-skill"}, "id": "tc1"}
    msg = SimpleNamespace(tool_calls=[tc], content="")
    chunk = {
        "type": "updates",
        "data": {"model_request": {"messages": [msg]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    assert "my-skill" in state.skills_seen
    assert "my-skill" in state.seen_skill_names


def test_apply_stream_chunk_deduplicates_skills():
    state = StreamRunState()
    sink = _FakeSink()
    tc = {"name": "read_skill", "args": {"skill_slug": "x"}, "id": "tc1"}
    msg = SimpleNamespace(tool_calls=[tc], content="")
    chunk = {
        "type": "updates",
        "data": {"model_request": {"messages": [msg]}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    apply_stream_chunk(chunk, state, sink)
    assert state.skills_seen == ["x"]


# ---------------------------------------------------------------------------
# FootnoteConfig
# ---------------------------------------------------------------------------


class TestFootnoteConfig:
    def test_default_all_enabled(self):
        cfg = FootnoteConfig()
        fn = stream_footnote(["t1"], ["a1"], ["s1"], 100, 50, config=cfg)
        assert "Agents called: a1" in fn
        assert "Skills used: s1" in fn
        assert "Tools used: t1" in fn
        assert "Tokens used:" in fn

    def test_disable_all_returns_empty(self):
        cfg = FootnoteConfig.model_validate({"agents": False, "skills": False, "tools": False, "tokens": False})
        fn = stream_footnote(["t"], ["a"], ["s"], 100, 50, config=cfg)
        assert fn == ""

    def test_max_items_truncates(self):
        cfg = FootnoteConfig.model_validate({"tools": {"max_items": 2}})
        fn = stream_footnote(["a", "b", "c", "d"], [], [], 0, 0, config=cfg)
        assert "Tools used: a · b, ..." in fn

    def test_max_items_no_truncation_when_within_limit(self):
        cfg = FootnoteConfig.model_validate({"tools": {"max_items": 5}})
        fn = stream_footnote(["a", "b"], [], [], 0, 0, config=cfg)
        assert "Tools used: a · b" in fn
        assert "..." not in fn

    def test_bool_shorthand_true(self):
        cfg = FootnoteConfig.model_validate({"tokens": True})
        assert cfg.tokens.enabled is True

    def test_disable_tokens(self):
        cfg = FootnoteConfig.model_validate({"tokens": False})
        fn = stream_footnote([], [], [], 1000, 500, config=cfg)
        assert fn == ""

    def test_agents_max_items(self):
        cfg = FootnoteConfig.model_validate({"agents": {"max_items": 1}})
        fn = stream_footnote([], ["agent-a", "agent-b", "agent-c"], [], 0, 0, config=cfg)
        assert "Agents called: agent-a, ..." in fn

    def test_max_items_zero_treated_as_unlimited(self):
        cfg = FootnoteConfig.model_validate({"tools": {"max_items": 0}})
        fn = stream_footnote(["a", "b", "c"], [], [], 0, 0, config=cfg)
        assert "Tools used: a · b · c" in fn
        assert "..." not in fn

    def test_max_items_negative_treated_as_unlimited(self):
        cfg = FootnoteConfig.model_validate({"tools": {"max_items": -1}})
        fn = stream_footnote(["a", "b"], [], [], 0, 0, config=cfg)
        assert "Tools used: a · b" in fn

    def test_none_config_uses_defaults(self):
        fn = stream_footnote(["t"], ["a"], ["s"], 100, 50, config=None)
        assert "Agents called: a" in fn
        assert "Tokens used:" in fn


def test_apply_stream_chunk_does_not_emit_raw_args_that_a_repair_corrected() -> None:
    """Regression pin: the parsed payload wins over the shape the model actually sent.

    `structured_output_arg_repair` fixes mis-packed args, so the raw tool-call args and the
    parsed `structured_response` now legitimately differ. Emitting both would put the leaked
    `<parameter>` framing the repair just removed straight back in front of the user — the one
    thing the repair exists to prevent. The raw text is still kept for the finalize fallback.
    """
    state = StreamRunState()
    state.output_schema_tool_name = "SmokeAnswer"
    sink = _FakeSink()
    mispacked = {"message": 'same</parameter>\n<parameter name="score">1.0'}
    tc = SimpleNamespace(name="SmokeAnswer", args=mispacked)
    sr_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": {"message": "same", "score": 1.0}}},
        "ns": (),
    }
    tc_chunk = {
        "type": "updates",
        "data": {"model": {"messages": [SimpleNamespace(tool_calls=[tc])]}},
        "ns": (),
    }
    apply_stream_chunk(sr_chunk, state, sink)
    apply_stream_chunk(tc_chunk, state, sink)
    emit_final_structured_to_sink(sink, state)
    assert len(sink.tokens) == 1
    assert orjson.loads(sink.tokens[0]) == {"message": "same", "score": 1.0}
    assert "</parameter>" not in sink.tokens[0]
    # Still recorded: finalize_stream_text needs it when no structured_response ever arrives.
    assert "</parameter>" in state.schema_tool_call_text


@pytest.mark.parametrize(
    "response_metadata",
    [{"stopReason": "max_tokens"}, {"stop_reason": "max_tokens"}, {"finish_reason": "length"}],
)
def test_apply_stream_chunk_flags_generation_stopped_at_output_limit(response_metadata):
    state = StreamRunState()
    token = SimpleNamespace(
        type="ai", content="cut off mid", tool_call_chunks=None, response_metadata=response_metadata
    )
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, _FakeSink())
    assert state.output_truncated


def test_apply_stream_chunk_normal_stop_is_not_flagged():
    state = StreamRunState()
    token = SimpleNamespace(
        type="ai", content="done", tool_call_chunks=None, response_metadata={"stopReason": "end_turn"}
    )
    apply_stream_chunk({"type": "messages", "data": (token, {}), "ns": ()}, state, _FakeSink())
    assert not state.output_truncated


def test_apply_stream_chunk_subagent_output_limit_is_not_flagged():
    state = StreamRunState()
    token = SimpleNamespace(
        type="ai", content="sub cut", tool_call_chunks=None, response_metadata={"stopReason": "max_tokens"}
    )
    chunk = {"type": "messages", "data": (token, {}), "ns": ("tools:github-investigator",)}
    apply_stream_chunk(chunk, state, _FakeSink())
    assert not state.output_truncated


def test_stream_outcome_prints_the_structured_answer_once() -> None:
    """The run's end is what puts the structured answer on the terminal."""
    from abt.core.components.stream_processor import _stream_outcome_from_state

    state = StreamRunState()
    state.structured_text = '{"message":"final"}'
    sink = _FakeSink()
    outcome = _stream_outcome_from_state(state, sink, recursion_limited=False, run_warning="")
    assert [orjson.loads(t) for t in sink.tokens] == [{"message": "final"}]
    assert outcome.full_text == '{"message":"final"}'
