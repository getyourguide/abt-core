"""JiraStatusExternalApproval — status-transition-based external-approval provider for Jira.

Approval flow:
  1. ``post()``: creates a standalone Jira ticket describing the approval
     request and the required status transitions.  Returns a handle with
     ``issue_key`` and ``initial_status``.
  2. ``fetch_decision()``: reads the current issue status.  If it matches
     ``approve_status`` (default ``"Done"``) or ``deny_status`` (default
     ``"Won't Do"``), walks the changelog to find the human who performed the
     transition — bot/app accounts are filtered out.
  3. ``update_resolved()``: adds a resolution comment so the ticket is not
     left without an explanation.

Register in ``abt.yaml`` approvals block::

    approvals:
      resources:
        jira_board_hitl:
          type: jira-status
          credentials: atlassian
          config:
            server: https://your-org.atlassian.net  # or ``url``
            email: bot@your-org.com                 # or ``username``
            project: OPS
          allowed_approvers:
            users:
              - "712020:your-jira-account-id"

Per-workflow options::

    approvals:
      use: jira_board_hitl
      options:
        approve_status: "Approved"
        deny_status: "Rejected"
        issue_type: "Task"
        labels: [abt, hitl]

See ``type: jira-comment`` for the alternative comment-command mode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from abt.adapters.jira._common import JiraApprovalConfigBase
from abt.adapters.jira._common import account_id as _account_id
from abt.adapters.jira._common import assign_to_active_sprint as _assign_to_active_sprint
from abt.adapters.jira._common import build_resolution_comment as _build_resolution_comment
from abt.adapters.jira._common import ensure_fits_jira as _ensure_fits_jira
from abt.adapters.jira._common import format_decider as _format_decider
from abt.adapters.jira._common import is_bot_account as _is_bot_account
from abt.adapters.jira._common import jira_client as _jira_client
from abt.adapters.jira._common import own_account_ids as _own_account_ids
from abt.adapters.jira._common import render_tool_args_wiki as _render_tool_args_wiki
from abt.adapters.jira._common import resolve_jira_account_id as _resolve_jira_account_id
from abt.adapters.jira._common import resolve_jira_groups as _resolve_jira_groups
from abt.adapters.jira._common import resolve_jira_user_aliases as _resolve_jira_user_aliases
from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.models import ApprovalDecision, ApprovalPollResult
from abt.infra.approvals.registry import external_approval_for
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.contracts.confirmation import ConfirmationRequest

log = get_logger(__name__)


class JiraStatusApprovalConfig(JiraApprovalConfigBase):
    """Status-based provider config — inherits auth + project from base."""


class JiraStatusApprovalOptions(BaseModel):
    """Per-workflow runtime options — status names, issue shape, assignment.

    Status names are matched **case-insensitively** against
    ``issue.fields.status.name`` so localised Jira instances work without
    needing to configure exact casing.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    approve_status: str = "Done"
    """Ticket status that signals approval (case-insensitive match).  Default: ``Done``."""

    deny_status: str = "Won't Do"
    """Ticket status that signals denial (case-insensitive match).  Default: ``Won't Do``."""

    issue_type: str = "Task"
    """Jira issue type name for the created approval ticket."""

    labels: list[str] = Field(default_factory=list)
    """Labels to attach to the created issue.  Useful for board filtering."""

    components: list[str] = Field(default_factory=list)
    """Component *names* to set on the created issue.  Useful when a board's
    filter scopes by component (e.g. ``Data Platform``)."""

    assignee: str | None = None
    """Jira ``accountId`` to assign the ticket to.  ``None`` (default) leaves
    it unassigned.  Use the accountId (e.g. ``712020:…``), not the display name."""

    priority: str | None = None
    """Priority *name* (e.g. ``High``, ``Medium``).  ``None`` uses the project default."""

    sprint: Literal["none", "active"] = "none"
    """``"active"`` assigns the ticket to the board's current active sprint via
    the Jira Agile API.  ``"none"`` (default) skips sprint assignment.  Requires
    the bot account to have Jira Software access on the target project."""

    initial_status_warn: bool = True
    """Log a WARNING when the ticket is created in a status that already matches
    ``approve_status`` or ``deny_status``.  This catches common misconfiguration
    (e.g. ``approve_status: "To Do"`` on a project where new tickets start in
    "To Do") without blocking the flow."""

    @model_validator(mode="after")
    def _approve_deny_must_differ(self) -> JiraStatusApprovalOptions:
        """Raise at validation time if ``approve_status`` and ``deny_status``
        are the same (case-insensitively).  A single transition would satisfy
        both branches, making the decision ambiguous."""
        if self.approve_status.casefold() == self.deny_status.casefold():
            raise ValueError(
                f"approve_status and deny_status must be different; both are {self.approve_status!r} (case-insensitive)"
            )
        return self


