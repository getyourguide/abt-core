"""Tests for the :class:`BaseExternalApproval` choke points.

The ``@final`` methods (``request_prompt``, ``poll``, ``mark_resolved``,
``_authorize``) form the contract abt core relies on; this file exercises
their edge cases:

- ``request_prompt`` validates config + options and rejects non-dict ``post``
  return values (early failure beats silent corruption of the approvals row).
- ``poll`` enforces the allow-list AFTER the user adapter returns, so a non-
  approver can never deny-flip a workflow; the unauthorized-attempt callback
  fires for the audit log but its own failure must not bubble.
- ``mark_resolved`` swallows adapter exceptions (best-effort by contract).
- ``_authorize`` is fail-closed: empty ACL, group-expansion exceptions, and
  identities outside the allow-list all return False.
- The ``on_unauthorized`` parameter is typed with
  :class:`collections.abc.Callable` so :func:`typing.get_type_hints` resolves
  it without a ``TypeError`` (regression: lowercase ``callable[...]`` is not
  subscriptable).
"""

from __future__ import annotations

import typing
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, SecretStr

from abt.contracts.confirmation import ConfirmationRequest
from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.models import (
    OWN_IDENTITY_UNRESOLVED,
    ApprovalDecision,
    ApprovalPollResult,
    AuthorizedApprovers,
    EmptyConfig,
    EmptyOptions,
)

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _BasicAdapter(BaseExternalApproval):
    """Configurable test adapter — every method is patchable per-test."""

    ConfigSchema = EmptyConfig
    OptionsSchema = EmptyOptions

    def __init__(
        self,
        *,
        post_return: Any = None,
        fetch_decision_return: ApprovalPollResult | None = None,
        update_resolved_exc: Exception | None = None,
        groups: set[str] | None = None,
        groups_exc: Exception | None = None,
        own: set[str] | None = None,
        own_exc: Exception | None = None,
    ) -> None:
        self._own = own
        self._own_exc = own_exc
        self._post_return = post_return if post_return is not None else {"k": "v"}
        self._fetch_decision_return = fetch_decision_return or ApprovalPollResult.pending()
        self._update_resolved_exc = update_resolved_exc
        self._groups = groups
        self._groups_exc = groups_exc
        self.update_resolved_calls: list[tuple] = []

    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: BaseModel,
        options: BaseModel,
    ) -> dict:
        return self._post_return

    async def fetch_decision(self, handle: dict, *, config: BaseModel, options: BaseModel) -> ApprovalPollResult:
        return self._fetch_decision_return

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: BaseModel,
        options: BaseModel | None,
    ) -> None:
        self.update_resolved_calls.append((handle, decision, decided_by))
        if self._update_resolved_exc is not None:
            raise self._update_resolved_exc

    async def resolve_groups(self, identity: str, *, config: BaseModel) -> set[str]:
        if self._groups_exc is not None:
            raise self._groups_exc
        return self._groups or set()

    async def own_identities(self, *, config: BaseModel, options: BaseModel) -> set[str]:
        if self._own_exc is not None:
            raise self._own_exc
        return self._own or set()


def _req(tool: str = "delete", args: dict | None = None) -> ConfirmationRequest:
    return ConfirmationRequest(
        request_id="r1",
        source="tool_call",
        agent_name="agent_x",
        tool_name=tool,
        tool_args=args or {"k": "v"},
        metadata={},
    )


# ---------------------------------------------------------------------------
# Type hint regression — on_unauthorized must use Callable[[...]]
# ---------------------------------------------------------------------------


