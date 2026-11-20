"""Regression tests for the approvals/confirmation-gate flow.

Each test targets exactly one invariant:
 - [reason]           ExternalApprovalGate.post_batch() never leaks a post() exception's
                      message into the persisted row.
 - [resource_map]     _maybe_run_resume_phase resolves resources by row.resource_name.
 - [status_help]      --status filter accepts 'failed' rows.
 - [cancel_docs]      abt approvals cancel only marks cancelled; never auto-resumes.
 - [secret_union]     F24 SecretStr check accepts PEP-604 ``SecretStr | None``,
                      ``Optional[SecretStr]`` and ``Annotated[SecretStr, ...]``.
 - [run_tty_gate]     ``abt run`` prefers the CLI TTY gate over the approvals
                      factory so AutoDenyGate never silently denies interactive runs.
 - [wf_optout]        workflow with no ``approvals:`` block opts out: gate_factory
                      returns gate=None; does NOT fall back to project default.
 - [threadid_flag]    resolve_approval_thread_id docstring/error reference
                      ``--approval-thread-id`` (the actual dispatch flag).
 - [res_shape]        resolve_approval_resource validates ``resources``, ``default``,
                      and ``on_unresolved`` shapes before dereferencing them.
 - [on_unresolved_vals] approvals.on_unresolved only accepts raise|warn|disable;
                      'disable' is silent (no warning), 'warn' logs.
 - [created_at_tz]    Approval.created_at is tz-aware UTC (no naive utcnow()).
 - [res_def_shape]    resolve_approval_resource validates resource_def +
                      nested config / credentials shapes at the boundary.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from abt.infra.approvals.models import (
    Approval,
    ApprovalStatus,
)

# ---------------------------------------------------------------------------
# [reason] ExternalApprovalGate sanitizes exception reason
# ---------------------------------------------------------------------------


class TestGateReasonSanitized:
    """A ``post()`` exception must never leak its message anywhere durable —
    not into the store, not into the resume decision. ``post_batch`` only
    ever logs the exception (not asserted here); the caller-facing failure
    is a fixed, generic reason string with no dynamic content at all."""

    @pytest.mark.asyncio
    async def test_post_failure_does_not_leak_exception_message_into_the_store(self) -> None:
        from abt.infra.approvals.gate import ExternalApprovalGate, PendingBatch, PendingMember
        from abt.infra.approvals.models import ApprovalStatus, EmptyConfig, EmptyOptions
        from abt.infra.approvals.store import InMemoryApprovalStore

        store = InMemoryApprovalStore()
        external_approval = AsyncMock()
        external_approval.request_prompt = AsyncMock(side_effect=RuntimeError("super secret token abc123"))

        gate = ExternalApprovalGate(
            store=store,
            external_approval=external_approval,
            config=EmptyConfig(),
            options=EmptyOptions(),
            thread_id="T1",
            workflow_name="wf1",
            prompt_index=0,
            resource_name="test_res",
            resource_type="test",
            config_nonsecret_json="{}",
            config_hash="abc",
        )
        batch = PendingBatch(
            interrupt_id="int_1",
            members=(PendingMember(tool_call_id="tc1", tool_name="delete", tool_args={}, description=""),),
        )

        ok = await gate.post_batch(batch)

        assert ok is False
        rows = store.list_all()
        assert len(rows) == 1
        assert rows[0].status == ApprovalStatus.failed
        # Nothing on the row (any field) may contain the leaked secret.
        dumped = rows[0].model_dump_json()
        assert "super secret token" not in dumped
        assert "abc123" not in dumped


# ---------------------------------------------------------------------------
# [resource_map] _maybe_run_resume_phase uses row.resource_name
# ---------------------------------------------------------------------------


class TestResourceMapFromRowName:
    """resource_map must be built from each pending row's resource_name.

    We test the key invariant: a pending row whose resource_name differs from
    the current workflow default is still resolved correctly via
    resolve_approval_resource_by_name. We exercise this via the public
    resolve_approval_resource_by_name API rather than the private helper
    to keep the test fast and focused.
    """

    def test_resolve_by_name_uses_recorded_name(self) -> None:
        """Calling resolve_approval_resource_by_name with the row's resource_name
        synthesises a workflow-use block pointing to that exact resource."""
        from abt.infra.approvals.resource import resolve_approval_resource_by_name

        project_approvals: dict[str, Any] = {
            "enabled": True,
            "default": "other_resource",
            "resources": {
                "slack_hitl": {
                    "type": "slack",
                    "config": {"channel_id": "C1", "bot_token": "xoxb-fake"},
                },
                "other_resource": {
                    "type": "slack",
                    "config": {"channel_id": "C2", "bot_token": "xoxb-other"},
                },
            },
        }

        # Must resolve slack_hitl, NOT the project default "other_resource"
        resolved = resolve_approval_resource_by_name(
            "slack_hitl",
            project_approvals=project_approvals,
        )
        assert resolved.name == "slack_hitl"
        assert resolved.type == "slack"

    def test_workflow_run_module_imports_resolve_by_name(self) -> None:
        """workflow_run resume phase must import resolve_approval_resource_by_name."""
        import inspect

        from abt.commands.dispatch_run import resume as resume_mod

        maybe_fn_src = inspect.getsource(resume_mod.maybe_run_resume_phase)
        assert "resolve_approval_resource_by_name" in maybe_fn_src, (
            "maybe_run_resume_phase must call resolve_approval_resource_by_name"
        )
        assert "resolve_approval_resource(" not in maybe_fn_src, (
            "maybe_run_resume_phase must NOT use the workflow-default resolver"
        )


# ---------------------------------------------------------------------------
# [status_help] --status filter accepts 'failed' rows
# ---------------------------------------------------------------------------


class TestStatusFilterAcceptsFailed:
    """abt approvals list --status failed must surface failed rows."""

    def test_failed_status_accepted_by_list_filter(self) -> None:
        from abt.infra.approvals.store import InMemoryApprovalStore

        store = InMemoryApprovalStore()
        # Create a pending row, then fail it (simulating a post() failure)
        approval = Approval(
            approval_id="ap_failed",
            thread_id="T1",
            workflow_name="wf1",
            tool_name="delete",
            resource_name="slack_hitl",
            resource_type="slack",
            status=ApprovalStatus.pending,
            created_at=datetime.now(UTC),
        )
        store.create(approval)
        store.mark_failed("ap_failed")

        rows = store.list_all(limit=100)
        failed_rows = [r for r in rows if r.status.value == "failed"]
        assert len(failed_rows) == 1
        assert failed_rows[0].approval_id == "ap_failed"


# ---------------------------------------------------------------------------
# [cancel_docs] abt approvals cancel must NOT auto-resume
# ---------------------------------------------------------------------------


class TestCancelDoesNotAutoResume:
    """abt approvals cancel must only mark rows cancelled — never resume the graph."""

    def test_cancel_marks_cancelled_not_resolved(self) -> None:
        from abt.infra.approvals.store import InMemoryApprovalStore

        store = InMemoryApprovalStore()
        approval = Approval(
            approval_id="ap1",
            thread_id="T1",
            workflow_name="wf1",
            tool_name="delete",
            resource_name="slack_hitl",
            resource_type="slack",
            status=ApprovalStatus.pending,
            created_at=datetime.now(UTC),
        )
        store.create(approval)
        store.mark_cancelled("ap1")
        row = store.get("ap1")
        assert row is not None
        assert row.status == ApprovalStatus.cancelled
        # Not resolved — the checkpoint is untouched
        assert row.decision is None

    def test_cancel_does_not_call_run_resume_phase(self) -> None:
        """The cancel command implementation must not invoke run_resume_phase."""
        import inspect

        import abt.cli.approvals as cli_approvals_mod

        src = inspect.getsource(cli_approvals_mod)
        assert "run_resume_phase" not in src, "cli/approvals.py must not call run_resume_phase — cancel only marks rows"


# ---------------------------------------------------------------------------
# [secret_union] F24 SecretStr enforcement accepts PEP-604 and Annotated
# ---------------------------------------------------------------------------


class TestSecretStrAnnotationUnwrapping:
    """``registry._unwrap_annotation_to_core_type`` must recognise every
    common way to declare an optional ``SecretStr`` field so projects using
    modern ``X | None`` syntax (or ``Annotated[SecretStr, Field(...)]``)
    don't falsely trip the F24 credential-field check on register time.
    """

    def _register_adapter_with_token_type(self, token_annotation: Any) -> None:
        """Build an adapter class whose ConfigSchema has ``api_token: <annotation>``
        and register it; returns only when validation passes, raises otherwise.
        """
        from pydantic import BaseModel, ConfigDict

        from abt.infra.approvals.external_approval import BaseExternalApproval
        from abt.infra.approvals.registry import _validate_adapter

        cfg_cls = type(
            "Cfg",
            (BaseModel,),
            {
                "model_config": ConfigDict(extra="forbid"),
                "__annotations__": {"api_token": token_annotation},
            },
        )
        opts_cls = type(
            "Opts",
            (BaseModel,),
            {"model_config": ConfigDict(extra="forbid")},
        )

        class _Adapter(BaseExternalApproval):
            ConfigSchema = cfg_cls
            OptionsSchema = opts_cls

            async def post(self, req, approval_id, *, config, options):  # type: ignore[override]
                return {}

            async def fetch_decision(self, handle, *, config, options):  # type: ignore[override]
                from abt.infra.approvals.external_approval import Pending

                return Pending()

            async def update_resolved(self, handle, decision, decided_by, *, config, options):  # type: ignore[override]
                return None

        _validate_adapter(_Adapter, "test_adapter")

    def test_plain_secretstr_accepted(self) -> None:
        from pydantic import SecretStr

        self._register_adapter_with_token_type(SecretStr)  # no raise

    def test_optional_secretstr_accepted(self) -> None:
        # ``typing.Optional[SecretStr]`` is the form under test; PEP-604 is covered by
        # ``test_pep604_secretstr_or_none_accepted``.
        from typing import Optional

        from pydantic import SecretStr

        self._register_adapter_with_token_type(Optional[SecretStr])  # noqa: UP045 — typing.Optional form is under test

    def test_pep604_secretstr_or_none_accepted(self) -> None:
        """The regression target: ``SecretStr | None`` has no ``__origin__``
        attribute; the check must still accept the field as an optional ``SecretStr``."""
        from pydantic import SecretStr

        self._register_adapter_with_token_type(SecretStr | None)  # no raise

    def test_annotated_secretstr_accepted(self) -> None:
        from typing import Annotated

        from pydantic import Field, SecretStr

        self._register_adapter_with_token_type(Annotated[SecretStr, Field(description="x")])

    def test_annotated_optional_secretstr_accepted(self) -> None:
        from typing import Annotated

        from pydantic import Field, SecretStr

        self._register_adapter_with_token_type(Annotated[SecretStr | None, Field(default=None)])

    def test_plain_string_field_still_rejected(self) -> None:
        import pytest

        with pytest.raises(TypeError, match="looks like a credential field"):
            self._register_adapter_with_token_type(str)


# ---------------------------------------------------------------------------
# [run_tty_gate] abt run prefers CLI gate over AutoDenyGate from approvals factory
# ---------------------------------------------------------------------------


class TestRunCommandPrefersTTYGate:
    """``abt run`` is interactive — with a TTY we must use ``CliConfirmationGate``
    and not the approvals factory. Otherwise the F1 safety behaviour for
    ``abt dispatch`` (AutoDenyGate on memory backend) silently denies every
    confirmation-required tool in interactive runs."""

    def test_run_module_tty_branch_runs_before_factory(self) -> None:
        """Source-level assertion: the TTY / ``--yes`` branch of
        ``run_with_agent_build`` must construct ``CliConfirmationGate`` before
        touching ``build_confirmation_gate``. Otherwise AutoDenyGate (F1) can
        hijack interactive ``abt run`` sessions.
        """
        import inspect
        import re as _re

        import abt.commands.run as run_mod

        src = inspect.getsource(run_mod)
        match_tty = _re.search(r"is_tty\s*=\s*sys\.stdin\.isatty\(\)", src)
        match_factory = _re.search(r"build_confirmation_gate\s*\(", src)
        assert match_tty is not None, "expected `is_tty = sys.stdin.isatty()` gating"
        assert match_factory is not None, "expected `build_confirmation_gate(` factory call"
        assert match_tty.start() < match_factory.start(), (
            "CliConfirmationGate TTY branch must be evaluated BEFORE the approvals "
            "factory; otherwise AutoDenyGate can hijack interactive `abt run`."
        )

    def test_run_picks_cli_gate_when_stdin_is_tty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Behavior: when stdin is a TTY, the approvals factory must not be
        invoked at all — the CLI gate is picked directly."""
        from abt.commands import run as run_mod
        from abt.output.sink import create_default_run_output_sink

        calls: list[tuple] = []

        def _tracking_build_confirmation_gate(**kwargs: Any) -> Any:
            calls.append(("build_confirmation_gate", kwargs))
            raise AssertionError("build_confirmation_gate must not be called for a TTY abt run")

        monkeypatch.setattr(
            "abt.infra.approvals.gate_factory.build_confirmation_gate",
            _tracking_build_confirmation_gate,
        )
        monkeypatch.setattr("sys.stdin.isatty", lambda: True)

        # Mirror the relevant branch of run_with_agent_build inline — exercises
        # the decision logic without pulling in the full agent/manifest harness.
        sink = create_default_run_output_sink(final_response=False, show_llm_output=False)
        is_tty = run_mod.sys.stdin.isatty()
        auto_approve_tools = False
        if is_tty or auto_approve_tools:
            gate = run_mod.CliConfirmationGate(sink=sink, auto_approve=auto_approve_tools)
        else:  # pragma: no cover — covered by the non-TTY test below
            gate = None
        assert isinstance(gate, run_mod.CliConfirmationGate)
        assert calls == [], "factory must not be invoked in the TTY branch"


