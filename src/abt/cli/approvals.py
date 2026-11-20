"""``abt approvals`` subcommand group — list, show, poll, resume, cancel (rendering only; see abt.commands.approvals)."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import rich_click as click

from abt.cli._options import common_project_options
from abt.cli._ui import error, info, plain, warn
from abt.commands import approvals as approvals_cmd
from abt.exceptions import AbtError
from abt.infra.approvals.models import ApprovalStatus
from abt.project_root import require_project_root


@contextmanager
def _exit_on_error() -> Iterator[None]:
    try:
        yield
    except AbtError as exc:
        error(str(exc))
        sys.exit(exc.exit_code)


def _root(kwargs: dict[str, object]) -> Path:
    return require_project_root(str(kwargs.get("project_root") or "."))


@click.group("approvals")
def _approvals_cmd() -> None:
    """Manage pending external-approval requests for `abt dispatch` runs."""


_STATUS_CHOICES = [s.value for s in ApprovalStatus]


@_approvals_cmd.command("list")
@click.option("--thread-id", default=None, help="Filter by thread_id.")
@click.option("--agent", default=None, help="Filter by the name in the AGENT column (the dispatched workflow).")
@click.option(
    "--status",
    default=None,
    type=click.Choice(_STATUS_CHOICES, case_sensitive=False),
    help="Filter by status (case-insensitive).",
)
@common_project_options
def _list_cmd(thread_id: str | None, agent: str | None, status: str | None, **kwargs: object) -> None:
    """List approval requests (all or filtered)."""
    rows = approvals_cmd.list_approvals(_root(kwargs), thread_id=thread_id, agent=agent, status=status)
    if not rows:
        info("No approvals found.")
        return

    plain(f"{'ID':<26} {'STATUS':<12} {'AGENT':<20} {'TOOL':<24} {'RESOURCE':<18} {'CREATED':<20}")
    plain("-" * 120)
    for r in rows:
        badge = ""
        if r.status.value == "orphaned":
            badge = " [orphaned]"
        elif not r.handle:
            badge = " [handle_state=missing]"
        plain(
            f"{r.approval_id:<26} {r.status.value + badge:<12} {r.workflow_name:<20} "
            f"{r.tool_name:<24} {r.resource_name:<18} {str(r.created_at)[:19]:<20}"
        )


@_approvals_cmd.command("show")
@click.argument("approval_id")
@common_project_options
def _show_cmd(approval_id: str, **kwargs: object) -> None:
    """Show details for one approval request."""
    with _exit_on_error():
        row = approvals_cmd.get_approval(_root(kwargs), approval_id)

    plain(f"approval_id:    {row.approval_id}")
    plain(f"status:         {row.status.value}")
    plain(f"agent:          {row.workflow_name}")
    plain(f"tool:           {row.tool_name}")
    plain(f"resource:       {row.resource_name} ({row.resource_type})")
    plain(f"thread_id:      {row.thread_id}")
    plain(f"prompt_index:   {row.prompt_index}")
    plain(f"created_at:     {row.created_at}")
    plain(f"decided_at:     {row.decided_at}")
    plain(f"decided_by:     {row.decided_by}")
    plain(f"decision:       {row.decision.value if row.decision else '—'}")
    plain(f"handle:         {row.handle}")
    plain(f"config_hash:    {row.config_hash[:16]}…" if row.config_hash else "config_hash:    —")


@_approvals_cmd.command("poll")
@click.argument("approval_id")
@common_project_options
def _poll_cmd(approval_id: str, target: str | None, profiles_dir: str | None, **kwargs: object) -> None:
    """Manually trigger one fetch_decision cycle (low-latency nudge)."""
    with _exit_on_error():
        out = asyncio.run(
            approvals_cmd.poll_approval(_root(kwargs), approval_id, target=target, profiles_dir=profiles_dir)
        )
    messages: dict[str, Callable[[], None]] = {
        "not_pending": lambda: info(f"Approval {approval_id!r} is {out.approval.status.value}, nothing to poll."),
        "no_handle": lambda: error(f"Approval {approval_id!r} has no handle — provider post may have failed."),
        "decided": lambda: info(
            f"Decision: {'approved' if out.approved else 'denied'} by {out.decided_by!r}. "
            "Run 'abt dispatch' again to resume."
        ),
        "pending": lambda: info("Still pending — no decision from provider."),
    }
    messages[out.state]()


@_approvals_cmd.command("resume")
@click.argument("approval_id")
@click.option("--approve", "action", flag_value="approve", help="Approve the request.")
@click.option("--deny", "action", flag_value="deny", help="Deny the request.")
@click.option(
    "--by",
    required=True,
    help="Identity recorded as the decider (email, user_id); not checked against allowed_approvers.",
)
@common_project_options
def _resume_cmd(approval_id: str, action: str | None, by: str, **kwargs: object) -> None:
    """Force a decision on an approval (primary recovery path for orphans)."""
    if not action:
        error("Specify --approve or --deny.")
        sys.exit(1)
    with _exit_on_error():
        out = approvals_cmd.decide_approval(_root(kwargs), approval_id, approve=action == "approve", by=by)

    row = out.approval
    if out.already_resolved:
        warn(
            f"Already {row.decision.value if row.decision else 'resolved'} by "
            f"{row.decided_by!r} at {row.decided_at}; nothing to do."
        )
    elif out.won:
        info(
            f"Approval {approval_id!r} {out.decision.value} by {by!r}. Decision recorded; re-run "
            f"`abt dispatch -s {row.workflow_name}` with the same --thread-id as the paused run to apply it."
        )
    else:
        warn(f"CAS failed — approval may have been resolved concurrently. Check 'abt approvals show {approval_id}'.")


@_approvals_cmd.command("cancel")
@click.option("--thread-id", required=False, default=None, help="Cancel all pending approvals for a thread_id.")
@click.argument("approval_id", required=False, default=None)
@click.option(
    "--keep-checkpoint",
    is_flag=True,
    default=False,
    help="Suppress the reminder about the dangling checkpoint after cancel.",
)
@common_project_options
def _cancel_cmd(
    thread_id: str | None,
    approval_id: str | None,
    keep_checkpoint: bool,
    **kwargs: object,
) -> None:
    """Cancel pending approval(s).

    Marks rows as cancelled in the approval store.  The dangling LangGraph
    checkpoint is NOT automatically resumed — to resume it with a denial, run
    `abt dispatch` again (which triggers the resume phase) or use
    `abt approvals resume --deny`.  Use `--keep-checkpoint` to silence the
    reminder message if you intend to leave the checkpoint abandoned.
    """
    with _exit_on_error():
        cancelled = approvals_cmd.cancel_approvals(_root(kwargs), approval_id=approval_id, thread_id=thread_id)

    if not cancelled:
        info("No pending approvals to cancel.")
        return
    for aid in cancelled:
        info(f"Cancelled {aid}")

    if not keep_checkpoint:
        warn(
            "Rows cancelled. The checkpoint is still live — run 'abt dispatch' again "
            "(or 'abt approvals resume --deny') to resume the graph with a denial. "
            "Pass --keep-checkpoint to suppress this message."
        )