class TestPollSignatureTypes:
    def test_on_unauthorized_hint_resolves_with_get_type_hints(self) -> None:
        """``typing.get_type_hints`` evaluates string annotations.

        A bare ``callable[[str, str, str], None]`` (the builtin) is not
        subscriptable, so this would raise ``TypeError`` if the wrong type was
        ever reintroduced.  Using ``collections.abc.Callable`` keeps the hint
        valid both as a string (under ``from __future__ import annotations``)
        and after resolution.
        """
        hints = typing.get_type_hints(BaseExternalApproval.poll)
        assert "on_unauthorized" in hints
        # The resolved hint must contain Callable from collections.abc.
        from collections.abc import Callable as _Callable

        rendered = str(hints["on_unauthorized"])
        assert "Callable" in rendered
        # Smoke: confirm the hint object is not the builtin ``callable``.
        assert hints["on_unauthorized"] is not callable
        # And that we could re-derive the same Callable (sanity).
        sample = _Callable[[str, str, str], None] | None
        assert "Callable" in str(sample)


# ---------------------------------------------------------------------------
# request_prompt — config/options validation + return-type guard
# ---------------------------------------------------------------------------


class TestRequestPrompt:
    @pytest.mark.asyncio
    async def test_returns_handle_dict_from_post(self) -> None:
        ad = _BasicAdapter(post_return={"channel": "C1", "ts": "1.0"})
        out = await ad.request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())
        assert out == {"channel": "C1", "ts": "1.0"}

    @pytest.mark.asyncio
    async def test_raises_typeerror_when_post_returns_non_dict(self) -> None:
        ad = _BasicAdapter(post_return="not-a-dict")
        with pytest.raises(TypeError, match="must return dict"):
            await ad.request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())

    @pytest.mark.asyncio
    async def test_accepts_dict_config_and_validates(self) -> None:
        """A plain ``dict`` config must be accepted and validated against the
        adapter's ``ConfigSchema`` — adapters that take auth via a Pydantic
        model still work when callers pass raw dicts (resume phase round
        trips through model_dump → adapter call)."""
        ad = _BasicAdapter()
        out = await ad.request_prompt(_req(), "ap_1", config={}, options={})
        assert isinstance(out, dict)


# ---------------------------------------------------------------------------
# poll — ACL enforcement
# ---------------------------------------------------------------------------


