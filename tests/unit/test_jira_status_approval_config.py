"""Config and options validation for the Jira status-based approval provider.

Covers:
- Pydantic validator: approve_status == deny_status raises at instantiation.
- Options schema: extra fields forbidden.
- Config schema: extra fields forbidden.
- ``jira_client`` ImportError surface (via _common).
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from abt.adapters.jira.approvals_status import (
    JiraStatusApprovalConfig,
    JiraStatusApprovalOptions,
)

# ---------------------------------------------------------------------------
# JiraStatusApprovalOptions validation
# ---------------------------------------------------------------------------


class TestOptionsValidation:
    def test_approve_and_deny_same_status_raises(self) -> None:
        """E6 — compile-time guard: same status for approve and deny is ambiguous."""
        with pytest.raises(ValidationError, match="approve_status and deny_status must be different"):
            JiraStatusApprovalOptions(approve_status="Done", deny_status="Done")

    def test_case_insensitive_collision_also_raises(self) -> None:
        """The validator is case-insensitive — 'done' and 'Done' collide."""
        with pytest.raises(ValidationError, match="must be different"):
            JiraStatusApprovalOptions(approve_status="done", deny_status="Done")

    def test_different_statuses_accepted(self) -> None:
        opts = JiraStatusApprovalOptions(approve_status="Approved", deny_status="Rejected")
        assert opts.approve_status == "Approved"
        assert opts.deny_status == "Rejected"

    def test_default_options_are_valid(self) -> None:
        opts = JiraStatusApprovalOptions()
        assert opts.approve_status == "Done"
        assert opts.deny_status == "Won't Do"
        assert opts.issue_type == "Task"
        assert opts.labels == []
        assert opts.components == []
        assert opts.assignee is None
        assert opts.priority is None
        assert opts.sprint == "none"
        assert opts.initial_status_warn is True

    def test_sprint_rejects_invalid_value(self) -> None:
        with pytest.raises(ValidationError):
            JiraStatusApprovalOptions(sprint="next")  # type: ignore[arg-type]

    def test_sprint_accepts_active(self) -> None:
        opts = JiraStatusApprovalOptions(sprint="active")
        assert opts.sprint == "active"

    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            JiraStatusApprovalOptions(unknown_field="x")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# JiraStatusApprovalConfig validation
# ---------------------------------------------------------------------------


class TestConfigValidation:
    def test_extra_fields_forbidden(self) -> None:
        with pytest.raises(ValidationError):
            JiraStatusApprovalConfig(  # type: ignore[call-arg]
                server="https://x",
                email="bot@x",
                api_token=SecretStr("t"),
                project="OPS",
                unknown="y",
            )

    def test_api_token_is_secret_str(self) -> None:
        cfg = JiraStatusApprovalConfig(
            server="https://x",
            email="bot@x",
            api_token=SecretStr("my-token"),
            project="OPS",
        )
        # SecretStr must not leak the value via str().
        assert "my-token" not in str(cfg)
        assert cfg.api_token.get_secret_value() == "my-token"

    def test_url_username_aliases_accepted(self) -> None:
        """The ``atlassian`` credentials namespace uses ``url`` / ``username``
        instead of ``server`` / ``email``.  Both must be accepted so a single
        credential block works for sources, exposures, *and* approvals."""
        cfg = JiraStatusApprovalConfig.model_validate(
            {
                "url": "https://org.atlassian.net",
                "username": "svc@org.com",
                "api_token": "tok",
                "project": "OPS",
            }
        )
        assert cfg.server == "https://org.atlassian.net"
        assert cfg.email == "svc@org.com"


# ---------------------------------------------------------------------------
# jira_client ImportError surface (shared helper in _common)
# ---------------------------------------------------------------------------
