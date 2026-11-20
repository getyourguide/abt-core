"""Unit tests for standalone orchestration subcomponents."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.contracts.types import RunGuardrailSummary, RunResult
from abt.core.components.artifact_writer import (
    dag_summary_rows,
    run_result_to_jsonable,
    should_write_conversation_artifacts,
)
from abt.core.components.dependency_executor import (
    _dep_output_text,
    _sanitize_structured_value,
    _upstream_block_for_result,
    xml_escape_body,
    xml_escape_text,
)
from abt.core.components.run_logger import RunFileLoggerState, attach_abt_file_logger, detach_abt_file_logger
from abt.core.components.workspace_manager import build_output_sinks, prepare_workspace
from abt.infra.tool_call_artifacts import strip_leaked_tool_call_artifacts
from abt.output.sink import NullRunOutputSink


def test_run_result_recursive_token_totals() -> None:
    leaf = RunResult(ok=True, text="a", agent_name="leaf", input_tokens=1, output_tokens=2)
    head = RunResult(
        ok=True,
        text="b",
        agent_name="head",
        input_tokens=10,
        output_tokens=20,
        dep_results=(leaf,),
    )
    assert head.total_input_tokens == 11
    assert head.total_output_tokens == 22


def test_run_result_to_jsonable_chain_totals_match_properties() -> None:
    leaf = RunResult(ok=True, agent_name="leaf", input_tokens=1, output_tokens=2, elapsed_seconds=0.1)
    head = RunResult(
        ok=True,
        agent_name="head",
        input_tokens=10,
        output_tokens=20,
        dep_results=(leaf,),
        elapsed_seconds=0.2,
    )
    payload = run_result_to_jsonable(head)
    assert payload["total_input_tokens"] == head.total_input_tokens
    assert payload["total_output_tokens"] == head.total_output_tokens
    assert payload["elapsed_seconds"] == pytest.approx(head.elapsed_seconds)
    assert payload["dep_results"][0]["total_input_tokens"] == leaf.total_input_tokens
    assert payload["dep_results"][0]["elapsed_seconds"] == pytest.approx(leaf.elapsed_seconds)


def test_run_result_to_jsonable_includes_guardrails() -> None:
    summary = RunGuardrailSummary(middleware_warning="loop_detected", model_calls=3)
    summary.record_loop_event(detector="same_tool_repeat", level="warn", tool="git_exec")
    head = RunResult(ok=True, agent_name="head", guardrails=summary.freeze())
    payload = run_result_to_jsonable(head)
    assert payload["guardrails"]["middleware_warning"] == "loop_detected"
    assert payload["guardrails"]["model_calls"] == 3
    assert payload["guardrails"]["loop_events"][0]["detector"] == "same_tool_repeat"


def test_run_result_to_jsonable_includes_skills_used() -> None:
    head = RunResult(ok=True, agent_name="head", skills_used=("caveman", "code-review"))
    payload = run_result_to_jsonable(head)
    assert payload["skills_used"] == ["caveman", "code-review"]


def test_run_result_to_jsonable_skills_used_empty_by_default() -> None:
    head = RunResult(ok=True, agent_name="head")
    payload = run_result_to_jsonable(head)
    assert payload["skills_used"] == []


def test_run_result_to_jsonable_includes_agents_used() -> None:
    head = RunResult(ok=True, agent_name="head", agents_used=("footnote-sub-a", "footnote-sub-b"))
    payload = run_result_to_jsonable(head)
    assert payload["agents_used"] == ["footnote-sub-a", "footnote-sub-b"]


def test_run_result_to_jsonable_agents_used_empty_by_default() -> None:
    head = RunResult(ok=True, agent_name="head")
    payload = run_result_to_jsonable(head)
    assert payload["agents_used"] == []


def test_dag_summary_rows_execution_order() -> None:
    d1 = RunResult(ok=True, agent_name="d1", input_tokens=1, output_tokens=1, elapsed_seconds=0.5)
    d2 = RunResult(ok=True, agent_name="d2", input_tokens=2, output_tokens=2, elapsed_seconds=1.25)
    head = RunResult(
        ok=True,
        agent_name="main",
        input_tokens=5,
        output_tokens=5,
        dep_results=(d1, d2),
        elapsed_seconds=2.0,
    )
    rows = dag_summary_rows(head)
    assert [r["name"] for r in rows] == ["d1", "d2", "main"]
    assert rows[0]["elapsed_s"] == pytest.approx(0.5)
    assert rows[1]["elapsed_s"] == pytest.approx(1.25)
    assert rows[2]["elapsed_s"] == pytest.approx(2.0)


def test_xml_escape_text_quotes_and_entities() -> None:
    raw = "a<b>&c\"d'e"
    assert xml_escape_text(raw) == "a&lt;b&gt;&amp;c&quot;d&apos;e"


def test_xml_escape_body_leaves_quotes_alone() -> None:
    """Body escaping (text nodes, e.g. the <upstream_agent> block content) must only
    escape &/</> — quote-escaping here corrupts JSON-shaped payloads (regression for
    the bug where an upstream agent's JSON summary arrived at the next workflow step
    as unparseable &quot;-mangled text).
    """
    raw = "a<b>&c\"d'e"
    assert xml_escape_body(raw) == "a&lt;b&gt;&amp;c\"d'e"


def test_xml_escape_body_still_escapes_angle_brackets_and_ampersand() -> None:
    raw = '<script>alert("hi")</script> & more'
    escaped = xml_escape_body(raw)
    assert "<script>" not in escaped
    assert "</script>" not in escaped
    assert escaped == '&lt;script&gt;alert("hi")&lt;/script&gt; &amp; more'


# --- Leaked tool-call artifact stripping ---------------------------------
#
# Real incident: `mock-manager`'s `summary` field (a `DataPlatformResponse.summary: str`) ended
# in a literal `</summary>\n</invoke>\n` tail — Anthropic tool-call XML framing
# (`<invoke name="...">...</invoke>`) echoed using the schema's own field name in place of
# `parameter`. `xml_escape_body` only entity-escapes it (`&lt;/summary&gt;`), preserving the
# artifact forever rather than removing it — these tests cover the strip that runs first.


def test_strip_leaked_tool_call_artifacts_removes_field_name_derived_closing_tag() -> None:
    text = "Investigation blocked until further notice.</summary>\n</invoke>\n"
    result = strip_leaked_tool_call_artifacts(text, field_names=("summary",))
    assert "</summary>" not in result
    assert "</invoke>" not in result
    assert "Investigation blocked until further notice." in result


def test_strip_leaked_tool_call_artifacts_generic_tags_apply_regardless_of_schema() -> None:
    """The fixed tag set is schema-agnostic — no field_names needed to catch them."""
    text = 'some finding<function_calls><invoke name="x"></invoke></function_calls>'
    result = strip_leaked_tool_call_artifacts(text, field_names=())
    # Exact match, not just "the substrings are gone": pins the whole tag framework removed,
    # not just a prefix (see the dedicated attribute test below for why that distinction matters).
    assert result == "some finding"


def test_strip_leaked_tool_call_artifacts_removes_full_open_tag_including_attributes() -> None:
    """Regression pin: a bare '<invoke' prefix match would only remove the prefix, leaving
    ` name="x">` behind as new stray junk text — defeating the whole point of stripping it."""
    text = '<invoke name="x">payload</invoke>'
    result = strip_leaked_tool_call_artifacts(text, field_names=())
    assert result == "payload"
    assert "name=" not in result
    assert ">" not in result


def test_strip_leaked_tool_call_artifacts_does_not_match_unrelated_longer_tag_name() -> None:
    """`<invokeSomethingElse>` must survive untouched — the boundary check after the prefix
    is what tells a real `<invoke ...>` apart from an unrelated tag that merely starts the
    same way."""
    text = "<invokeSomethingElse>keep me</invokeSomethingElse>"
    result = strip_leaked_tool_call_artifacts(text, field_names=())
    assert result == text


def test_strip_leaked_tool_call_artifacts_leaves_truncated_open_tag_untouched() -> None:
    """No closing '>' at all (output cut off mid-tag) — leave it as-is rather than guess where
    an unterminated tag 'should' end, which risks removing unrelated real content."""
    text = 'some text <invoke name="x'
    result = strip_leaked_tool_call_artifacts(text, field_names=())
    assert result == text


def test_strip_leaked_tool_call_artifacts_never_touches_field_name_not_present() -> None:
    """Allowlist, not blocklist: `</notes>` is only stripped when 'notes' is an actual field
    name on THIS output — a generic '</\\w+>' blocklist would strip it unconditionally."""
    text = "See the linked doc, section </notes> for details."
    result = strip_leaked_tool_call_artifacts(text, field_names=("summary",))
    assert result == text


def test_strip_leaked_tool_call_artifacts_preserves_legitimate_tag_shaped_content() -> None:
    """A bug report quoting real HTML/XML must survive untouched — this is the core safety
    property of an allowlist over a `</\\w+>`-shaped blocklist."""
    text = "The bug repros when the page has an unclosed </div> before </body>."
    result = strip_leaked_tool_call_artifacts(text, field_names=("summary", "action_items"))
    assert result == text


def test_sanitize_structured_value_strips_nested_string_leaves() -> None:
    structured = {
        "summary": "blocked.</summary>\n</invoke>\n",
        "action_items": ["do X", "do Y.</summary>"],
        "confidence_score": 0.45,
        "nested": {"notes": "fine.</notes>"},
    }
    sanitized = _sanitize_structured_value(structured, field_names=())
    # The strip removes only the exact tag substrings, nothing else (deliberately no extra
    # whitespace cleanup — that would be added surface area for what must stay a narrow, safe
    # fix), so surrounding whitespace from the removed tags survives.
    assert sanitized["summary"].strip() == "blocked."
    assert "</summary>" not in sanitized["summary"] and "</invoke>" not in sanitized["summary"]
    assert sanitized["action_items"][0] == "do X"
    assert sanitized["action_items"][1].strip() == "do Y."
    assert sanitized["confidence_score"] == 0.45  # non-string leaves pass through unchanged
    assert sanitized["nested"]["notes"].strip() == "fine."


def test_sanitize_structured_value_does_not_mutate_the_original() -> None:
    """`dep_result.structured` is the agent's canonical output — a workflow's conditional
    edges, contract validation, and run_results.json all read it verbatim. Only the rendered
    TEXT used for the next agent's thread_context may be sanitized, never the object itself."""
    structured = {"summary": "blocked.</summary>", "action_items": ["a.</summary>"]}
    original_summary_id = id(structured["summary"])
    sanitized = _sanitize_structured_value(structured, field_names=())
    assert structured["summary"] == "blocked.</summary>", "original dict was mutated"
    assert id(structured["summary"]) == original_summary_id
    assert sanitized is not structured
    assert sanitized["action_items"] is not structured["action_items"]


