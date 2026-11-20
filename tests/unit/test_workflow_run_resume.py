"""Unit tests for workflow_run resume phase glue."""

from __future__ import annotations

from abt.commands.dispatch_run.resume import paused_run_result, should_run_resume_phase
from abt.infra.approvals.models import ApprovalMode


def test_should_run_resume_phase_requires_normal_mode_and_persistent_checkpoint() -> None:
    assert should_run_resume_phase(
        approval_mode=ApprovalMode.NORMAL,
        approvals_enabled=True,
        checkpoint_backend="sqlite",
        checkpoint_ephemeral=False,
    )
    assert not should_run_resume_phase(
        approval_mode=ApprovalMode.BYPASS_APPROVE,
        approvals_enabled=True,
        checkpoint_backend="sqlite",
        checkpoint_ephemeral=False,
    )
    assert not should_run_resume_phase(
        approval_mode=ApprovalMode.NORMAL,
        approvals_enabled=False,
        checkpoint_backend="sqlite",
        checkpoint_ephemeral=False,
    )
    assert not should_run_resume_phase(
        approval_mode=ApprovalMode.NORMAL,
        approvals_enabled=True,
        checkpoint_backend="memory",
        checkpoint_ephemeral=False,
    )
    assert not should_run_resume_phase(
        approval_mode=ApprovalMode.NORMAL,
        approvals_enabled=True,
        checkpoint_backend="sqlite",
        checkpoint_ephemeral=True,
    )


def test_paused_run_result_warning() -> None:
    result = paused_run_result()
    assert result.ok is True
    assert result.warning == "paused"