class TestPollOwnIdentity:
    """The adapter's own account is never an approver, even when the ACL lists it."""

    async def _poll(self, ad: _BasicAdapter, attempts: list[tuple[str, str, str]]) -> ApprovalPollResult:
        return await ad.poll(
            {},
            "ap_1",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_BOT", "U_ALICE"]),
            on_unauthorized=lambda *a: attempts.append(a),
        )

    @pytest.mark.asyncio
    async def test_own_identity_decision_is_downgraded_and_audited(self) -> None:
        attempts: list[tuple[str, str, str]] = []
        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.decided(True, "U_BOT"), own={"U_BOT"})
        assert (await self._poll(ad, attempts)).status == "pending"
        assert attempts == [("ap_1", "U_BOT", "adapter_own_identity")]

    @pytest.mark.asyncio
    async def test_other_approvers_still_decide(self) -> None:
        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.decided(True, "U_ALICE"), own={"U_BOT"})
        assert (await self._poll(ad, [])).decided_by == "U_ALICE"

    @pytest.mark.asyncio
    async def test_failed_lookup_skips_decisions_without_an_unauthorized_audit_row(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        attempts: list[tuple[str, str, str]] = []
        ad = _BasicAdapter(
            fetch_decision_return=ApprovalPollResult.decided(True, "U_ALICE"), own_exc=RuntimeError("api down")
        )
        with caplog.at_level("WARNING"):
            assert (await self._poll(ad, attempts)).status == "pending"
        assert attempts == [], "an outage must not record unauthorized attempts against legitimate approvers"
        assert [r.getMessage() for r in caplog.records if "own_identities failed" in r.getMessage()] != []

    @pytest.mark.asyncio
    async def test_provider_without_own_identities_is_warned_about_once(self, caplog: pytest.LogCaptureFixture) -> None:
        class _NoOwnIdentity(_BasicAdapter):
            pass

        ad = _NoOwnIdentity(fetch_decision_return=ApprovalPollResult.decided(True, "U_ALICE"))
        with caplog.at_level("WARNING"):
            await self._poll(ad, [])
            await self._poll(ad, [])
        warnings = [r for r in caplog.records if "own_identities returned nothing" in r.getMessage()]
        assert len(warnings) == 1


class TestPollOwnIdentityCacheAndOutage:
    class _Counting(_BasicAdapter):
        calls = 0

        async def own_identities(self, *, config: BaseModel, options: BaseModel) -> set[str]:
            type(self).calls += 1
            return {"U_BOT"}

    async def _poll(self, ad: _BasicAdapter, token: str, own_exc: bool = False) -> ApprovalPollResult:
        return await ad.poll(
            {},
            "ap_1",
            config=_ConfigWithSecret(api_token=SecretStr(token)),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
        )

    @pytest.mark.asyncio
    async def test_own_identity_is_resolved_once_per_process_across_adapter_instances(self) -> None:
        class _Adapter(self._Counting, _AdapterWithSchema):
            calls = 0

        decided = ApprovalPollResult.decided(True, "U_ALICE")
        for _ in range(3):  # the resume phase builds a fresh adapter per row
            await self._poll(_Adapter(fetch_decision_return=decided), "tok-1")
        assert _Adapter.calls == 1
        await self._poll(_Adapter(fetch_decision_return=decided), "tok-2")
        assert _Adapter.calls == 2, "a different credential is a different identity"

    @pytest.mark.asyncio
    async def test_cache_key_never_contains_the_secret(self) -> None:
        ad = _AdapterWithSchema()
        key = ad.own_identities_cache_key(
            config=_ConfigWithSecret(api_token=SecretStr("s3cr3t-token")), options=EmptyOptions()
        )
        assert "s3cr3t-token" not in key

    @pytest.mark.asyncio
    async def test_default_cache_key_ignores_options_and_tells_credentials_apart(self) -> None:
        class _Opts(BaseModel):
            thread_ts: str = ""

        ad = _AdapterWithSchema()
        cfg = _ConfigWithSecret(api_token=SecretStr("tok-a"))
        same = ad.own_identities_cache_key(config=cfg, options=_Opts(thread_ts="1.0"))
        assert same == ad.own_identities_cache_key(config=cfg, options=_Opts(thread_ts="2.0"))
        other = ad.own_identities_cache_key(config=_ConfigWithSecret(api_token=SecretStr("tok-b")), options=_Opts())
        assert other != same

    @pytest.mark.asyncio
    async def test_failed_lookup_is_not_cached_and_reports_the_reason(self) -> None:
        ad = _AdapterWithSchema(
            fetch_decision_return=ApprovalPollResult.decided(True, "U_ALICE"), own_exc=RuntimeError("down")
        )
        result = await self._poll(ad, "tok-3")
        assert result.status == "pending"
        assert result.reason == OWN_IDENTITY_UNRESOLVED
        ad._own_exc = None
        ad._own = {"U_BOT"}
        assert (await self._poll(ad, "tok-3")).status == "decided"

    @pytest.mark.asyncio
    async def test_plain_pending_has_no_reason(self) -> None:
        ad = _AdapterWithSchema(own={"U_BOT"})
        assert (await self._poll(ad, "tok-4")).reason == ""


class TestPollSlowOwnIdentityLookup:
    @pytest.mark.asyncio
    async def test_a_lookup_that_exceeds_its_budget_reports_unresolved_before_scanning(self) -> None:
        import asyncio

        fetched: list[bool] = []

        class _SlowOwn(_AdapterWithSchema):
            adapter_timeout_seconds = 0.05

            async def own_identities(self, *, config: BaseModel, options: BaseModel) -> set[str]:
                await asyncio.sleep(1.0)
                return {"U_BOT"}

            async def fetch_decision(
                self, handle: dict, *, config: BaseModel, options: BaseModel
            ) -> ApprovalPollResult:
                fetched.append(True)
                return ApprovalPollResult.decided(True, "U_ALICE")

        result = await _SlowOwn().poll(
            {},
            "ap_1",
            config=_ConfigWithSecret(api_token=SecretStr("tok-slow")),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
        )
        assert result.status == "pending"
        assert result.reason == OWN_IDENTITY_UNRESOLVED
        assert fetched == []


class TestPollAclEnforcement:
    @pytest.mark.asyncio
    async def test_pending_passes_through_unchanged(self) -> None:
        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.pending())
        result = await ad.poll(
            {},
            "ap_1",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
        )
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_authorized_decision_passes_through(self) -> None:
        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.decided(True, "U_ALICE"))
        result = await ad.poll(
            {},
            "ap_1",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
        )
        assert result.status == "decided"
        assert result.approved is True
        assert result.decided_by == "U_ALICE"

    @pytest.mark.asyncio
    async def test_unauthorized_decision_downgrades_to_pending(self) -> None:
        """Adapter returns 'decided by U_BOB' but U_BOB is not in the ACL.

        The poll result must be downgraded to pending so the workflow does
        not get a non-approver's verdict latched in.  The ``on_unauthorized``
        callback fires so the resume phase can write an audit event."""
        attempts: list[tuple[str, str, str]] = []

        def on_unauth(apid: str, who: str, reason: str) -> None:
            attempts.append((apid, who, reason))

        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.decided(True, "U_BOB"))
        result = await ad.poll(
            {},
            "ap_42",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
            on_unauthorized=on_unauth,
        )
        assert result.status == "pending"
        assert attempts == [("ap_42", "U_BOB", "not_in_allow_list")]

    @pytest.mark.asyncio
    async def test_unauthorized_callback_failure_is_swallowed(self) -> None:
        """The audit-callback's own bug must not bubble out — the poll path
        is already on the hot resume loop and can't tolerate exceptions from
        ad-hoc callers."""

        def boom(*_args: Any) -> None:
            raise RuntimeError("audit log offline")

        ad = _BasicAdapter(fetch_decision_return=ApprovalPollResult.decided(False, "U_MALLORY"))
        result = await ad.poll(
            {},
            "ap_x",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
            on_unauthorized=boom,
        )
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_authorized_via_group_membership(self) -> None:
        """User not in ``users`` but in a configured group → authorized."""
        ad = _BasicAdapter(
            fetch_decision_return=ApprovalPollResult.decided(True, "U_GROUP_USER"),
            groups={"mock-oncall"},
        )
        result = await ad.poll(
            {},
            "ap_g",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=[], groups=["mock-oncall"]),
        )
        assert result.status == "decided"
        assert result.approved is True


