"""Edge cases for :class:`~abt.runtime.agent_spec.AgentSpecCore` contract-related validators."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from abt.runtime.agent_spec import AgentSpecCore


def test_output_schema_rejects_whitespace_only_string() -> None:
    with pytest.raises(ValidationError, match="dotted path string"):
        AgentSpecCore.model_validate(
            {
                "name": "a",
                "description": "d",
                "output_schema": "   ",
            }
        )


def test_output_schema_accepts_dotted_path_string() -> None:
    m = AgentSpecCore.model_validate(
        {
            "name": "a",
            "description": "d",
            "output_schema": "summary.SummaryResponse",
        }
    )
    assert m.output_schema == "summary.SummaryResponse"


def test_tags_reject_empty_string_entry() -> None:
    with pytest.raises(ValidationError, match="empty"):
        AgentSpecCore.model_validate(
            {
                "name": "a",
                "description": "d",
                "tags": ["ok", "  "],
            }
        )


def test_unknown_type_field_is_ignored() -> None:
    """``type`` is not part of the agent schema; extra keys are ignored."""
    m = AgentSpecCore.model_validate(
        {
            "name": "a",
            "description": "d",
            "type": "foo",
        }
    )
    assert m.name == "a"


def test_stale_guardrail_fields_rejected() -> None:
    with pytest.raises(ValidationError, match="Stale guardrail fields"):
        AgentSpecCore.model_validate(
            {
                "name": "a",
                "description": "d",
                "graceful_timeout_seconds": 120,
            }
        )


def test_recursion_limit_rejects_zero() -> None:
    with pytest.raises(ValidationError, match=">= 1"):
        AgentSpecCore.model_validate({"name": "a", "description": "d", "recursion_limit": 0})


def test_middleware_bare_string_becomes_empty_config() -> None:
    m = AgentSpecCore.model_validate(
        {
            "name": "a",
            "description": "d",
            "middleware": ["todo_list"],
        }
    )
    assert m.middleware == [{"todo_list": {}}]
