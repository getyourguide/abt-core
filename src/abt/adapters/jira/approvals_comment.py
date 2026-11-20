"""JiraCommentExternalApproval — comment-based external-approval provider for Jira.

Approval flow:
  1. ``post()``: creates a Jira issue (or sub-task if ``parent_issue_key`` is
     set) describing the approval request.  Returns a handle with ``issue_key``.
  2. ``fetch_decision()``: pages through the issue's comments looking for a
     comment body that starts with ``/abt-approve`` or ``/abt-deny``
     (case-insensitive, leading whitespace stripped).  Bot/app accounts are
     filtered out so an automated reply cannot auto-approve.
     Returns the commenter's ``accountId`` as ``decided_by``.
  3. ``update_resolved()``: adds a resolution comment summarising the outcome
     so the Jira issue is not left ambiguous.

Register in ``abt.yaml`` approvals block::

    approvals:
      resources:
        jira_approvals:
          type: jira-comment
          config:
            server: https://your-org.atlassian.net
            email: bot@your-org.com
            project: OPS
          credentials:
            api_token: "ATATT..."

``SecretStr`` keeps api_token out of the store.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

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
    from collections.abc import Awaitable, Callable

    from abt.contracts.confirmation import ConfirmationRequest

log = get_logger(__name__)

_APPROVE_CMD = "/abt-approve"
_DENY_CMD = "/abt-deny"


class JiraCommentApprovalConfig(JiraApprovalConfigBase):
    """Comment-based provider config — inherits auth + project from base."""


class JiraCommentApprovalOptions(BaseModel):
    """Per-workflow runtime options — issue shape tweaks, no secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    parent_issue_key: str | None = None
    """If set, creates a sub-task under this issue instead of a standalone task."""

    issue_type: str = "Task"
    """Jira issue type name.  Use ``"Sub-task"`` when ``parent_issue_key`` is set."""

    labels: list[str] = Field(default_factory=list)
    """Labels to attach to the created issue.  Useful for filtering."""

    components: list[str] = Field(default_factory=list)
    """Component *names* to set on the created issue."""

    assignee: str | None = None
    """Jira ``accountId`` to assign the ticket to.  ``None`` leaves it unassigned."""

    priority: str | None = None
    """Priority *name* (e.g. ``High``, ``Medium``).  ``None`` uses the project default."""

    sprint: Literal["none", "active"] = "none"
    """``"active"`` assigns the ticket to the board's current active sprint."""

    max_comments_per_poll: int = Field(default=100, ge=1)
    """How many comments to fetch per poll request (Jira ``maxResults``).
    Must be ≥ 1; a value of 0 or less would make the paging loop non-terminating."""