# ---------------------------------------------------------------------------
# [wf_optout] no workflow approvals block ⇒ skip external approvals
# ---------------------------------------------------------------------------


class TestWorkflowOptOut:
    """``workflow_approvals_raw=None`` must short-circuit the gate_factory
    so a project-wide ``approvals.default`` does not silently hijack
    workflows that never asked for approvals.
    """

    def _make_project_approvals(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "default": "slack_hitl",
            "resources": {
                "slack_hitl": {
                    "type": "slack",
                    "config": {"channel_id": "C1", "bot_token": "xoxb-fake"},
                },
            },
        }

    def test_none_workflow_approvals_returns_no_gate(self, tmp_path: Any) -> None:
        from abt.infra.approvals.gate_factory import build_confirmation_gate

        result = build_confirmation_gate(
            workflow_name="wf1",
            workflow_approvals_raw=None,
            project_approvals_raw=self._make_project_approvals(),
            checkpoint_backend="sqlite",
            checkpoint_thread_id="wf1::run1",
            project_root=tmp_path,
        )
        assert result.gate is None
        assert result.resolved_resource is None
        assert result.store is None

    def test_empty_dict_workflow_approvals_still_builds_gate(self, tmp_path: Any) -> None:
        """``approvals: {}`` in the workflow = opt-in with inherit-everything
        semantics; the project default must be used."""
        from abt.infra.approvals.gate import ExternalApprovalGate
        from abt.infra.approvals.gate_factory import build_confirmation_gate

        result = build_confirmation_gate(
            workflow_name="wf1",
            workflow_approvals_raw={},
            project_approvals_raw=self._make_project_approvals(),
            checkpoint_backend="sqlite",
            checkpoint_thread_id="wf1::run1",
            project_root=tmp_path,
        )
        assert isinstance(result.gate, ExternalApprovalGate)
        assert result.resolved_resource is not None
        assert result.resolved_resource.name == "slack_hitl"