def test_dep_output_text_strips_artifacts_from_structured_output() -> None:
    dep = RunResult(
        ok=True,
        agent_name="mock-manager",
        structured={"summary": "blocked.</summary>\n</invoke>\n", "confidence_score": 0.45},
    )
    text = _dep_output_text(dep)
    assert "</summary>" not in text
    assert "</invoke>" not in text
    assert "blocked." in text
    assert dep.structured["summary"] == "blocked.</summary>\n</invoke>\n", "original RunResult mutated"


def test_dep_output_text_strips_generic_artifacts_from_plain_text_fallback() -> None:
    dep = RunResult(ok=True, agent_name="leaf", text='the answer<invoke name="x"></invoke>')
    text = _dep_output_text(dep)
    assert "<invoke" not in text
    assert "the answer" in text


def test_upstream_block_for_result_end_to_end_no_leaked_artifact_survives() -> None:
    """Leaked tool-call artifacts must not survive into the upstream block, through the real wrapping path."""
    dep = RunResult(
        ok=True,
        agent_name="mock-manager",
        structured={
            "summary": "Investigation blocked until the user supplies the fully-qualified "
            "table name and workspace/timestamp.</summary>\n</invoke>\n",
        },
    )
    block = _upstream_block_for_result("mock-manager", dep)
    assert "</summary>" not in block
    assert "&lt;/summary&gt;" not in block, "must be stripped before escaping, not escaped-then-kept"
    assert "</invoke>" not in block
    assert "Investigation blocked" in block
    assert block.startswith('<upstream_agent name="mock-manager">')


