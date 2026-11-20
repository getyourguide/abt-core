"""Regression tests for ACL coercion in :mod:`abt.infra.approvals.resource`.

The original ``_build_authorized_approvers`` accepted any value because it
used ``list(raw.get("users") or [])``. A YAML typo such as::

    allowed_approvers:
      users: U_ALICE   # missing leading dash

silently became ``["U", "_", "A", "L", "I", "C", "E"]``: pydantic happily
validated that as ``list[str]`` and the ACL fell to fail-closed at runtime
without any explanation. These tests pin down the strict shape so the bad
config raises at load time with a clear error.
"""

from __future__ import annotations

import pytest

from abt.infra.approvals.models import AuthorizedApprovers
from abt.infra.approvals.resource import (
    _build_authorized_approvers,
    _coerce_id_list,
    resolve_approval_resource,
)

# ---------------------------------------------------------------------------
# _coerce_id_list — happy paths
# ---------------------------------------------------------------------------


class TestCoerceIdListHappy:
    def test_none_returns_empty_list(self) -> None:
        assert _coerce_id_list(None, field="users", context="ctx") == []

    def test_empty_list_passes_through(self) -> None:
        assert _coerce_id_list([], field="users", context="ctx") == []

    def test_list_of_strings_preserved(self) -> None:
        assert _coerce_id_list(["U_ALICE", "U_BOB"], field="users", context="ctx") == ["U_ALICE", "U_BOB"]

    def test_tuple_of_strings_normalised_to_list(self) -> None:
        # YAML rarely emits tuples, but we accept any sequence-like for symmetry.
        assert _coerce_id_list(("U_ALICE",), field="users", context="ctx") == ["U_ALICE"]


# ---------------------------------------------------------------------------
# _coerce_id_list — bad shapes (the bug being fixed)
# ---------------------------------------------------------------------------


class TestCoerceIdListRejectsBadShapes:
    def test_rejects_bare_string_with_actionable_hint(self) -> None:
        """The classic bug: ``users: U_ALICE`` (forgot the dash).

        We must NOT silently splat the string into characters; we must raise
        with a hint pointing at the missing dash.
        """
        with pytest.raises(ValueError) as exc_info:
            _coerce_id_list("U_ALICE", field="users", context="resources.slack")
        msg = str(exc_info.value)
        assert "must be a list of strings" in msg
        assert "got str" in msg
        assert "U_ALICE" in msg
        # Hint nudges the user toward the YAML fix.
        assert "- U_ALICE" in msg
        assert "resources.slack.users" in msg

    def test_rejects_bytes(self) -> None:
        with pytest.raises(ValueError, match="must be a list of strings"):
            _coerce_id_list(b"U_ALICE", field="users", context="ctx")

    def test_rejects_dict(self) -> None:
        with pytest.raises(ValueError, match="must be a list of strings"):
            _coerce_id_list({"id": "U_ALICE"}, field="users", context="ctx")

    def test_rejects_int(self) -> None:
        with pytest.raises(ValueError, match="must be a list of strings"):
            _coerce_id_list(42, field="users", context="ctx")

    def test_rejects_non_string_items_inside_list(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _coerce_id_list(["U_ALICE", 123], field="users", context="ctx")
        msg = str(exc_info.value)
        assert "users[1]" in msg
        assert "got int" in msg

    def test_rejects_empty_string_items(self) -> None:
        # Empty/whitespace-only ids are useless and almost certainly a bug.
        with pytest.raises(ValueError, match="non-empty string"):
            _coerce_id_list(["", "U_ALICE"], field="users", context="ctx")

        with pytest.raises(ValueError, match="non-empty string"):
            _coerce_id_list(["   "], field="users", context="ctx")


# ---------------------------------------------------------------------------
# _build_authorized_approvers
# ---------------------------------------------------------------------------


class TestBuildAuthorizedApprovers:
    def test_none_returns_empty(self) -> None:
        out = _build_authorized_approvers(None)
        assert isinstance(out, AuthorizedApprovers)
        assert out.users == []
        assert out.groups == []

    def test_empty_dict_returns_empty(self) -> None:
        out = _build_authorized_approvers({})
        assert out.users == []
        assert out.groups == []

    def test_list_of_strings_normalised(self) -> None:
        out = _build_authorized_approvers({"users": ["U_ALICE"], "groups": ["sre"]})
        assert out.users == ["U_ALICE"]
        assert out.groups == ["sre"]

    def test_rejects_top_level_non_dict(self) -> None:
        # ``allowed_approvers: "U_ALICE"`` (typed as scalar, not a mapping).
        with pytest.raises(ValueError, match="must be a mapping"):
            _build_authorized_approvers("U_ALICE")  # type: ignore[arg-type]

    def test_rejects_users_as_scalar_string(self) -> None:
        # ``users: "U_ALICE"`` (typed as scalar, not a list) must be rejected.
        with pytest.raises(ValueError) as exc_info:
            _build_authorized_approvers({"users": "U_ALICE"})
        assert "users" in str(exc_info.value)
        assert "list of strings" in str(exc_info.value)

    def test_rejects_groups_as_scalar_string(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _build_authorized_approvers({"groups": "mock-oncall"})
        assert "groups" in str(exc_info.value)

    def test_context_label_propagates_into_error(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _build_authorized_approvers(
                {"users": "U_ALICE"},
                context="resources.slack_default.allowed_approvers",
            )
        assert "resources.slack_default.allowed_approvers.users" in str(exc_info.value)


# ---------------------------------------------------------------------------
# End-to-end through resolve_approval_resource — exercises both call sites.
# ---------------------------------------------------------------------------


class TestResolveApprovalResourceWithBadAcl:
    """The two call sites of _build_authorized_approvers — resource-level
    and workflow-level — must surface the typed error to the caller."""

    def _project_with_resource(self, allowed: dict) -> dict:
        return {
            "resources": {
                "slack_default": {
                    "type": "slack",
                    "config": {
                        "channel_id": "C1",
                        "bot_token": "{{ env_var('SLACK_BOT_TOKEN', 'x') }}",
                    },
                    "allowed_approvers": allowed,
                }
            },
            "default": "slack_default",
        }

    def test_resource_level_scalar_users_raises(self) -> None:
        proj = self._project_with_resource({"users": "U_ALICE"})
        with pytest.raises(ValueError) as exc_info:
            resolve_approval_resource(workflow_approvals=None, project_approvals=proj)
        # Context contains the resource name so the operator knows where to look.
        assert "resources.slack_default.allowed_approvers.users" in str(exc_info.value)

    def test_workflow_level_scalar_groups_raises(self) -> None:
        proj = self._project_with_resource({"users": ["U_ALICE"]})
        wf = {"use": "slack_default", "allowed_approvers": {"groups": "sre"}}
        with pytest.raises(ValueError) as exc_info:
            resolve_approval_resource(workflow_approvals=wf, project_approvals=proj)
        assert "workflow.approvals.allowed_approvers.groups" in str(exc_info.value)

    def test_workflow_level_well_formed_acl_resolves(self) -> None:
        """Sanity check: well-formed configs still resolve fine after the new
        validation layer."""
        proj = self._project_with_resource({"users": ["U_RES"]})
        wf = {
            "use": "slack_default",
            "allowed_approvers": {"users": ["U_WF"], "groups": ["sre"]},
        }
        out = resolve_approval_resource(workflow_approvals=wf, project_approvals=proj)
        # Workflow approvers replace resource approvers (per the documented
        # precedence in docs/build/approvals.md).
        assert out.allowed_approvers.users == ["U_WF"]
        assert out.allowed_approvers.groups == ["sre"]