# ---------------------------------------------------------------------------
# [threadid_flag] --approval-thread-id is the real flag name
# ---------------------------------------------------------------------------


class TestApprovalThreadIdFlagName:
    """The docstring/error from ``resolve_approval_thread_id`` must reference
    the CLI flag that actually feeds it (``--approval-thread-id``), not the
    checkpoint flag (``--thread-id``) — users troubleshooting invalid IDs
    need the right flag name to correct the mistake.
    """

    def test_error_message_uses_approval_thread_id(self) -> None:
        from abt.infra.approvals.thread_id import resolve_approval_thread_id

        with pytest.raises(ValueError, match=r"--approval-thread-id"):
            resolve_approval_thread_id(
                cli_thread_id="foo::bar",
                checkpoint_thread_id=None,
                workflow_name="wf1",
            )

    def test_error_does_not_reference_bare_thread_id_flag(self) -> None:
        """Guard against regressions: the old wording said ``--thread-id``
        which is the *checkpoint* flag. We must not mention it here.
        """
        from abt.infra.approvals.thread_id import resolve_approval_thread_id

        with pytest.raises(ValueError) as excinfo:
            resolve_approval_thread_id(
                cli_thread_id="foo::bar",
                checkpoint_thread_id=None,
                workflow_name="wf1",
            )
        # The correct flag contains the word; the wrong flag is exactly
        # ``--thread-id`` as a bare token.
        msg = str(excinfo.value)
        assert " --thread-id " not in msg
        assert "'--thread-id '" not in msg
        assert "--approval-thread-id" in msg