# ---------------------------------------------------------------------------
# mark_resolved — best-effort, swallows adapter exceptions
# ---------------------------------------------------------------------------


class TestMarkResolved:
    @pytest.mark.asyncio
    async def test_calls_user_update_resolved(self) -> None:
        ad = _BasicAdapter()
        await ad.mark_resolved(
            {"channel": "C1"},
            ApprovalDecision.approved,
            "U_ALICE",
            config=EmptyConfig(),
            options=EmptyOptions(),
        )
        assert ad.update_resolved_calls == [({"channel": "C1"}, ApprovalDecision.approved, "U_ALICE")]

    @pytest.mark.asyncio
    async def test_swallows_adapter_exception(self) -> None:
        """``mark_resolved`` is best-effort by contract — a Slack 5xx must
        not abort the resume phase."""
        ad = _BasicAdapter(update_resolved_exc=RuntimeError("slack 5xx"))
        # Must NOT raise.
        await ad.mark_resolved(
            {"channel": "C1"},
            ApprovalDecision.denied,
            "U_BOB",
            config=EmptyConfig(),
            options=EmptyOptions(),
        )

    @pytest.mark.asyncio
    async def test_options_none_skips_validation(self) -> None:
        """When the resume phase doesn't have options, ``mark_resolved`` may
        be called with ``options=None`` — must not crash."""
        ad = _BasicAdapter()
        await ad.mark_resolved(
            {"channel": "C1"},
            ApprovalDecision.approved,
            "U_ALICE",
            config=EmptyConfig(),
            options=None,
        )
        # The adapter sees options=None when forwarded.
        _, decision, who = ad.update_resolved_calls[0]
        assert decision == ApprovalDecision.approved
        assert who == "U_ALICE"


