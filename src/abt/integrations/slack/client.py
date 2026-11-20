"""Shared Slack Web API client and credential resolution."""

from __future__ import annotations

import re
from typing import Any

# What the model should do about a Slack error code; the bare code alone ("channel_not_found") gives it nothing to act on.
_ERROR_HINTS: dict[str, str] = {
    "not_in_channel": "the bot is not a member; invite it with /invite @<bot name> in that channel, then retry",
    "channel_not_found": "no such conversation visible to the bot; check the id, and invite the bot if the channel is private",
    "thread_not_found": "no message with that thread_ts in this channel; take both values from one search hit or permalink",
    "missing_scope": "the token lacks a scope; add it under OAuth & Permissions in the Slack app and reinstall the app",
    "invalid_auth": "the token is not valid; check slack.bot_token in profiles.yaml",
    "not_authed": "no token was sent; check slack.bot_token in profiles.yaml",
    "token_revoked": "the token was revoked; reinstall the app and update profiles.yaml",
    "token_expired": "the token expired; rotate it and update profiles.yaml",
    "account_inactive": "the token belongs to a deactivated app or workspace",
    "ratelimited": "Slack is rate limiting this app; do not retry in a loop, answer with what you have or try again later",
    "is_archived": "the channel is archived and cannot be posted to",
    "msg_too_long": "the message is over Slack's 40,000 character limit; split it",
    "restricted_action": "a workspace policy stops the bot from doing this here",
    "no_permission": "the bot may not do this here; make sure it is a member of the conversation",
    "user_not_found": "no such user",
    "invalid_cursor": "the cursor is stale or wrong; restart without one",
}


def require_bot_token(creds: dict[str, str], *, context: str) -> str:
    token = str(creds.get("bot_token", "") or "").strip()
    if not token:
        raise ValueError(
            f"{context}: credentials must include 'bot_token'. "
            "Add a 'slack' namespace under credentials: in profiles.yaml."
        )
    return token


def optional_user_token(creds: dict[str, str]) -> str:
    """The user token (``xoxp-``) that ``search.messages`` requires; empty when none is configured."""
    return str(creds.get("user_token", "") or "").strip()


def slack_client(token: str) -> Any:
    try:
        from slack_sdk import WebClient
    except ImportError as exc:
        raise ImportError(
            "Slack integration requires the 'slack_sdk' package. Install with: uv pip install 'abt-core[slack] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    return WebClient(token=token)


def slack_api_error_type() -> type[Exception]:
    """``SlackApiError``, or ``Exception`` when ``slack_sdk`` is not installed (``slack_client`` reports that)."""
    try:
        from slack_sdk.errors import SlackApiError
    except ImportError:
        return Exception
    return SlackApiError


def _response_field(exc: Any, key: str) -> str:
    resp = getattr(exc, "response", None)
    if resp is None or not hasattr(resp, "get"):
        return ""
    try:
        return str(resp.get(key, "") or "")
    except Exception:
        return ""


def slack_error_code(exc: Any) -> str:
    """Extract the raw Slack API error code (e.g. ``thread_not_found``) from a ``SlackApiError``-like exception."""
    resp = getattr(exc, "response", None)
    if resp is None:
        return "unknown"
    if isinstance(resp, dict):
        return str(resp.get("error", "unknown") or "unknown")
    if hasattr(resp, "get"):
        try:
            return str(resp.get("error", "unknown") or "unknown")
        except Exception:
            return str(resp)
    return str(resp)


def format_slack_error(exc: Any, *, context: str) -> str:
    err = slack_error_code(exc)
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp else None
    retry: str | None = None
    if headers is not None:
        try:
            retry = headers.get("Retry-After") if hasattr(headers, "get") else None
        except Exception:
            pass
    suffix = f" (Retry-After: {retry}s)" if retry else ""
    needed = _response_field(exc, "needed")
    detail = f" Needed scope: {needed}." if needed and err == "missing_scope" else ""
    hint = _ERROR_HINTS.get(err)
    return f"{context}: {err}{suffix}" + (f". Hint: {hint}.{detail}" if hint else "")


# One users.info call per distinct id; a long thread must not turn into dozens of calls.
_MAX_NAME_LOOKUPS = 20
_USER_ID = re.compile(r"[UW][A-Z0-9]+")


def resolve_user_names(client: Any, user_ids: list[str]) -> dict[str, str]:
    """Display names for *user_ids*; ids that cannot be resolved are left out.

    Best effort on purpose: ``users.info`` needs the ``users:read`` scope, which a bot installed for reading
    messages often lacks, and a missing name must never fail the read it decorates.
    """
    names: dict[str, str] = {}
    # Placeholders such as "unknown" or "bot:B1" are not Slack user ids and would only earn a user_not_found.
    real = [u for u in dict.fromkeys(user_ids) if _USER_ID.fullmatch(u)]
    for user_id in real[:_MAX_NAME_LOOKUPS]:
        try:
            user = (client.users_info(user=user_id) or {}).get("user") or {}
            profile = user.get("profile") or {}
            name = str(profile.get("display_name") or user.get("real_name") or user.get("name") or "").strip()
        except Exception as exc:
            # A token-wide failure repeats for every remaining id.
            if slack_error_code(exc) in {"missing_scope", "ratelimited", "invalid_auth", "not_authed"}:
                break
            continue
        if name:
            names[user_id] = name
    return names