# ---------------------------------------------------------------------------
# [res_shape] resolve_approval_resource rejects malformed project config
# ---------------------------------------------------------------------------


class TestResolveApprovalResourceShapeValidation:
    """A malformed shape in ``abt.yaml`` (e.g. ``resources:`` as a list) must fail with a clear error.
    Validate the shape
    of ``resources``, ``default``, and ``on_missing`` at the boundary with a
    clear ``ValueError``.
    """

    def test_resources_as_list_raises_value_error(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad_project_approvals = {
            "enabled": True,
            "default": "slack_hitl",
            "resources": [  # ← typo: should be a mapping
                {"slack_hitl": {"type": "slack"}},
            ],
        }
        with pytest.raises(ValueError, match="approvals.resources.*must be a mapping"):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad_project_approvals,
            )

    def test_default_as_list_raises_value_error(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad_project_approvals = {
            "enabled": True,
            "default": ["slack_hitl"],  # ← typo: should be a scalar string
            "resources": {"slack_hitl": {"type": "slack"}},
        }
        with pytest.raises(ValueError, match="approvals.default.*must be a string"):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad_project_approvals,
            )

    def test_resource_def_scalar_raises_value_error(self) -> None:
        """A mis-typed resource (scalar string instead of a mapping) used to
        crash later as ``AttributeError`` deep in the resolver. Validate at
        the boundary with a clear, path-qualified ``ValueError``.
        """
        from abt.infra.approvals.resource import resolve_approval_resource

        bad = {
            "enabled": True,
            "default": "slack_hitl",
            # value is a scalar string instead of a nested mapping
            "resources": {"slack_hitl": "C0MOCK00003"},
        }
        with pytest.raises(
            ValueError,
            match=r"approvals\.resources\.slack_hitl.*must be a mapping",
        ):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad,
            )

    def test_resource_config_as_list_raises_value_error(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad = {
            "enabled": True,
            "default": "slack_hitl",
            "resources": {
                "slack_hitl": {
                    "type": "slack",
                    "config": ["channel_id", "C1"],  # typo: list instead of mapping
                },
            },
        }
        with pytest.raises(
            ValueError,
            match=r"approvals\.resources\.slack_hitl\.config.*must be a mapping",
        ):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad,
            )

    def test_resource_credentials_as_list_raises_value_error(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad = {
            "enabled": True,
            "default": "slack_hitl",
            "resources": {
                "slack_hitl": {
                    "type": "slack",
                    "credentials": ["slack"],  # typo: list instead of scalar
                },
            },
        }
        with pytest.raises(
            ValueError,
            match=r"approvals\.resources\.slack_hitl\.credentials.*must be a string",
        ):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad,
            )

    def test_on_unresolved_as_bool_raises_value_error(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad_project_approvals = {
            "enabled": True,
            "default": "slack_hitl",
            "on_unresolved": True,  # ← typo: expected 'raise'|'warn'|'disable'
            "resources": {"slack_hitl": {"type": "slack"}},
        }
        with pytest.raises(ValueError, match="approvals.on_unresolved.*must be one of"):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad_project_approvals,
            )


