"""Integration-style checks for output contracts, parsing, and streaming (edge cases)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import BaseModel

from abt.infra.stream_adapter import (
    StreamRunState,
    apply_stream_chunk,
    emit_final_structured_to_sink,
    finalize_stream_text,
    structured_response_to_stream_text,
)
from abt.runtime.output_schema import parse_model_output_json, validate_model_text_against_contract


@pytest.mark.integration
def test_validate_contract_nested_pydantic_error_lists_field_path() -> None:
    class _Inner(BaseModel):
        code: int

    class _Outer(BaseModel):
        inner: _Inner

    _, err = validate_model_text_against_contract('{"inner": {"code": "nan"}}', _Outer)
    assert err is not None
    assert "inner" in err


@pytest.mark.integration
def test_structured_response_dict_with_datetime_uses_default_str() -> None:
    raw = structured_response_to_stream_text({"at": datetime(2026, 1, 1, tzinfo=UTC), "ok": True})
    assert "2026" in raw
    assert "ok" in raw


@pytest.mark.integration
def test_stream_updates_structured_response_non_pydantic_object_json_branch() -> None:
    """Fallback ``json.dumps(..., default=str)`` for arbitrary structured payloads."""

    class _Weird:
        def __str__(self) -> str:
            return "weird"

    s = structured_response_to_stream_text(_Weird())
    assert "weird" in s


@pytest.mark.integration
def test_apply_stream_chunk_updates_dict_structured_response() -> None:
    state = StreamRunState()
    state.output_schema_tool_name = "_Out"

    class _Sink:
        tokens: list[str]

        def __init__(self) -> None:
            self.tokens = []

        def tick(self) -> None:
            pass

        def append_supervisor_token(self, text: str) -> None:
            self.tokens.append(text)

        def append_progress_markdown(self, markdown: str) -> None:
            pass

    sink = _Sink()
    chunk = {
        "type": "updates",
        "data": {"model": {"messages": [], "structured_response": {"message": "x", "score": 1.0}}},
        "ns": (),
    }
    apply_stream_chunk(chunk, state, sink)
    emit_final_structured_to_sink(sink, state)
    assert state.had_text
    assert sink.tokens
    full, _ = finalize_stream_text(state)
    assert parse_model_output_json(full) == {"message": "x", "score": 1.0}