def test_build_output_sinks_null_when_run_log_disabled(tmp_path: Path) -> None:
    rr = tmp_path / "fake-rr"
    sink, file_sink = build_output_sinks(rr, enable_run_log=False, output_sink=None)
    assert isinstance(sink, NullRunOutputSink)
    assert file_sink is None


def test_workspace_manager_prepare_creates_run_results_only(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "target" / "context").mkdir(parents=True)
    rr = ws / "target" / "run_results"
    prep = prepare_workspace(
        rr,
        "run_1",
        output_sink=None,
        enable_run_log=False,
    )
    assert prep.run_id == "run_1"
    assert prep.workspace_dir.resolve() == ws.resolve()
    assert prep.run_results_dir == rr
    assert rr.is_dir()
    assert not (rr / "context").exists()


def test_should_write_conversation_artifacts_respects_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.infra.config.settings import reset_settings

    monkeypatch.delenv("ABT_WRITE_CONVERSATION_ARTIFACTS", raising=False)
    reset_settings()
    assert should_write_conversation_artifacts() is True
    monkeypatch.setenv("ABT_WRITE_CONVERSATION_ARTIFACTS", "0")
    reset_settings()
    assert should_write_conversation_artifacts() is False


def test_run_file_logger_attach_detach_restores_level(tmp_path: Path) -> None:
    import logging

    log = logging.getLogger("abt")
    prev = log.level
    state = attach_abt_file_logger(tmp_path / "logs")
    assert isinstance(state, RunFileLoggerState)
    detach_abt_file_logger(state)
    assert log.level == prev


def test_run_file_logger_masks_credentials_it_writes(tmp_path: Path) -> None:
    import logging

    state = attach_abt_file_logger(tmp_path / "logs")
    try:
        logging.getLogger("abt.test").warning("call failed: Authorization: Bearer sk-live-abcdef0123456789abcdef")
    finally:
        detach_abt_file_logger(state)

    text = (tmp_path / "logs" / "abt.log").read_text(encoding="utf-8")
    assert "call failed" in text
    assert "sk-live-abcdef0123456789abcdef" not in text