@external_approval_for("jira-status")
class JiraStatusExternalApproval(BaseExternalApproval):
    """Jira status-transition-based approval provider.

    The approver signals their decision by moving the approval ticket to a
    configured board status rather than posting a comment.  This mode is
    better suited to teams who manage approvals as board columns and do not
    want to learn a slash-command grammar.

    See ``type: jira-comment`` for the comment-command alternative.
    """

    ConfigSchema = JiraStatusApprovalConfig
    OptionsSchema = JiraStatusApprovalOptions

    def format_decided_by(self, decided_by: str) -> str:
        """Render Jira accountIds as ``[~accountid:…]`` mentions."""
        return _format_decider(decided_by)

    # ------------------------------------------------------------------
    # post
    # ------------------------------------------------------------------

    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: JiraStatusApprovalConfig,
        options: JiraStatusApprovalOptions,
    ) -> dict:
        """Create a standalone Jira ticket; return handle with issue_key + initial_status."""
        import asyncio

        api_token = config.api_token.get_secret_value()
        client = _jira_client(config)

        summary, description = _build_status_issue_content(req, approval_id, options)

        fields: dict[str, Any] = {
            "project": {"key": config.project},
            "summary": summary,
            "description": description,
            "issuetype": {"name": options.issue_type},
        }
        if options.labels:
            fields["labels"] = list(options.labels)
        if options.components:
            fields["components"] = [{"name": c} for c in options.components]
        if options.assignee:
            try:
                auth_domain = config.email.rsplit("@", 1)[1].strip().lower() if "@" in config.email else ""
                assignee_id = await _resolve_jira_account_id(options.assignee, client=client, auth_domain=auth_domain)
            except ValueError as exc:
                raise ValueError(f"jira-status: invalid 'assignee' option — {exc}") from exc
            fields["assignee"] = {"accountId": assignee_id}
        if options.priority:
            fields["priority"] = {"name": options.priority}

        loop = asyncio.get_running_loop()
        issue = await loop.run_in_executor(None, lambda: client.create_issue(fields=fields))

        if options.sprint == "active":
            await _assign_to_active_sprint(config.server, config.email, api_token, config.project, issue.key)

        # Best-effort initial-status fetch.  If this fails (transient 503,
        # throttling) we MUST still return a handle so the freshly-created
        # ticket is not orphaned in Jira: the gate would otherwise mark the
        # approval failed and the ticket would have no abt-side record
        # tying it back.  ``fetch_decision`` does not depend on
        # ``initial_status`` — it only drives the WARN check below.
        initial_status = ""
        try:
            created_issue = await loop.run_in_executor(
                None,
                lambda: client.issue(issue.key, fields="status"),
            )
            initial_status = str(getattr(getattr(created_issue.fields, "status", None), "name", "") or "")
        except Exception as exc:
            log.warning(
                "JiraStatusExternalApproval: created %s but initial-status fetch failed (%s); "
                "skipping initial_status_warn check.",
                issue.key,
                exc,
            )

        if options.initial_status_warn and initial_status:
            cf = initial_status.casefold()
            if cf == options.approve_status.casefold() or cf == options.deny_status.casefold():
                log.warning(
                    "JiraStatusExternalApproval: ticket %s was created with status %r "
                    "which already matches approve_status=%r or deny_status=%r — "
                    "it may be decided immediately on the first poll.  "
                    "Check your Jira project's default status or adjust options.approve_status / deny_status.",
                    issue.key,
                    initial_status,
                    options.approve_status,
                    options.deny_status,
                )

        return {
            "issue_key": issue.key,
            "initial_status": initial_status,
            "workflow_name": req.metadata.get("workflow_name", "") if req.metadata else "",
            "agent_name": req.agent_name or "",
            "tool_name": req.tool_name or "",
            "tool_args": dict(req.tool_args or {}),
            "approval_id": approval_id,
        }

    # ------------------------------------------------------------------
    # fetch_decision
    # ------------------------------------------------------------------

    async def fetch_decision(
        self,
        handle: dict,
        *,
        config: JiraStatusApprovalConfig,
        options: JiraStatusApprovalOptions,
    ) -> ApprovalPollResult:
        """Poll the ticket status; walk the changelog for a human transition."""
        import asyncio

        issue_key = handle.get("issue_key", "")
        if not issue_key:
            log.warning("JiraStatusExternalApproval.fetch_decision: handle missing issue_key")
            return ApprovalPollResult.pending()

        client = _jira_client(config)

        loop = asyncio.get_running_loop()
        try:
            issue = await loop.run_in_executor(
                None,
                lambda: client.issue(issue_key, expand="changelog", fields="status"),
            )
        except Exception:
            log.exception("JiraStatusExternalApproval: issue fetch failed; returning pending")
            return ApprovalPollResult.pending()

        status_name = str(getattr(getattr(issue.fields, "status", None), "name", "") or "")
        approve_cf = options.approve_status.casefold()
        deny_cf = options.deny_status.casefold()
        status_cf = status_name.casefold()

        if status_cf != approve_cf and status_cf != deny_cf:
            return ApprovalPollResult.pending()

        approved = status_cf == approve_cf

        # Walk the changelog (newest first) to find the MOST RECENT transition
        # into the current status.  We only inspect that single history entry —
        # falling back to an older human transition would be wrong when the
        # decisive (most recent) move was made by a bot/automation.
        changelog = getattr(issue, "changelog", None)
        histories = list(getattr(changelog, "histories", []) or [])
        histories.reverse()  # newest first

        _not_found = object()
        decisive_history: Any = _not_found
        for history in histories:
            items = list(getattr(history, "items", []) or [])
            for item in items:
                field = str(getattr(item, "field", "") or "").lower()
                to_str = str(getattr(item, "toString", "") or "")
                if field == "status" and to_str.casefold() == status_cf:
                    decisive_history = history
                    break
            if decisive_history is not _not_found:
                break

        if decisive_history is _not_found:
            log.warning(
                "JiraStatusExternalApproval: ticket %s has status %r but no "
                "transition into that status was found in the changelog.  "
                "Returning pending.  "
                "If a Jira automation moved the issue, move it by hand or change the rule.",
                issue_key,
                status_name,
            )
            return ApprovalPollResult.pending()

        decisive_author = getattr(decisive_history, "author", None)
        if decisive_author is None or _is_bot_account(decisive_author):
            log.warning(
                "JiraStatusExternalApproval: ticket %s status %r was last set by "
                "a bot/app account or an account with no author info (%s); "
                "returning pending — a human must perform the transition.  "
                "Check your Jira automations.",
                issue_key,
                status_name,
                _account_id(decisive_author) if decisive_author else "unknown",
            )
            return ApprovalPollResult.pending()

        return ApprovalPollResult.decided(approved=approved, decided_by=_account_id(decisive_author))

    # ------------------------------------------------------------------
    # update_resolved
    # ------------------------------------------------------------------

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: JiraStatusApprovalConfig,
        options: JiraStatusApprovalOptions | None,
    ) -> None:
        """Add a resolution comment so the ticket audit trail is complete."""
        import asyncio

        issue_key = handle.get("issue_key", "")
        if not issue_key:
            return

        client = _jira_client(config)

        body = _build_resolution_comment(handle, decision, decided_by)

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, lambda: client.add_comment(issue_key, body))

    async def validate_request(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: JiraStatusApprovalConfig,
        options: JiraStatusApprovalOptions,
    ) -> None:
        """Render the issue body up front so oversized args fail before anything is posted."""
        _build_status_issue_content(req, approval_id, options)

    # ------------------------------------------------------------------
    # own_identities (self-approval guard)
    # ------------------------------------------------------------------

    async def own_identities(self, *, config: JiraStatusApprovalConfig, options: BaseModel) -> set[str]:
        """The identity behind the adapter's credentials, so it can never approve its own request.

        ``poll`` caches the result per process; this raises when it cannot be resolved (``poll`` then skips decisions).
        """
        return await _own_account_ids(lambda: _jira_client(config))

    # ------------------------------------------------------------------
    # resolve_groups (Jira group membership expansion)
    # ------------------------------------------------------------------

    async def resolve_groups(self, identity: str, *, config: JiraStatusApprovalConfig) -> set[str]:
        """Return Jira group names the identity (accountId) belongs to."""
        return await _resolve_jira_groups(
            identity,
            server=config.server,
            email=config.email,
            api_token=config.api_token.get_secret_value(),
        )

    async def resolve_user_identities(self, identity: str, *, config: JiraStatusApprovalConfig) -> set[str]:
        """Return email and username aliases for a Jira accountId.

        Delegates to :func:`resolve_jira_user_aliases` which returns the
        ``emailAddress`` and (domain-gated) local-part of the email.
        ``displayName`` is intentionally excluded — it is not guaranteed unique.
        """
        return await _resolve_jira_user_aliases(
            identity,
            server=config.server,
            email=config.email,
            api_token=config.api_token.get_secret_value(),
        )