# ---------------------------------------------------------------------------
# _authorize — fail-closed semantics
# ---------------------------------------------------------------------------


class TestAuthorizeFailClosed:
    @pytest.mark.asyncio
    async def test_empty_acl_denies(self) -> None:
        ad = _BasicAdapter()
        ok = await ad._authorize("U_ALICE", AuthorizedApprovers(), config=EmptyConfig())
        assert ok is False

    @pytest.mark.asyncio
    async def test_user_in_users_allow_list(self) -> None:
        ad = _BasicAdapter()
        ok = await ad._authorize(
            "U_ALICE",
            AuthorizedApprovers(users=["U_ALICE"]),
            config=EmptyConfig(),
        )
        assert ok is True

    @pytest.mark.asyncio
    async def test_user_not_in_users_and_no_groups_denies(self) -> None:
        ad = _BasicAdapter()
        ok = await ad._authorize(
            "U_BOB",
            AuthorizedApprovers(users=["U_ALICE"]),
            config=EmptyConfig(),
        )
        assert ok is False

    @pytest.mark.asyncio
    async def test_resolve_groups_exception_denies_fail_closed(self) -> None:
        """If ``resolve_groups`` raises (e.g. provider API down), the user
        MUST be denied — never silently approved on a network blip."""
        ad = _BasicAdapter(groups_exc=RuntimeError("slack timeout"))
        ok = await ad._authorize(
            "U_GROUP_USER",
            AuthorizedApprovers(users=[], groups=["mock-oncall"]),
            config=EmptyConfig(),
        )
        assert ok is False

    @pytest.mark.asyncio
    async def test_member_of_required_group_authorizes(self) -> None:
        ad = _BasicAdapter(groups={"mock-oncall", "mock-team-b"})
        ok = await ad._authorize(
            "U_X",
            AuthorizedApprovers(users=[], groups=["mock-oncall"]),
            config=EmptyConfig(),
        )
        assert ok is True

    @pytest.mark.asyncio
    async def test_member_of_unrelated_group_denies(self) -> None:
        ad = _BasicAdapter(groups={"random-team"})
        ok = await ad._authorize(
            "U_X",
            AuthorizedApprovers(users=[], groups=["mock-oncall"]),
            config=EmptyConfig(),
        )
        assert ok is False


# ---------------------------------------------------------------------------
# _validate_config / _validate_options — accepts dict, BaseModel, and same-class
# ---------------------------------------------------------------------------


