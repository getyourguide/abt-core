"""Tests for unified run identity."""

from __future__ import annotations

from abt.infra.run_identity import (
    agent_workspace_run_id,
    format_run_id,
    get_run_id,
    run_id_context_scope,
)


def test_format_run_id_includes_kind_and_subject() -> None:
    rid = format_run_id(kind="dispatch", subject="incident_response")
    assert rid.startswith("dispatch_incident_response_")
    assert len(rid.split("_")[-1]) == 8


def test_agent_workspace_run_id_single_turn_reuses_invocation() -> None:
    invocation = "dispatch_wire_smoke_a1b2c3d4"
    assert agent_workspace_run_id(invocation_run_id=invocation, agent_name="model-leaf", turn_index=0) == invocation


def test_agent_workspace_run_id_multi_turn_appends_suffix() -> None:
    invocation = "dispatch_wire_smoke_a1b2c3d4"
    ws_id = agent_workspace_run_id(invocation_run_id=invocation, agent_name="model-leaf", turn_index=2)
    assert ws_id.startswith(invocation)
    assert "_t2_" in ws_id


def test_correlation_run_id_prefers_invocation_context() -> None:
    from abt.infra.run_identity import correlation_run_id

    with run_id_context_scope("dispatch_outer_abc12345"):
        assert correlation_run_id(workspace_run_id="dispatch_outer_abc12345_t2_agent") == "dispatch_outer_abc12345"


def test_run_id_context_scope_binds_and_clears() -> None:
    assert get_run_id() is None
    with run_id_context_scope("run_model-leaf_deadbeef"):
        assert get_run_id() == "run_model-leaf_deadbeef"
    assert get_run_id() is None


def test_run_id_context_scope_nested_restores_outer() -> None:
    with run_id_context_scope("dispatch_outer_abc12345"):
        assert get_run_id() == "dispatch_outer_abc12345"
        with run_id_context_scope("dispatch_inner_def67890"):
            assert get_run_id() == "dispatch_inner_def67890"
        assert get_run_id() == "dispatch_outer_abc12345"
    assert get_run_id() is None