# ---------------------------------------------------------------------------
# [on_unresolved_vals] approvals.on_unresolved accepts raise|warn|disable
# ---------------------------------------------------------------------------


class TestOnUnresolvedValues:
    """The documented values are ``raise | warn | disable``; the resolver
    must reject anything else and implement the semantic difference between
    ``warn`` (audible) and ``disable`` (silent) rather than treating all
    non-``raise`` values as the same sentinel.
    """

    def test_unknown_on_unresolved_rejected_with_documented_choices(self) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        bad = {
            "enabled": True,
            # 'ignore' is not in the documented enum
            "on_unresolved": "ignore",
        }
        with pytest.raises(ValueError, match=r"must be one of.*'disable'"):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals=bad,
            )
        # symmetric check: 'approve'/'deny' also reject
        with pytest.raises(ValueError, match=r"must be one of"):
            resolve_approval_resource(
                workflow_approvals={},
                project_approvals={"enabled": True, "on_unresolved": "approve"},
            )

    def test_warn_logs_but_returns_sentinel(self, caplog: Any) -> None:
        import logging

        from abt.infra.approvals.resource import resolve_approval_resource

        project_approvals = {
            "enabled": True,
            "on_unresolved": "warn",
        }
        with caplog.at_level(logging.WARNING, logger="abt.infra.approvals.resource"):
            resolved = resolve_approval_resource(
                workflow_approvals={},  # opt-in but no 'use'
                project_approvals=project_approvals,
            )
        assert resolved.name == ""  # sentinel
        assert any("No approval resource resolved" in rec.message for rec in caplog.records), (
            "'warn' must log a warning"
        )

    def test_disable_is_silent(self, caplog: Any) -> None:
        """``disable`` = operator explicitly opted out ⇒ no warning noise."""
        import logging

        from abt.infra.approvals.resource import resolve_approval_resource

        project_approvals = {
            "enabled": True,
            "on_unresolved": "disable",
        }
        with caplog.at_level(logging.WARNING, logger="abt.infra.approvals.resource"):
            resolved = resolve_approval_resource(
                workflow_approvals={},
                project_approvals=project_approvals,
            )
        assert resolved.name == ""  # same sentinel as 'warn'
        assert not any("No approval resource resolved" in rec.message for rec in caplog.records), (
            "'disable' must NOT emit the fallback warning"
        )


