"""Coverage tests for :mod:`abt.infra.approvals.gate_factory`.

Targets uncovered branches in :func:`build_confirmation_gate`:

- ``approvals_enabled_env`` overriding the project setting.
- ``approvals_default_env`` overriding the project default resource name.
- :data:`ApprovalMode.BYPASS_APPROVE` / :data:`ApprovalMode.BYPASS_DENY`
  short-circuits, including the ``cli:`` source label vs the
  ``workflow_or_project`` label.
- F1: memory-backend + approvals enabled → :class:`AutoDenyGate`
  (never a silent fallthrough to TTY).
- :func:`_build_external_gate` happy path that produces a real
  :class:`ExternalApprovalGate` end-to-end.
- :func:`_build_external_gate` ``adapter_cls=None`` sentinel path
  (resource mis-configured + ``on_missing=warn`` upstream).
- ``_build_external_gate`` exception → caller's TTY fallback (gate=None).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel, ConfigDict, SecretStr

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.gate import (
    AutoApproveGate,
    AutoDenyGate,
    ExternalApprovalGate,
)
from abt.infra.approvals.gate_factory import (
    GateBuildResult,
    build_confirmation_gate,
)
from abt.infra.approvals.models import ApprovalMode, ApprovalPollResult
from abt.infra.approvals.registry import external_approval_for

# ---------------------------------------------------------------------------
# A throwaway external-approval adapter registered just for these tests.
# ---------------------------------------------------------------------------


class _FakeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    api_token: SecretStr = SecretStr("x")
    channel_id: str = "C1"


class _FakeOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@external_approval_for("gate_factory_test_provider")
class _FakeExternalApproval(BaseExternalApproval):
    ConfigSchema = _FakeConfig
    OptionsSchema = _FakeOptions

    async def post(
        self, req: Any, approval_id: str, *, config: Any, options: Any
    ) -> dict:  # pragma: no cover — not invoked by these tests
        return {"id": approval_id}

    async def fetch_decision(
        self, handle: dict, *, config: Any, options: Any
    ) -> ApprovalPollResult:  # pragma: no cover
        return ApprovalPollResult.pending()

    async def update_resolved(
        self,
        handle: dict,
        decision: Any,
        decided_by: str,
        *,
        config: Any,
        options: Any,
    ) -> None:  # pragma: no cover
        return None


# ---------------------------------------------------------------------------
# Bypass short-circuits
# ---------------------------------------------------------------------------


class TestBypassShortCircuits:
    def test_cli_bypass_approve_returns_auto_approve_gate_with_cli_source(self, tmp_path: Path) -> None:
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw=None,
            project_approvals_raw={"enabled": True},
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
            cli_bypass="approve",
        )
        assert isinstance(out, GateBuildResult)
        assert isinstance(out.gate, AutoApproveGate)
        assert out.mode == ApprovalMode.BYPASS_APPROVE
        # Source label must be ``cli:approve`` so audit logs explain WHY.
        assert out.gate._source == "cli:approve"
        # No store / resource for bypass paths.
        assert out.store is None
        assert out.resolved_resource is None

    def test_workflow_bypass_approve_uses_workflow_or_project_source(self, tmp_path: Path) -> None:
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw={"bypass": "approve"},
            project_approvals_raw={"enabled": True},
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert isinstance(out.gate, AutoApproveGate)
        # No CLI bypass → the source falls back to the literal label.
        assert out.gate._source == "workflow_or_project"

    def test_cli_bypass_deny_returns_auto_deny_gate_with_cli_source(self, tmp_path: Path) -> None:
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw=None,
            project_approvals_raw={"enabled": True},
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
            cli_bypass="deny",
        )
        assert isinstance(out.gate, AutoDenyGate)
        assert out.mode == ApprovalMode.BYPASS_DENY
        assert out.gate._source == "cli:deny"

    def test_workflow_bypass_deny_uses_workflow_or_project_source(self, tmp_path: Path) -> None:
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw={"bypass": "deny"},
            project_approvals_raw={"enabled": True},
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert isinstance(out.gate, AutoDenyGate)
        assert out.gate._source == "workflow_or_project"


# ---------------------------------------------------------------------------
# Env-var overrides
# ---------------------------------------------------------------------------


class TestEnvOverrides:
    def test_env_enabled_overrides_project_disabled(self, tmp_path: Path) -> None:
        """``ABT_APPROVALS_ENABLED=true`` flips the switch even if abt.yaml
        has ``enabled: false`` (operations escape hatch)."""
        out = build_confirmation_gate(
            workflow_name="wf",
            # Use ``{}`` (not ``None``): the workflow opted into approvals
            # (empty block = inherit project defaults). ``None`` would be an
            # explicit opt-out and would skip the F1 check entirely.
            workflow_approvals_raw={},
            project_approvals_raw={"enabled": False},
            checkpoint_backend="memory",  # forces AutoDenyGate fallback (F1)
            checkpoint_thread_id=None,
            project_root=tmp_path,
            approvals_enabled_env=True,
        )
        assert out.approvals_enabled is True
        # With memory backend + enabled the F1 fallback fires.
        assert isinstance(out.gate, AutoDenyGate)

    def test_env_default_overrides_project_default(self, tmp_path: Path) -> None:
        """``ABT_APPROVALS_DEFAULT=other_resource`` swaps the resource that
        will be resolved.  We don't need to exercise the whole resolution
        path here — exercising the override branch is enough."""
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw=None,
            project_approvals_raw={
                "enabled": True,
                "default": "abt_yaml_default",
                "resources": {},
            },
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
            approvals_default_env="env_default_resource",
        )
        # No matching resource in resources={} — the build_external_gate
        # call will fail and we should fall back to gate=None (TTY layer).
        assert out.gate is None
        assert out.approvals_enabled is True


# ---------------------------------------------------------------------------
# F1: memory backend + approvals enabled → AutoDenyGate
# ---------------------------------------------------------------------------


class TestMemoryBackendFallback:
    def test_memory_backend_with_enabled_returns_auto_deny(self, tmp_path: Path) -> None:
        """F1: silently degrading to TTY would auto-approve in a CI run.
        AutoDenyGate guarantees fail-closed instead."""
        out = build_confirmation_gate(
            workflow_name="wf",
            # Explicit workflow opt-in so F1 runs; ``None`` would be opt-out
            # and short-circuit to gate=None before the memory-backend check.
            workflow_approvals_raw={},
            project_approvals_raw={"enabled": True},
            checkpoint_backend="memory",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert isinstance(out.gate, AutoDenyGate)
        assert out.gate._source == "memory_backend_fallback"
        assert "memory-backend-fallback" in out.gate._reason
        # Resource / store remain unset.
        assert out.resolved_resource is None
        assert out.store is None


# ---------------------------------------------------------------------------
# External-gate happy path + sentinel + exception fallback
# ---------------------------------------------------------------------------


class TestExternalGateBuild:
    def test_happy_path_returns_external_gate(self, tmp_path: Path) -> None:
        # external_approval_for(...) only stamps an attribute — it does not
        # eagerly register into a shared dict. Resolve the fake adapter through
        # the entry-point layer, exactly as a real third-party package would.
        ep = MagicMock()
        ep.name = "gate_factory_test_provider"
        ep.load.return_value = _FakeExternalApproval
        with patch(
            "abt.contracts.registry.entrypoints_snapshot",
            return_value={"abt.external_approvals": [ep]},
        ):
            out = build_confirmation_gate(
                workflow_name="wf_ext",
                workflow_approvals_raw={"use": "fake_res"},
                project_approvals_raw={
                    "enabled": True,
                    "resources": {
                        "fake_res": {
                            "type": "gate_factory_test_provider",
                            "config": {"channel_id": "C1"},
                            "allowed_approvers": {"users": ["U_ALICE"]},
                        },
                    },
                },
                checkpoint_backend="sqlite",
                checkpoint_thread_id="thr_ext",
                project_root=tmp_path,
            )
        assert isinstance(out.gate, ExternalApprovalGate)
        assert out.resolved_resource is not None
        assert out.resolved_resource.name == "fake_res"
        assert out.resolved_resource.type == "gate_factory_test_provider"
        assert out.store is not None
        assert out.mode == ApprovalMode.NORMAL

    def test_disabled_returns_no_gate(self, tmp_path: Path) -> None:
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw=None,
            project_approvals_raw={"enabled": False},
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert out.gate is None
        assert out.approvals_enabled is False
        # When approvals.enabled=false the mode is DISABLED, not NORMAL.
        assert out.mode == ApprovalMode.DISABLED

    def test_external_gate_build_exception_fails_closed_with_autoDeny(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """P2 fail-closed: when the workflow opted in to approvals and the
        external gate fails to build (e.g. unknown resource), the factory
        returns an :class:`AutoDenyGate` — NEVER gate=None — so the caller
        cannot silently auto-approve via ``on_missing_gate=approve``.
        """
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw={"use": "missing_res"},
            project_approvals_raw={
                "enabled": True,
                # Empty resources section → resolver raises.
                "resources": {},
            },
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert isinstance(out.gate, AutoDenyGate)
        assert out.gate._source == "external_gate_build_failed"
        assert "external-gate-build-failed" in out.gate._reason
        # The error log explicitly mentions the fail-closed intent.
        assert any(
            "failing closed" in rec.message.lower() or "failed to build" in rec.message for rec in caplog.records
        )

    def test_resource_with_no_adapter_returns_no_gate(self, tmp_path: Path) -> None:
        """The ``on_missing=warn`` path returns a sentinel resource with
        ``adapter_cls=None``.  ``_build_external_gate`` must surface that
        as gate=None instead of crashing."""
        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw=None,
            project_approvals_raw={
                "enabled": True,
                "on_unresolved": "warn",
                "resources": {},
                # No `default` and no workflow `use` → sentinel resource.
            },
            checkpoint_backend="sqlite",
            checkpoint_thread_id=None,
            project_root=tmp_path,
        )
        assert out.gate is None
        assert out.resolved_resource is None
        assert out.store is None