class _ConfigWithSecret(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api_token: SecretStr
    region: str = "us-east-1"


class _AdapterWithSchema(_BasicAdapter):
    ConfigSchema = _ConfigWithSecret
    OptionsSchema = EmptyOptions


class TestSchemaValidationPaths:
    def test_validates_dict_config(self) -> None:
        ad = _AdapterWithSchema()
        cfg = ad._validate_config({"api_token": "tok_1"})
        assert isinstance(cfg, _ConfigWithSecret)
        assert cfg.region == "us-east-1"

    def test_passes_through_correct_class_instance(self) -> None:
        ad = _AdapterWithSchema()
        original = _ConfigWithSecret(api_token=SecretStr("tok_1"))
        cfg = ad._validate_config(original)
        # Same class — short-circuit, returned verbatim.
        assert cfg is original

    def test_revalidates_other_basemodel_subclass(self) -> None:
        """Passing a different BaseModel of the same shape must be re-validated
        through ``model_dump`` so the resulting object is the adapter's own
        ConfigSchema (not the foreign type)."""

        class _OtherShape(BaseModel):
            model_config = ConfigDict(extra="forbid")
            api_token: str
            region: str = "x"

        ad = _AdapterWithSchema()
        cfg = ad._validate_config(_OtherShape(api_token="t"))
        assert isinstance(cfg, _ConfigWithSecret)

    def test_options_none_returns_empty_default(self) -> None:
        ad = _AdapterWithSchema()
        opts = ad._validate_options(None)
        assert isinstance(opts, EmptyOptions)


# ---------------------------------------------------------------------------
# resolve_groups default — must return empty set
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_default_resolve_groups_returns_empty_set() -> None:
    """The default implementation declines all group expansion, which
    combined with fail-closed ``_authorize`` means a brand-new adapter
    rejects every group-only ACL until the author overrides it."""

    class _Bare(BaseExternalApproval):
        ConfigSchema = EmptyConfig
        OptionsSchema = EmptyOptions

        async def post(self, *args: Any, **kwargs: Any) -> dict:
            return {}

        async def fetch_decision(self, *args: Any, **kwargs: Any) -> ApprovalPollResult:
            return ApprovalPollResult.pending()

        async def update_resolved(self, *args: Any, **kwargs: Any) -> None:
            return None

    ad = _Bare()
    assert await ad.resolve_groups("U_ALICE", config=EmptyConfig()) == set()


class TestFormatDecidedBy:
    """``format_decided_by`` is the human-rendering hook used wherever the
    framework surfaces a decider in a user-facing string (most notably the
    ``ConfirmationDecision.reason`` that flows back to the LLM).  The base
    impl wraps the raw id in backticks so it stays visually distinct and
    cannot be misparsed as plain prose; adapters override to native mention
    syntax (Slack ``<@Uxxx>``, Jira ``[~accountid:…]``)."""

    def test_default_wraps_in_backticks(self) -> None:
        ad = _BasicAdapter()
        assert ad.format_decided_by("U0MOCK00001") == "`U0MOCK00001`"

    def test_default_strips_whitespace(self) -> None:
        ad = _BasicAdapter()
        assert ad.format_decided_by("  alice@example.com  ") == "`alice@example.com`"

    def test_default_handles_empty(self) -> None:
        ad = _BasicAdapter()
        assert ad.format_decided_by("") == "(unknown)"
        assert ad.format_decided_by("   ") == "(unknown)"

    def test_default_handles_none_safely(self) -> None:
        """Defensive: callers may forward whatever ``decided_by`` they have,
        and a missing value should not raise inside a cosmetic helper."""
        ad = _BasicAdapter()
        assert ad.format_decided_by(None) == "(unknown)"  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# adapter_timeout_seconds — guard for slow/hung providers
# ---------------------------------------------------------------------------


class _SlowAdapter(BaseExternalApproval):
    """Every hook sleeps longer than the timeout so the guard trips."""

    ConfigSchema = EmptyConfig
    OptionsSchema = EmptyOptions
    adapter_timeout_seconds = 0.05

    def __init__(self, *, sleep: float = 1.0) -> None:
        self._sleep = sleep
        self.resolve_groups_calls = 0

    async def post(self, *args: Any, **kwargs: Any) -> dict:
        import asyncio

        await asyncio.sleep(self._sleep)
        return {"late": True}

    async def fetch_decision(self, *args: Any, **kwargs: Any) -> ApprovalPollResult:
        import asyncio

        await asyncio.sleep(self._sleep)
        return ApprovalPollResult.decided(approved=True, decided_by="U_LATE")

    async def update_resolved(self, *args: Any, **kwargs: Any) -> None:
        import asyncio

        await asyncio.sleep(self._sleep)

    async def resolve_groups(self, identity: str, *, config: BaseModel) -> set[str]:
        import asyncio

        self.resolve_groups_calls += 1
        await asyncio.sleep(self._sleep)
        return {"sre"}


class TestAdapterTimeouts:
    """A stuck adapter must not wedge the scheduler."""

    @pytest.mark.asyncio
    async def test_post_timeout_surfaces_as_timeout_error(self) -> None:
        """``post`` is critical path — a timeout must raise so the gate can
        mark the approval as ``failed`` instead of silently hanging."""
        ad = _SlowAdapter()
        with pytest.raises(TimeoutError):
            await ad.request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())

    @pytest.mark.asyncio
    async def test_fetch_decision_timeout_degrades_to_pending(self) -> None:
        """``poll`` re-runs on the next tick; a slow ``fetch_decision`` must
        not wedge the resume phase — it degrades to ``Pending()``."""
        ad = _SlowAdapter()
        result = await ad.poll(
            {"h": 1},
            "ap_1",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=["U_ALICE"]),
        )
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_update_resolved_timeout_swallowed(self) -> None:
        """``update_resolved`` is best-effort — a slow provider must not
        propagate the ``TimeoutError`` to the resume phase."""
        ad = _SlowAdapter()
        # Must complete without raising.
        await ad.mark_resolved(
            {"h": 1},
            ApprovalDecision.approved,
            "U_ALICE",
            config=EmptyConfig(),
            options=EmptyOptions(),
        )

    @pytest.mark.asyncio
    async def test_resolve_groups_timeout_denies_fail_closed(self) -> None:
        """Slow group expansion during ACL check must NOT approve
        speculatively — fail closed and log."""

        class _SlowGroups(_SlowAdapter):
            async def fetch_decision(self, *args: Any, **kwargs: Any) -> ApprovalPollResult:
                # Decisive immediately — force _authorize down the groups path.
                return ApprovalPollResult.decided(
                    approved=True,
                    decided_by="U_BOB",  # not in users; only groups can save them
                )

        ad = _SlowGroups()
        result = await ad.poll(
            {"h": 1},
            "ap_1",
            config=EmptyConfig(),
            options=EmptyOptions(),
            allowed=AuthorizedApprovers(users=[], groups=["sre"]),
        )
        # Timeout ⇒ _authorize returned False ⇒ unauthorized ⇒ pending.
        assert result.status == "pending"

    @pytest.mark.asyncio
    async def test_env_override_wins_over_class_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Ops can tune timeouts globally without redeploying adapter code."""
        monkeypatch.setenv("ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS", "0.01")

        class _Adapter(BaseExternalApproval):
            ConfigSchema = EmptyConfig
            OptionsSchema = EmptyOptions
            adapter_timeout_seconds = 30.0  # generous class default

            async def post(self, *args: Any, **kwargs: Any) -> dict:
                import asyncio

                await asyncio.sleep(0.2)
                return {}

            async def fetch_decision(self, *args: Any, **kwargs: Any) -> Any:
                return ApprovalPollResult.pending()

            async def update_resolved(self, *args: Any, **kwargs: Any) -> None:
                return None

        ad = _Adapter()
        with pytest.raises(TimeoutError):
            await ad.request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())

    @pytest.mark.asyncio
    async def test_env_override_empty_string_disables_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS", "")

        class _Fast(BaseExternalApproval):
            ConfigSchema = EmptyConfig
            OptionsSchema = EmptyOptions
            adapter_timeout_seconds = 0.001  # would normally trip immediately

            async def post(self, *args: Any, **kwargs: Any) -> dict:
                import asyncio

                await asyncio.sleep(0.01)
                return {"ok": True}

            async def fetch_decision(self, *args: Any, **kwargs: Any) -> Any:
                return ApprovalPollResult.pending()

            async def update_resolved(self, *args: Any, **kwargs: Any) -> None:
                return None

        out = await _Fast().request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())
        assert out == {"ok": True}  # no timeout applied

    @pytest.mark.asyncio
    async def test_class_timeout_none_disables_guard(self) -> None:
        class _NoLimit(BaseExternalApproval):
            ConfigSchema = EmptyConfig
            OptionsSchema = EmptyOptions
            adapter_timeout_seconds = None

            async def post(self, *args: Any, **kwargs: Any) -> dict:
                import asyncio

                await asyncio.sleep(0.02)
                return {"ok": True}

            async def fetch_decision(self, *args: Any, **kwargs: Any) -> Any:
                return ApprovalPollResult.pending()

            async def update_resolved(self, *args: Any, **kwargs: Any) -> None:
                return None

        out = await _NoLimit().request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())
        assert out == {"ok": True}

    @pytest.mark.asyncio
    async def test_env_non_numeric_falls_back_to_class_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS", "not-a-number")
        ad = _SlowAdapter()  # class default 0.05s
        with pytest.raises(TimeoutError):
            await ad.request_prompt(_req(), "ap_1", config=EmptyConfig(), options=EmptyOptions())
