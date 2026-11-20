"""Shared Jira helpers used by both approval providers.

Both ``approvals_comment`` and ``approvals_status`` import from this module
so that authentication, author detection, wiki rendering, resolution
comment construction, and group expansion stay in one place.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator

from abt.infra.approvals.models import ApprovalDecision
from abt.infra.approvals.tool_args import (
    MAX_DISPLAY_CHARS,
    ToolArgsTooLargeError,
    render_tool_args_json,
    tool_args_hash,
)
from abt.integrations.atlassian.client import confluence_base_url
from abt.integrations.atlassian.client import jira_client as _shared_jira_client
from abt.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

_log = get_logger(__name__)

_ZERO_WIDTH_SPACE = "\u200b"


# ---------------------------------------------------------------------------
# Shared config schema (both Jira providers use identical credentials)
# ---------------------------------------------------------------------------


class JiraApprovalConfigBase(BaseModel):
    """Resource-level config — Jira auth + project targeting.

    Accepts both the canonical field names (``server``, ``email``) and the
    aliases used by the shared ``atlassian`` credentials namespace in
    ``profiles.yaml`` (``url``, ``username``), so a single credential block
    works for sources, exposures, *and* approvals without duplication.

    ``api_token`` must be a ``SecretStr`` so it is never persisted.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    server: str = Field(validation_alias=AliasChoices("server", "url"))
    """Jira site URL (e.g. ``https://your-org.atlassian.net``).
    Also accepted as ``url``, the key used in the shared ``atlassian`` credentials namespace."""

    email: str = Field(validation_alias=AliasChoices("email", "username"))
    """Bot/service account email for basic auth.
    Also accepted as ``username``, the key used in the shared ``atlassian`` credentials namespace."""

    api_token: SecretStr
    """Jira API token.  Required.  Never persisted to disk."""

    project: str
    """Jira project key where approval issues are created (e.g. ``OPS``)."""

    @field_validator("server")
    @classmethod
    def _strip_wiki_suffix(cls, value: str) -> str:
        """``server``/``url`` is shared with Confluence, which tolerates a trailing ``/wiki``."""
        return confluence_base_url(value)


# ---------------------------------------------------------------------------
# Jira client factory
# ---------------------------------------------------------------------------


def jira_client(config: JiraApprovalConfigBase) -> Any:
    """Return an authenticated ``JIRA`` client for an approval provider's *config*."""
    credentials = {"url": config.server, "username": config.email, "api_token": config.api_token.get_secret_value()}
    client, _url = _shared_jira_client(credentials, context="jira approval")
    return client


# ---------------------------------------------------------------------------
# Author helpers
# ---------------------------------------------------------------------------


def is_bot_account(author: Any) -> bool:
    """Return True when *author* looks like a Jira bot/app account.

    Jira Cloud sets ``accountType="app"`` for service accounts and automation
    rules.  Filtering these out ensures that automated transitions or
    comment-posting cannot self-approve a workflow.
    """
    account_type = str(getattr(author, "accountType", "") or "").lower()
    return account_type == "app"


async def own_account_ids(make_client: Callable[[], Any]) -> set[str]:
    """Return the identifiers the approval credentials authenticate as.

    ``accountType`` is ``atlassian`` for an API-token user, so :func:`is_bot_account` cannot spot the adapter's
    own account; the poll choke point rejects deciders equal to these ids instead. Building the client and the
    ``/myself`` call both block, so they run off the event loop. Jira Server/DC has no ``accountId``: its
    ``name`` and ``key`` (the ids :func:`account_id` reports there) and ``emailAddress`` stand in. ``displayName``
    is deliberately excluded: it is not unique and anyone can set it. Raises when nothing identifies the account,
    so the caller fails closed instead of guarding nothing.
    """
    import asyncio

    def lookup() -> set[str]:
        me = make_client().myself()
        if not isinstance(me, dict):
            return set()
        return {
            v.strip()
            for k in ("accountId", "name", "key", "emailAddress")
            if isinstance(v := me.get(k), str) and v.strip()
        }

    ids = await asyncio.get_running_loop().run_in_executor(None, lookup)
    if not ids:
        raise RuntimeError("Jira /myself returned no accountId, name, key or emailAddress")
    return ids


def account_id(author: Any) -> str:
    """Return the author's stable id: ``accountId`` (Cloud), else ``name`` / ``key`` (Server/DC), else displayName."""
    for attr in ("accountId", "name", "key"):
        value = str(getattr(author, attr, "") or "").strip()
        if value:
            return value
    name = str(getattr(author, "displayName", "") or "").strip()
    return name or "unknown"


# ---------------------------------------------------------------------------
# Wiki rendering
# ---------------------------------------------------------------------------