@external_approval_for("jira-comment")
class JiraCommentExternalApproval(BaseExternalApproval):
    """Jira comment-based approval provider.

    The approver signals their decision by posting a comment on the approval
    issue whose first line starts with ``/abt-approve`` or ``/abt-deny``.
    See ``type: jira-status`` for the alternative status-transition mode.
    """

    ConfigSchema = JiraCommentApprovalConfig
    OptionsSchema = JiraCommentApprovalOptions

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
        config: JiraCommentApprovalConfig,
        options: JiraCommentApprovalOptions,
    ) -> dict:
        """Create a Jira issue for the approval request; return handle with issue_key."""
        import asyncio

        api_token = config.api_token.get_secret_value()
        client = _jira_client(config)

        summary, description = _build_issue_content(req, approval_id)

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
                raise ValueError(f"jira-comment: invalid 'assignee' option — {exc}") from exc
            fields["assignee"] = {"accountId": assignee_id}
        if options.priority:
            fields["priority"] = {"name": options.priority}
        if options.parent_issue_key:
            fields["parent"] = {"key": options.parent_issue_key}

        loop = asyncio.get_running_loop()
        issue = await loop.run_in_executor(None, lambda: client.create_issue(fields=fields))

        if options.sprint == "active":
            await _assign_to_active_sprint(config.server, config.email, api_token, config.project, issue.key)
        return {
            "issue_key": issue.key,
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
        config: JiraCommentApprovalConfig,
        options: JiraCommentApprovalOptions,
    ) -> ApprovalPollResult:
        """Return the first ``/abt-approve`` or ``/abt-deny`` comment from any non-bot author."""

        async def anyone(_identity: str) -> bool:
            return True

        return await self.fetch_authorized_decision(handle, config=config, options=options, is_authorized=anyone)

    async def fetch_authorized_decision(
        self,
        handle: dict,
        *,
        config: JiraCommentApprovalConfig,
        options: JiraCommentApprovalOptions,
        is_authorized: Callable[[str], Awaitable[bool]],
    ) -> ApprovalPollResult:
        """Scan comments for /abt-approve or /abt-deny; filter bot accounts.

        Commands from authors that fail ``is_authorized`` are skipped so they
        cannot shadow an approver's later comment.  Pages through comments using
        ``max_comments_per_poll`` so large issues are not silently truncated.
        """
        import asyncio

        issue_key = handle.get("issue_key", "")
        if not issue_key:
            log.warning("JiraCommentExternalApproval.fetch_decision: handle missing issue_key")
            return ApprovalPollResult.pending()

        client = _jira_client(config)
        page_size = options.max_comments_per_poll

        loop = asyncio.get_running_loop()
        start_at = 0
        while True:
            try:
                # Use the comments() paginated endpoint directly.
                page = await loop.run_in_executor(
                    None,
                    lambda s=start_at: client.comments(issue_key, start_at=s, max_results=page_size),
                )
            except Exception:
                log.exception("JiraCommentExternalApproval: comment fetch failed; returning pending")
                return ApprovalPollResult.pending()

            comments = list(page) if page else []
            for comment in comments:
                author = comment.author
                # skip bot/app accounts
                if _is_bot_account(author):
                    continue

                body = str(getattr(comment, "body", "") or "").strip()
                first_line = body.splitlines()[0] if body else ""
                normalized = _strip_wiki_inline_markers(first_line).lower()
                aid = _account_id(author)

                if normalized.startswith(_APPROVE_CMD):
                    approved = True
                elif normalized.startswith(_DENY_CMD):
                    approved = False
                else:
                    continue
                if await is_authorized(aid):
                    return ApprovalPollResult.decided(approved=approved, decided_by=aid)

            # If fewer results than page_size, we've seen all comments.
            if len(comments) < page_size:
                break
            start_at += page_size

        return ApprovalPollResult.pending()

    # ------------------------------------------------------------------
    # update_resolved
    # ------------------------------------------------------------------

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: JiraCommentApprovalConfig,
        options: JiraCommentApprovalOptions | None,
    ) -> None:
        """Add a resolution comment so the Jira issue is not left ambiguous."""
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
        config: JiraCommentApprovalConfig,
        options: JiraCommentApprovalOptions,
    ) -> None:
        """Render the issue body up front so oversized args fail before anything is posted."""
        _build_issue_content(req, approval_id)

    # ------------------------------------------------------------------
    # own_identities (self-approval guard)
    # ------------------------------------------------------------------

    async def own_identities(self, *, config: JiraCommentApprovalConfig, options: BaseModel) -> set[str]:
        """The identity behind the adapter's credentials, so it can never approve its own request.

        ``poll`` caches the result per process; this raises when it cannot be resolved (``poll`` then skips decisions).
        """
        return await _own_account_ids(lambda: _jira_client(config))

    # ------------------------------------------------------------------
    # resolve_groups (optional: Jira group membership expansion)
    # ------------------------------------------------------------------

    async def resolve_groups(self, identity: str, *, config: JiraCommentApprovalConfig) -> set[str]:
        """Return Jira group names the identity (accountId) belongs to."""
        return await _resolve_jira_groups(
            identity,
            server=config.server,
            email=config.email,
            api_token=config.api_token.get_secret_value(),
        )

    async def resolve_user_identities(self, identity: str, *, config: JiraCommentApprovalConfig) -> set[str]:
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
# Helpers (comment-provider-specific)
# ---------------------------------------------------------------------------


def _strip_wiki_inline_markers(line: str) -> str:
    """Strip Jira wiki inline-formatting wrappers from *line*.

    Reviewers frequently type ``/abt-approve`` (or ``/abt-deny``) as the first
    word of a comment.  Jira's rich-text editor sees the leading slash as the
    start of a code/monospace span and wraps the whole token in ``{{…}}`` —
    so the wiki body comes back as ``{{/abt-approve}}``.  We strip a small set
    of inline wrappers (``{ } * _ `` `` `` `` ` `` and surrounding whitespace)
    so the command is still recognised.  Block-level wrappers (``{noformat}``,
    ``{code}``) are left alone — those legitimately mean the user did not
    intend a command.
    """
    s = line.strip()
    while s and s[0] in "{*_`":
        s = s[1:]
    while s and s[-1] in "}*_`":
        s = s[:-1]
    return s.strip()


def _build_issue_content(
    req: ConfirmationRequest,
    approval_id: str,
) -> tuple[str, str]:
    """Return (summary, description) for the Jira issue."""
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
        "Reply to this issue with one of the following commands on the first line of your comment:",
        "",
        "* {{/abt-approve}} — approve the tool call and resume the workflow",
        "* {{/abt-deny}} — deny the tool call (workflow will handle rejection)",
        "",
        "Only authorised approvers will be accepted; all others are ignored.",
    ]
    description = "\n".join(lines)
    _ensure_fits_jira(description, tool_args)
    return summary, description