# ---------------------------------------------------------------------------
# Helpers (status-provider-specific)
# ---------------------------------------------------------------------------


def _build_status_issue_content(
    req: ConfirmationRequest,
    approval_id: str,
    options: JiraStatusApprovalOptions,
) -> tuple[str, str]:
    """Return (summary, description) for the status-based approval ticket.

    The description tells the approver to transition the ticket rather than
    post a comment, and reflects the runtime-configured status names.
    """
    wf = req.metadata.get("workflow_name", "") if req.metadata else ""
    agent = req.agent_name or ""
    tool = req.tool_name or ""
    tool_args = req.tool_args or {}
    thread_id = req.metadata.get("thread_id", "") if req.metadata else ""
    short_id = approval_id[:12]

    summary = f"[abt] Approval request — {tool or 'tool'} ({short_id})"

    lines = [
        "h2. abt Approval Request",
        "",
        f"*Approval ID:* {{{{{approval_id}}}}}",
    ]
    if wf:
        lines.append(f"*Workflow:* {{{{{wf}}}}}")
    if agent:
        lines.append(f"*Agent:* {{{{{agent}}}}}")
    lines.append(f"*Tool:* {{{{{tool}}}}}")
    if thread_id:
        lines.append(f"*Source:* {{{{{thread_id}}}}}")
    lines += [
        "",
        "h3. Arguments",
        "",
        _render_tool_args_wiki(tool_args),
        "",
        "h3. How to respond",
        "",
        "Transition this ticket to the appropriate status:",
        "",
        f"* *{options.approve_status}* — approve the tool call and resume the workflow",
        f"* *{options.deny_status}* — deny the tool call (workflow will handle rejection)",
        "",
        "Only authorised approvers will be accepted; all others are ignored.",
        "Do not post a comment with ``/abt-approve`` — this ticket uses status transitions, not comments.",
    ]
    description = "\n".join(lines)
    _ensure_fits_jira(description, tool_args)
    return summary, description