def render_tool_args_wiki(tool_args: dict[str, Any], *, truncate: bool = False) -> str:
    """Render *tool_args* as a Jira wiki code block (pretty-printed JSON) plus the stored args hash.

    Approval requests never truncate: args too large to show in full raise
    :class:`~abt.infra.approvals.tool_args.ToolArgsTooLargeError`, which the gate turns into a denial.
    ``truncate=True`` is for the audit comment written after the decision.
    """
    if not tool_args:
        return "_(no arguments)_"
    text = _defang_code_macros(render_tool_args_json(tool_args, truncate=truncate))
    # Truncated text already ends in a notice of up to ~80 chars; only defanging can push it past the limit again.
    if len(text) > MAX_DISPLAY_CHARS + (80 if truncate else 0):
        # Defanging inserts a character per ``{code`` / ``{noformat``, so the size is measured on what is posted.
        if not truncate:
            raise ToolArgsTooLargeError(
                f"tool args are {len(text)} chars once rendered for Jira (limit {MAX_DISPLAY_CHARS}) and cannot be "
                f"shown in full to the approver (args hash {tool_args_hash(tool_args)})"
            )
        text = text[:MAX_DISPLAY_CHARS] + "\n…(truncated)"
    return f"{{code:json}}\n{text}\n{{code}}\n_Arguments hash:_ {{{{{tool_args_hash(tool_args)}}}}}"


#: Jira's limit for an issue description or comment, in characters.
JIRA_TEXT_LIMIT = 32_767


def ensure_fits_jira(body: str, tool_args: dict[str, Any]) -> None:
    """Raise the clear too-large error when the final *body* would be rejected by Jira at post time."""
    if len(body) > JIRA_TEXT_LIMIT:
        raise ToolArgsTooLargeError(
            f"the approval request is {len(body)} chars (Jira limit {JIRA_TEXT_LIMIT}) and cannot show the tool args "
            f"in full, so the call is denied instead of approved unseen (args hash {tool_args_hash(tool_args)})"
        )


def _defang_code_macros(text: str) -> str:
    """Stop args text from closing the code macro: a ``{code}`` inside it would let args forge text after it."""
    return re.sub(r"\{(?=(?:code|noformat))", "{" + _ZERO_WIDTH_SPACE, text, flags=re.IGNORECASE)


# ---------------------------------------------------------------------------
# Decider formatting
# ---------------------------------------------------------------------------


def _looks_like_account_id(s: str) -> bool:
    """Return True if *s* matches Jira Cloud's ``<digits>:<uuid>`` accountId.

    Service accounts use the same shape (``5b10ac8d…`` flat hex on older
    sites is also accepted to be safe).  This is a syntactic check only —
    the API will silently render the mention as raw text if the id is
    unknown, so a false positive is harmless.
    """
    if ":" in s:
        prefix, _, rest = s.partition(":")
        return prefix.isdigit() and bool(rest)
    # Older Atlassian Cloud accountIds were a 24-char hex string.
    return len(s) == 24 and all(c in "0123456789abcdef" for c in s.lower())


def format_decider(decided_by: str) -> str:
    """Render *decided_by* for a Jira wiki comment.

    When *decided_by* looks like a Jira Cloud ``accountId``, emit the
    ``[~accountid:…]`` mention syntax so the comment renders the user's
    display name.  Otherwise fall back to monospace so it is still visually
    distinct.
    """
    s = (decided_by or "").strip()
    if not s:
        return "_(unknown)_"
    if _looks_like_account_id(s):
        return f"[~accountid:{s}]"
    return f"{{{{{s}}}}}"


# ---------------------------------------------------------------------------
# Resolution comment
# ---------------------------------------------------------------------------