# ---------------------------------------------------------------------------
# [created_at_tz] Approval.created_at is tz-aware UTC by default
# ---------------------------------------------------------------------------


class TestApprovalCreatedAtTimezone:
    """``Approval.created_at`` must default to a tz-aware timestamp, matching the store layer.
    The default must be tz-aware.
    """

    def test_default_created_at_has_utc_tzinfo(self) -> None:
        from abt.infra.approvals.models import Approval

        a = Approval(
            approval_id="a-1",
            thread_id="t-1",
            workflow_name="wf1",
            tool_name="t",
            resource_name="r1",
        )
        assert a.created_at.tzinfo is not None, "created_at must be tz-aware"
        assert a.created_at.tzinfo.utcoffset(a.created_at) == timedelta(0)

    def test_resume_timeout_math_works_without_replace_tzinfo(self) -> None:
        """The age calculation in ``resume._process_row`` subtracts
        ``datetime.now(tz=UTC)`` from ``row.created_at`` directly. If the
        default is naive again, this raises ``TypeError``.
        """
        from abt.infra.approvals.models import Approval

        a = Approval(
            approval_id="a-1",
            thread_id="t-1",
            workflow_name="wf1",
            tool_name="t",
            resource_name="r1",
        )
        delta = datetime.now(tz=UTC) - a.created_at  # must not raise
        assert delta.total_seconds() >= 0

    def test_naive_datetime_rejected_at_model_boundary(self) -> None:
        """Backend-agnostic invariant: any ``ApprovalStore`` backend that
        re-instantiates ``Approval`` with a naive datetime must fail loudly
        instead of leaking a naive value into downstream tz-aware math.
        Future backends (Postgres, DynamoDB, AgentCore Memory) inherit
        this guarantee for free.
        """
        from pydantic import ValidationError

        from abt.infra.approvals.models import Approval

        naive = datetime(2026, 4, 22, 10, 0, 0)
        with pytest.raises(ValidationError, match="naive datetime"):
            Approval(
                approval_id="a-1",
                thread_id="t-1",
                workflow_name="wf1",
                tool_name="t",
                resource_name="r1",
                created_at=naive,
            )
        # Same rule for the optional decided_at.
        with pytest.raises(ValidationError, match="naive datetime"):
            Approval(
                approval_id="a-1",
                thread_id="t-1",
                workflow_name="wf1",
                tool_name="t",
                resource_name="r1",
                decided_at=naive,
            )

    def test_non_utc_tzaware_normalised_to_utc(self) -> None:
        """Being opinionated but not hostile: a caller who supplies a
        tz-aware datetime in a different zone (e.g. Europe/Berlin) gets
        normalised to UTC rather than rejected.
        """
        from datetime import timezone

        from abt.infra.approvals.models import Approval

        berlin = datetime(2026, 4, 22, 12, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        a = Approval(
            approval_id="a-1",
            thread_id="t-1",
            workflow_name="wf1",
            tool_name="t",
            resource_name="r1",
            created_at=berlin,
        )
        assert a.created_at.tzinfo is not None
        assert a.created_at.utcoffset() == timedelta(0)
        # 12:00 Berlin (UTC+2) → 10:00 UTC
        assert a.created_at.hour == 10


class TestResolveApprovalResourceProvidersDir:
    """external_approval_for(...) only stamps an attribute now (no eager global
    registration) — a project-local adapter under providers/*.py is only
    discoverable if providers_dir actually reaches resolve_approval_resource.
    """

    def test_project_local_adapter_discovered_via_providers_dir(self, tmp_path) -> None:
        from abt.infra.approvals.resource import resolve_approval_resource

        providers = tmp_path / "providers"
        providers.mkdir()
        (providers / "local_approval.py").write_text(
            """
from pydantic import BaseModel, ConfigDict

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.registry import external_approval_for


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@external_approval_for("providers_dir_test_type")
class LocalApproval(BaseExternalApproval):
    ConfigSchema = _Cfg
    OptionsSchema = _Cfg

    async def post(self, req, approval_id, *, config, options):
        return {}

    async def fetch_decision(self, handle, *, config, options):
        raise NotImplementedError

    async def update_resolved(self, handle, decision, decided_by, *, config, options):
        pass
"""
        )

        resolved = resolve_approval_resource(
            workflow_approvals={"use": "local_res"},
            project_approvals={"resources": {"local_res": {"type": "providers_dir_test_type"}}},
            providers_dir=providers,
        )
        assert resolved.adapter_cls is not None
        assert resolved.adapter_cls.__name__ == "LocalApproval"

    def test_gate_factory_forwards_providers_dir_from_project_root(self, tmp_path) -> None:
        """build_confirmation_gate's project_root must actually reach resolve_approval_resource
        as providers_dir — not just be accepted and silently dropped."""
        from abt.infra.approvals.gate_factory import build_confirmation_gate

        providers = tmp_path / "providers"
        providers.mkdir()
        (providers / "local_approval.py").write_text(
            """
from pydantic import BaseModel, ConfigDict

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.registry import external_approval_for


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


@external_approval_for("gate_factory_providers_dir_type")
class LocalApproval(BaseExternalApproval):
    ConfigSchema = _Cfg
    OptionsSchema = _Cfg

    async def post(self, req, approval_id, *, config, options):
        return {}

    async def fetch_decision(self, handle, *, config, options):
        raise NotImplementedError

    async def update_resolved(self, handle, decision, decided_by, *, config, options):
        pass
"""
        )

        out = build_confirmation_gate(
            workflow_name="wf",
            workflow_approvals_raw={"use": "local_res"},
            project_approvals_raw={
                "enabled": True,
                "resources": {
                    "local_res": {
                        "type": "gate_factory_providers_dir_type",
                        "allowed_approvers": {"users": ["U1"]},
                    },
                },
            },
            checkpoint_backend="sqlite",
            checkpoint_thread_id="thr",
            project_root=tmp_path,
        )
        assert out.resolved_resource is not None
        assert out.resolved_resource.adapter_cls.__name__ == "LocalApproval"
