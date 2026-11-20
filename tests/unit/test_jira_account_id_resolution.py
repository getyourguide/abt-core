"""Unit tests for :func:`resolve_jira_account_id` and :func:`_find_account_id_in_candidates`.

Covers:
- accountId passthrough (no search_users call).
- Exact email match among multiple candidates.
- Local-part (username) match, domain-gated.
- Unresolved input raises ValueError with an actionable message.
- Ambiguous input (multiple exact matches) raises ValueError.
- search_users failure raises ValueError.
- Cross-domain local-part collision is rejected.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from abt.adapters.jira._common import _find_account_id_in_candidates, resolve_jira_account_id

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_AUTH_DOMAIN = "example.com"

_USER_ALICE: dict[str, Any] = {"accountId": "712020:alice-uuid", "emailAddress": "alice@example.com"}
_USER_BOB: dict[str, Any] = {"accountId": "712020:bob-uuid", "emailAddress": "bob@example.com"}
_USER_ALICE_OTHER_DOMAIN: dict[str, Any] = {
    "accountId": "712020:alice-other-uuid",
    "emailAddress": "alice@other-org.com",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _user_obj(account_id: str, email: str) -> MagicMock:
    """Build a mock jira User object with the given accountId and emailAddress."""
    u = MagicMock()
    u.accountId = account_id
    u.emailAddress = email
    return u


def _jira_client_returning(*users: MagicMock) -> MagicMock:
    """Return a mock jira client whose search_users returns *users*."""
    client = MagicMock()
    client.search_users.return_value = list(users)
    return client


# ===========================================================================
# _find_account_id_in_candidates — pure matching, no I/O
# ===========================================================================


class TestFindAccountIdInCandidates:
    def test_exact_email_match(self) -> None:
        result = _find_account_id_in_candidates("alice@example.com", [_USER_ALICE, _USER_BOB], _AUTH_DOMAIN)
        assert result == "712020:alice-uuid"

    def test_email_match_case_insensitive(self) -> None:
        result = _find_account_id_in_candidates("ALICE@EXAMPLE.COM", [_USER_ALICE], _AUTH_DOMAIN)
        assert result == "712020:alice-uuid"

    def test_username_match_same_domain(self) -> None:
        result = _find_account_id_in_candidates("alice", [_USER_ALICE], _AUTH_DOMAIN)
        assert result == "712020:alice-uuid"

    def test_username_cross_domain_rejected(self) -> None:
        with pytest.raises(ValueError, match="could not resolve"):
            _find_account_id_in_candidates("alice", [_USER_ALICE_OTHER_DOMAIN], _AUTH_DOMAIN)

    def test_username_ignored_when_no_email_on_candidate(self) -> None:
        no_email = {"accountId": "712020:noemail-uuid", "emailAddress": ""}
        with pytest.raises(ValueError, match="could not resolve"):
            _find_account_id_in_candidates("alice", [no_email], _AUTH_DOMAIN)

    def test_multiple_email_matches_raises(self) -> None:
        dup = {**_USER_ALICE, "accountId": "712020:alice-dup"}
        with pytest.raises(ValueError, match="matched multiple"):
            _find_account_id_in_candidates("alice@example.com", [_USER_ALICE, dup], _AUTH_DOMAIN)

    def test_empty_candidates_raises(self) -> None:
        with pytest.raises(ValueError, match="could not resolve"):
            _find_account_id_in_candidates("alice@example.com", [], _AUTH_DOMAIN)

    def test_no_matching_candidate_raises(self) -> None:
        with pytest.raises(ValueError, match="could not resolve"):
            _find_account_id_in_candidates("alice@example.com", [_USER_BOB], _AUTH_DOMAIN)

    def test_error_message_includes_input_value(self) -> None:
        with pytest.raises(ValueError) as exc_info:
            _find_account_id_in_candidates("unknown@example.com", [], _AUTH_DOMAIN)
        assert "unknown@example.com" in str(exc_info.value)

    def test_ambiguous_error_includes_both_account_ids(self) -> None:
        dup = {**_USER_ALICE, "accountId": "712020:alice-dup"}
        with pytest.raises(ValueError) as exc_info:
            _find_account_id_in_candidates("alice@example.com", [_USER_ALICE, dup], _AUTH_DOMAIN)
        msg = str(exc_info.value)
        assert "712020:alice-uuid" in msg
        assert "712020:alice-dup" in msg


# ===========================================================================
# resolve_jira_account_id — async wrapper over the jira client
# ===========================================================================


@pytest.mark.asyncio
async def test_account_id_passthrough_colon_format_no_search() -> None:
    """Raw accountIds are returned immediately; search_users is never called."""
    value = "712020:00000000-0000-0000-0000-000000000005"
    client = _jira_client_returning()
    result = await resolve_jira_account_id(value, client=client, auth_domain=_AUTH_DOMAIN)
    assert result == value
    client.search_users.assert_not_called()


@pytest.mark.asyncio
async def test_email_resolved_via_search_users() -> None:
    client = _jira_client_returning(
        _user_obj("712020:alice-uuid", "alice@example.com"),
        _user_obj("712020:bob-uuid", "bob@example.com"),
    )
    result = await resolve_jira_account_id("alice@example.com", client=client, auth_domain=_AUTH_DOMAIN)
    assert result == "712020:alice-uuid"
    client.search_users.assert_called_once_with(query="alice@example.com", maxResults=50)


@pytest.mark.asyncio
async def test_username_resolved_via_search_users() -> None:
    client = _jira_client_returning(_user_obj("712020:alice-uuid", "alice@example.com"))
    result = await resolve_jira_account_id("alice", client=client, auth_domain="example.com")
    assert result == "712020:alice-uuid"


@pytest.mark.asyncio
async def test_search_users_exception_raises_value_error() -> None:
    client = MagicMock()
    client.search_users.side_effect = RuntimeError("connection refused")
    with pytest.raises(ValueError, match="search_users failed"):
        await resolve_jira_account_id("alice@example.com", client=client, auth_domain=_AUTH_DOMAIN)


@pytest.mark.asyncio
async def test_no_match_raises_value_error() -> None:
    client = _jira_client_returning(_user_obj("712020:bob-uuid", "bob@example.com"))
    with pytest.raises(ValueError, match="could not resolve"):
        await resolve_jira_account_id("alice@example.com", client=client, auth_domain=_AUTH_DOMAIN)


@pytest.mark.asyncio
async def test_ambiguous_match_raises_value_error() -> None:
    client = _jira_client_returning(
        _user_obj("712020:alice-uuid", "alice@example.com"),
        _user_obj("712020:alice-dup", "alice@example.com"),
    )
    with pytest.raises(ValueError, match="matched multiple"):
        await resolve_jira_account_id("alice@example.com", client=client, auth_domain=_AUTH_DOMAIN)