def build_resolution_comment(
    handle: dict,
    decision: ApprovalDecision,
    decided_by: str,
) -> str:
    """Return a Jira wiki-markup body for the resolution comment.

    Restates tool + args + workflow + agent + approval_id alongside the
    verdict so that the comment itself serves as an audit record.
    """
    approved = decision == ApprovalDecision.approved
    verb = "\u2705 Approved" if approved else "\u274c Denied"
    decider = format_decider(decided_by)

    workflow_name = str(handle.get("workflow_name", "") or "")
    agent_name = str(handle.get("agent_name", "") or "")
    tool_name = str(handle.get("tool_name", "") or "")
    tool_args = handle.get("tool_args") or {}
    approval_id = str(handle.get("approval_id", "") or "")

    lines: list[str] = [
        f"h3. {verb} by {decider}",
        "",
        "The abt workflow has been notified and will resume (or abort) accordingly.",
        "",
        "h4. Resolved request",
        "",
    ]
    if workflow_name:
        lines.append(f"*Workflow:* {{{{{workflow_name}}}}}")
    if agent_name:
        lines.append(f"*Agent:* {{{{{agent_name}}}}}")
    if tool_name:
        lines.append(f"*Tool:* {{{{{tool_name}}}}}")
    if approval_id:
        lines.append(f"*Approval ID:* {{{{{approval_id}}}}}")
    lines += [
        "",
        "*Arguments:*",
        render_tool_args_wiki(tool_args if isinstance(tool_args, dict) else {}, truncate=True),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Group expansion (shared by both Jira approval providers)
# ---------------------------------------------------------------------------


async def resolve_jira_groups(
    identity: str,
    *,
    server: str,
    email: str,
    api_token: str,
) -> set[str]:
    """Return Jira group names the *identity* (accountId) belongs to.

    Uses ``GET /rest/api/3/user/groups``.  Falls back to an empty set on any
    error so callers enforce fail-closed authorization on top of it.
    """
    import httpx

    base = server.rstrip("/")
    url = f"{base}/rest/api/3/user/groups"

    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.get(
                url,
                params={"accountId": identity},
                auth=(email, api_token),
                headers={"Accept": "application/json"},
            )
        resp.raise_for_status()
        raw = resp.json()
    except Exception:
        _log.debug("resolve_jira_groups failed for %s", identity, exc_info=True)
        return set()

    groups: set[str] = set()
    for g in raw or []:
        name = g.get("name") or g.get("groupId") or ""
        if name:
            groups.add(name)
    return groups


# ---------------------------------------------------------------------------
# User identity resolution (shared by both Jira approval providers)
# ---------------------------------------------------------------------------


def _find_account_id_in_candidates(
    value: str,
    candidates: list[dict],
    auth_domain: str,
) -> str:
    """Match *value* against *candidates* and return the single matching accountId.

    This is the pure matching step of account-id resolution — no I/O.

    Matching rules
    --------------
    - If *value* contains ``@``: exact case-insensitive match on ``emailAddress``.
    - Otherwise: exact match on the local-part of ``emailAddress``, but only when
      the candidate's email domain equals *auth_domain* (prevents cross-org
      collisions like ``alice`` matching ``alice@vendor.com`` when the bot is
      ``bot@your-org.com``).

    Raises
    ------
    ValueError
        No match, or multiple matches.  Either case produces an actionable message.
    """
    input_lower = value.lower()
    matches: list[dict] = []

    for candidate in candidates:
        candidate_email = (candidate.get("emailAddress") or "").strip().lower()
        if "@" in value:
            if candidate_email == input_lower:
                matches.append(candidate)
        else:
            if candidate_email and auth_domain:
                local_part, _, candidate_domain = candidate_email.rpartition("@")
                if local_part == input_lower and candidate_domain == auth_domain:
                    matches.append(candidate)

    if len(matches) == 1:
        return matches[0]["accountId"]

    if len(matches) > 1:
        account_ids = ", ".join(m["accountId"] for m in matches)
        raise ValueError(
            f"resolve_jira_account_id: {value!r} matched multiple Jira accounts"
            f" ({account_ids}); use a full email address or a raw accountId to"
            " avoid ambiguity."
        )

    raise ValueError(
        f"resolve_jira_account_id: could not resolve {value!r} to a Jira accountId."
        " Use the full email address (e.g. 'alice@your-org.com') or a raw"
        " accountId (e.g. '712020:…')."
    )


async def resolve_jira_account_id(
    value: str,
    *,
    client: Any,
    auth_domain: str,
) -> str:
    """Resolve *value* to a Jira accountId using an existing ``jira.JIRA`` client.

    If *value* already looks like an accountId (``712020:…``) it is returned
    unchanged without any API call.  Otherwise ``client.search_users`` is called
    in a thread executor (the ``jira`` library is synchronous) and the result is
    matched via :func:`_find_account_id_in_candidates`.

    Using the caller's jira client ensures the same session/proxy configuration
    is shared across all Jira calls made by ``post()``.

    Parameters
    ----------
    value:
        Email address, username (local-part), or raw Jira accountId.
    client:
        An already-constructed ``jira.JIRA`` instance.
    auth_domain:
        The domain portion of the bot's auth email (e.g. ``"your-org.com"``).
        Used to gate local-part matching and prevent cross-domain collisions.

    Raises
    ------
    ValueError
        When the identity cannot be resolved to exactly one account.
    """
    import asyncio

    if _looks_like_account_id(value):
        return value

    loop = asyncio.get_running_loop()
    try:
        raw_users = await loop.run_in_executor(None, lambda: client.search_users(query=value, maxResults=50))
    except Exception as exc:
        raise ValueError(f"resolve_jira_account_id: Jira search_users failed for {value!r}: {exc}") from exc

    candidates = [
        {
            "accountId": getattr(u, "accountId", None) or "",
            "emailAddress": getattr(u, "emailAddress", None) or "",
        }
        for u in raw_users
        if getattr(u, "accountId", None)
    ]
    return _find_account_id_in_candidates(value, candidates, auth_domain)


# ---------------------------------------------------------------------------
# User alias resolution (shared by both Jira approval providers)
# ---------------------------------------------------------------------------


async def resolve_jira_user_aliases(
    account_id_value: str,
    *,
    server: str,
    email: str,
    api_token: str,
) -> set[str]:
    """Return alternative identifiers for a Jira *account_id_value*.

    Queries ``GET /rest/api/3/user?accountId=…`` and returns a set containing
    stable user identifiers: ``emailAddress`` (if present) plus the local part
    of the email (``alice.smith`` from ``alice.smith@example.com``).
    Falls back to an empty set on any error.

    We intentionally do *not* include ``displayName`` because it is not
    guaranteed unique and could allow unintended authorization.
    """
    import httpx

    base = server.rstrip("/")
    url = f"{base}/rest/api/3/user"

    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp = await http.get(
                url,
                params={"accountId": account_id_value},
                auth=(email, api_token),
                headers={"Accept": "application/json"},
            )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        _log.debug("resolve_jira_user_aliases failed for %s", account_id_value, exc_info=True)
        return set()

    aliases: set[str] = set()
    auth_domain = ""
    if "@" in email:
        auth_domain = email.rsplit("@", 1)[1].strip().lower()

    user_email = (data.get("emailAddress") or "").strip()
    if user_email:
        aliases.add(user_email)
        if "@" in user_email and auth_domain:
            local_part, user_domain = user_email.rsplit("@", 1)
            if local_part and user_domain.strip().lower() == auth_domain:
                aliases.add(local_part)
    return aliases


# ---------------------------------------------------------------------------
# Sprint assignment (shared by both Jira approval providers)
# ---------------------------------------------------------------------------


async def assign_to_active_sprint(
    server: str,
    email: str,
    api_token: str,
    project_key: str,
    issue_key: str,
) -> None:
    """Best-effort: find the project's active sprint and move the issue into it.

    Uses the Jira Agile REST endpoints via ``httpx`` (no private JIRA-client
    attributes).  If anything fails (no board, no active sprint, permission
    error), the ticket is simply left without a sprint.
    """
    import httpx

    base = server.rstrip("/")
    auth = (email, api_token)
    headers = {"Accept": "application/json", "Content-Type": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=10.0) as http:
            boards_resp = await http.get(
                f"{base}/rest/agile/1.0/board",
                params={"projectKeyOrId": project_key, "type": "scrum"},
                auth=auth,
                headers=headers,
            )
            boards_resp.raise_for_status()
            board_values = boards_resp.json().get("values") or []
            if not board_values:
                _log.debug(
                    "assign_to_active_sprint: no scrum board for project %s; skipping.",
                    project_key,
                )
                return

            board_id = board_values[0]["id"]

            sprints_resp = await http.get(
                f"{base}/rest/agile/1.0/board/{board_id}/sprint",
                params={"state": "active"},
                auth=auth,
                headers=headers,
            )
            sprints_resp.raise_for_status()
            sprint_values = sprints_resp.json().get("values") or []
            if not sprint_values:
                _log.debug(
                    "assign_to_active_sprint: no active sprint on board %s; skipping.",
                    board_id,
                )
                return

            sprint_id = sprint_values[0]["id"]

            assign_resp = await http.post(
                f"{base}/rest/agile/1.0/sprint/{sprint_id}/issue",
                json={"issues": [issue_key]},
                auth=auth,
                headers=headers,
            )
            assign_resp.raise_for_status()

        _log.debug("assign_to_active_sprint: assigned %s to sprint %s.", issue_key, sprint_id)
    except Exception as exc:
        _log.warning(
            "assign_to_active_sprint: failed to assign %s to active sprint (%s); ticket created but not in any sprint.",
            issue_key,
            exc,
        )


__all__ = [
    "JIRA_TEXT_LIMIT",
    "JiraApprovalConfigBase",
    "account_id",
    "assign_to_active_sprint",
    "build_resolution_comment",
    "ensure_fits_jira",
    "format_decider",
    "is_bot_account",
    "jira_client",
    "own_account_ids",
    "render_tool_args_wiki",
    "resolve_jira_account_id",
    "resolve_jira_groups",
    "resolve_jira_user_aliases",
]
