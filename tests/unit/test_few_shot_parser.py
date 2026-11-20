"""Tests for few-shot YAML -> LangChain message parsing."""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from abt.runtime.few_shot_parser import parse_agent_few_shots, parse_few_shot_yaml_block


def test_parse_minimal_human_only():
    raw = """
- human: Hello
"""
    msgs = parse_few_shot_yaml_block(raw)
    assert len(msgs) == 1
    assert isinstance(msgs[0], HumanMessage)
    assert msgs[0].content == "Hello"


def test_shorthand_human_tool_agent():
    raw = """
- human: Hello
- tool:
    name: foo
    args:
      x: 1
    result: '{"ok": true}'
- agent: done
"""
    msgs = parse_few_shot_yaml_block(raw)
    assert len(msgs) == 4
    assert isinstance(msgs[0], HumanMessage)
    assert msgs[0].content == "Hello"
    assert isinstance(msgs[1], AIMessage)
    assert msgs[1].tool_calls[0]["name"] == "foo"
    assert isinstance(msgs[2], ToolMessage)
    assert msgs[2].tool_call_id == msgs[1].tool_calls[0]["id"]
    assert isinstance(msgs[3], AIMessage)
    assert msgs[3].content == "done"
    assert not msgs[3].tool_calls


def test_shorthand_tool_parallel_and_omits_empty_args():
    raw = """
- tool:
  - name: a
    result: "1"
  - name: b
    result: "2"
"""
    msgs = parse_few_shot_yaml_block(raw)
    assert len(msgs) == 3
    assert msgs[0].tool_calls[0]["args"] == {}
    assert msgs[0].tool_calls[1]["args"] == {}


def test_auto_tool_call_ids():
    raw = """
- human: hi
- tool:
    name: foo
    args:
      x: 1
    result: '{"ok": true}'
- agent: done
"""
    msgs = parse_few_shot_yaml_block(raw)
    assert len(msgs) == 4
    ai0 = msgs[1]
    assert isinstance(ai0, AIMessage)
    assert ai0.tool_calls[0]["id"] == "fs_tc_1"
    assert ai0.tool_calls[0]["type"] == "tool_call"
    tm = msgs[2]
    assert isinstance(tm, ToolMessage)
    assert tm.tool_call_id == "fs_tc_1"


def test_parallel_tool_calls_match_tools_in_order():
    raw = """
- tool:
  - name: a
    args: {}
    result: "1"
  - name: b
    args: {}
    result: "2"
"""
    msgs = parse_few_shot_yaml_block(raw)
    assert msgs[0].tool_calls[0]["id"] == "fs_tc_1"
    assert msgs[0].tool_calls[1]["id"] == "fs_tc_2"
    assert msgs[1].tool_call_id == "fs_tc_1"
    assert msgs[2].tool_call_id == "fs_tc_2"


def test_parse_agent_few_shots_concatenates_blocks():
    b1 = "- human: a\n"
    b2 = "- human: b\n"
    out = parse_agent_few_shots([b1, b2])
    assert len(out) == 2
    assert out[0].content == "a"
    assert out[1].content == "b"


def test_parse_agent_few_shots_rejects_non_string():
    with pytest.raises(TypeError, match="must be a string"):
        parse_agent_few_shots([123])  # type: ignore[arg-type]


def test_tool_without_result_raises():
    raw = """
- tool:
    name: x
    args: {}
"""
    with pytest.raises(ValueError, match="missing result"):
        parse_few_shot_yaml_block(raw)
