"""Unit tests for inline tool confirmation YAML parsing in AgentNode."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from abt.runtime.agent_node import AgentNode


def _minimal(**kwargs: object) -> dict:
    base = {
        "name": "test-agent",
        "description": "d",
        "system_prompt": "sys",
        "agent_dir": Path("/tmp"),
        "source_path": Path("/tmp/a.md"),
    }
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# Plain string tools — no confirmation
# ---------------------------------------------------------------------------


def test_plain_string_tools_unchanged() -> None:
    node = AgentNode.model_validate(_minimal(tools=["read_logs", "query_db"]))
    assert node.tools == ["read_logs", "query_db"]
    assert node.tool_confirmations == {}


# ---------------------------------------------------------------------------
# Single-key map with confirmation config
# ---------------------------------------------------------------------------


def test_inline_full_config_parsed() -> None:
    """A single per-tool YAML blob may mix confirmation and runtime keys;
    the parser splits them into two sparse maps so each downstream concern
    reads a pure model."""
    node = AgentNode.model_validate(
        _minimal(
            tools=[
                "read_logs",
                {
                    "restart_service": {
                        "confirmation_required": True,
                        "approval_timeout": 300,
                        "on_approval_timeout": "deny",
                        "execution_timeout": 60,
                    }
                },
            ]
        )
    )
    assert node.tools == ["read_logs", "restart_service"]
    assert "restart_service" in node.tool_confirmations
    conf_spec = node.tool_confirmations["restart_service"]
    assert conf_spec.confirmation_required is True
    assert conf_spec.approval_timeout == 300
    assert conf_spec.on_approval_timeout == "deny"
    # ``execution_timeout`` is a runtime concern — lives on the separate
    # map and is not readable from ``ToolConfirmationSpec`` at all.
    assert "restart_service" in node.tool_runtime_specs
    runtime_spec = node.tool_runtime_specs["restart_service"]
    assert runtime_spec.execution_timeout == 60


def test_inline_runtime_only_does_not_require_confirmation() -> None:
    """``execution_timeout`` is a standalone knob — no ``confirmation_required``
    needed, no entry ends up in ``tool_confirmations``."""
    node = AgentNode.model_validate(_minimal(tools=[{"slow_api": {"execution_timeout": 45}}]))
    assert node.tools == ["slow_api"]
    assert "slow_api" not in node.tool_confirmations, "A tool with ONLY a runtime cap must not opt into confirmation."
    assert "slow_api" in node.tool_runtime_specs
    assert node.tool_runtime_specs["slow_api"].execution_timeout == 45


def test_inline_confirmation_false_plus_execution_timeout() -> None:
    """Explicit opt-out of confirmation plus a runtime cap — both
    intentions survive to the resolved maps.  The resolver is what
    ultimately drops the confirmation entry (see
    :func:`abt.runtime.confirmation_settings.resolve_tool_confirmations`),
    but the parser still records it so downstream code can see the
    explicit opt-out.
    """
    node = AgentNode.model_validate(
        _minimal(
            tools=[
                {
                    "slow_public_api": {
                        "confirmation_required": False,
                        "execution_timeout": 60,
                    }
                }
            ]
        )
    )
    assert node.tool_confirmations["slow_public_api"].confirmation_required is False
    assert node.tool_runtime_specs["slow_public_api"].execution_timeout == 60


def test_inline_empty_dict_registers_with_defaults() -> None:
    """``- my_tool: {}`` signals intent; ToolConfirmationSpec defaults apply."""
    node = AgentNode.model_validate(_minimal(tools=[{"my_tool": {}}]))
    assert "my_tool" in node.tool_confirmations
    spec = node.tool_confirmations["my_tool"]
    assert spec.confirmation_required is True  # default


def test_inline_null_value_registers_with_defaults() -> None:
    """``- my_tool:`` (None value) is equivalent to ``- my_tool: {}``."""
    node = AgentNode.model_validate(_minimal(tools=[{"my_tool": None}]))
    assert "my_tool" in node.tool_confirmations


def test_inline_confirmation_required_false_parsed() -> None:
    node = AgentNode.model_validate(_minimal(tools=[{"opt_out_tool": {"confirmation_required": False}}]))
    spec = node.tool_confirmations["opt_out_tool"]
    assert spec.confirmation_required is False


def test_inline_on_missing_gate_parsed() -> None:
    node = AgentNode.model_validate(
        _minimal(
            tools=[
                {
                    "exec_runbook": {
                        "confirmation_required": True,
                        "on_missing_gate": "raise",
                    }
                }
            ]
        )
    )
    spec = node.tool_confirmations["exec_runbook"]
    assert spec.on_missing_gate == "raise"


def test_inline_mixed_plain_and_confirmation() -> None:
    node = AgentNode.model_validate(
        _minimal(
            tools=[
                "read_logs",
                {"restart_service": {"confirmation_required": True}},
                "query_metrics",
                {"delete_data": {"approval_timeout": 60}},
            ]
        )
    )
    assert node.tools == ["read_logs", "restart_service", "query_metrics", "delete_data"]
    assert "restart_service" in node.tool_confirmations
    assert "delete_data" in node.tool_confirmations
    assert "read_logs" not in node.tool_confirmations
    assert "query_metrics" not in node.tool_confirmations


# ---------------------------------------------------------------------------
# Error cases
# ---------------------------------------------------------------------------


def test_unknown_confirmation_key_raises() -> None:
    with pytest.raises(Exception, match="Unknown keys"):
        AgentNode.model_validate(_minimal(tools=[{"my_tool": {"unknown_field": True}}]))


def test_non_string_tool_name_raises() -> None:
    with pytest.raises(ValidationError):
        AgentNode.model_validate(_minimal(tools=[{123: {}}]))


def test_multi_key_map_raises() -> None:
    with pytest.raises(ValidationError):
        AgentNode.model_validate(_minimal(tools=[{"tool_a": {}, "tool_b": {}}]))


def test_non_dict_value_raises() -> None:
    with pytest.raises(Exception, match="must be a mapping"):
        AgentNode.model_validate(_minimal(tools=[{"my_tool": "not_a_dict"}]))


# ---------------------------------------------------------------------------
# Tool names preserved in order
# ---------------------------------------------------------------------------


def test_tools_order_preserved() -> None:
    node = AgentNode.model_validate(
        _minimal(
            tools=[
                "c_tool",
                {"a_tool": {"confirmation_required": True}},
                "b_tool",
            ]
        )
    )
    assert node.tools == ["c_tool", "a_tool", "b_tool"]
