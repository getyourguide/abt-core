"""BaseExternalApproval ABC — frozen contract for all external-approval providers.

Adapter authors subclass this, declare ``ConfigSchema`` / ``OptionsSchema``, and
implement ``post``, ``fetch_decision``, ``update_resolved``.  They MAY override
``resolve_groups``.  They MUST NOT override ``request_prompt``, ``poll``,
``mark_resolved``, or ``_authorize`` (all ``@final``).

Adapter calls that cross a network boundary are guarded by a per-adapter
timeout (:attr:`BaseExternalApproval.adapter_timeout_seconds`) so a stuck
provider cannot wedge the scheduler. Subclasses override the class variable
or the :envvar:`ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS` environment variable
applies globally.
"""

from __future__ import annotations

import abc
import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, ClassVar, TypeVar, final

from pydantic import BaseModel, SecretStr

from abt.infra.approvals.models import (
    OWN_IDENTITY_UNRESOLVED,
    ApprovalDecision,
    ApprovalPollResult,
    AuthorizedApprovers,
    EmptyConfig,
    EmptyOptions,
)
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.contracts.confirmation import ConfirmationRequest

log = get_logger(__name__)

_ENV_ADAPTER_TIMEOUT = "ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS"

_T = TypeVar("_T")


def fingerprint_config(model: BaseModel) -> str:
    """SHA-256 of *model*'s fields, secret values included (only the hash leaves this function)."""

    def reveal(v: Any) -> Any:
        if isinstance(v, SecretStr):
            return v.get_secret_value()
        if isinstance(v, dict):
            return {k: reveal(x) for k, x in v.items()}
        if isinstance(v, list | tuple):
            return [reveal(x) for x in v]
        return v

    return hashlib.sha256(json.dumps(reveal(model.model_dump()), sort_keys=True, default=str).encode()).hexdigest()


# Provider classes already warned about returning no own identity (once per process, not once per poll).
_WARNED_NO_OWN_IDENTITY: set[type] = set()
# Resolved own identities per process. The resume phase builds a fresh adapter per row, so a per-instance cache would
# repeat the blocking lookup (Slack auth.test, Jira /myself) for every row of every dispatch.
_OWN_IDENTITIES_CACHE: dict[tuple[str, str], frozenset[str]] = {}


class BaseExternalApproval(abc.ABC):
    """Base class for all external-approval providers.

    Subclass this to add a new provider.  You MUST declare ``ConfigSchema`` and
    ``OptionsSchema`` and implement ``post``, ``fetch_decision``,
    ``update_resolved``.  You MAY override ``resolve_groups`` to plug team /
    group expansion.  You MAY NOT override ``request_prompt``, ``poll``, or
    ``mark_resolved`` — those are the choke-point contracts abt core relies on,
    including the approver-authorization enforcement inside ``poll``.
    """

    #: Resource-level config (auth + targeting). Validated against
    #: ``approvals.resources.<name>.config:`` at compile time.
    ConfigSchema: ClassVar[type[BaseModel]] = EmptyConfig

    #: Per-workflow runtime options (UX tweaks). Validated against
    #: ``workflow.approvals.options:`` at compile time.
    OptionsSchema: ClassVar[type[BaseModel]] = EmptyOptions

    #: Max seconds any single adapter call (``post`` / ``fetch_decision`` /
    #: ``update_resolved`` / ``resolve_groups``) may take before the framework
    #: cancels it.  Subclasses override for chatty providers; operators can
    #: also override globally via the
    #: :envvar:`ABT_APPROVALS_ADAPTER_TIMEOUT_SECONDS` environment variable.
    #: ``None`` disables the timeout (not recommended in production).
    adapter_timeout_seconds: ClassVar[float | None] = 30.0

    # ------------------------------------------------------------------
    # FROZEN ENTRY POINTS — core calls these; subclasses cannot override
    # ------------------------------------------------------------------

    @final
    async def request_prompt(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: dict | BaseModel,
        options: dict | BaseModel,
    ) -> dict:
        """Validate, dispatch to user ``post()``, return the handle.

        Called exactly once per approval, inside the gate.  Core wraps the
        result in a store ``update_handle`` before raising ``interrupt()``.
        A slow ``post()`` that exceeds ``adapter_timeout_seconds`` raises
        :class:`TimeoutError`; the gate translates that into a ``failed``
        approval (the external artefact was never created).
        """
        cfg = self._validate_config(config)
        opts = self._validate_options(options)
        handle = await self._call_with_timeout(
            "post",
            self.post(req, approval_id, config=cfg, options=opts),
        )
        if not isinstance(handle, dict):
            raise TypeError(f"{type(self).__name__}.post must return dict; got {type(handle).__name__}")
        return handle

    @final
    async def preflight(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: dict | BaseModel,
        options: dict | BaseModel,
    ) -> None:
        """Validate schemas, then run the provider's :meth:`validate_request` (the gate calls it before posting)."""
        await self.validate_request(
            req, approval_id, config=self._validate_config(config), options=self._validate_options(options)
        )

    @final
    async def poll(
        self,
        handle: dict,
        approval_id: str,
        *,
        config: dict | BaseModel,
        options: dict | BaseModel,
        allowed: AuthorizedApprovers,
        on_unauthorized: Callable[[str, str, str], None] | None = None,
    ) -> ApprovalPollResult:
        """Validate, dispatch to user ``fetch_decision()``, enforce ACL.

        Idempotent: called many times before decided, zero or one time after.
        If ``fetch_decision`` returns a ``Decided`` result but ``decided_by``
        is not in the allow-list, this method:

        1. Invokes ``on_unauthorized(approval_id, decided_by, reason)`` so
           the resume phase can write an ``approval.unauthorized_attempt``
           audit event.
        2. Downgrades the result to ``Pending()`` so a non-approver cannot
           deny-flip the workflow.

        A decider equal to one of :meth:`own_identities` (the adapter's own bot or service
        account) is rejected the same way, with reason ``adapter_own_identity``, so the
        agent cannot approve its own call through the account it writes with.

        Adapters that override :meth:`fetch_authorized_decision` skip
        non-approver decisions while scanning, so a non-approver's command
        cannot shadow an approver's later one.

        A timeout in ``fetch_authorized_decision`` degrades to ``Pending()`` so the
        scheduler re-polls on the next tick instead of wedging.
        """
        cfg = self._validate_config(config)
        opts = self._validate_options(options)
        # Resolved before the scan and outside its timeout: a slow lookup must not end the poll as a plain
        # "pending", which the resume phase would let ``on_approval_timeout: approve`` turn into an approval.
        own = await self._own_identities_safe(cfg, opts)
        if own is None:
            return ApprovalPollResult.pending(reason=OWN_IDENTITY_UNRESOLVED)
        verdicts: dict[str, bool] = {}

        async def is_authorized(identity: str) -> bool:
            # Memoised so the adapter scan and the final check share one lookup and one audit event per identity.
            if identity in verdicts:
                return verdicts[identity]
            reason: str | None = None
            if identity in own:
                reason = "adapter_own_identity"
            elif not await self._authorize(identity, allowed, config=cfg):
                reason = "not_in_allow_list"
            verdicts[identity] = reason is None
            if reason is not None and on_unauthorized is not None:
                try:
                    on_unauthorized(approval_id, identity, reason)
                except Exception as e:
                    log.warning("on_unauthorized callback failed: %s", e)
            return reason is None

        try:
            raw = await self._call_with_timeout(
                "fetch_authorized_decision",
                self.fetch_authorized_decision(handle, config=cfg, options=opts, is_authorized=is_authorized),
            )
        except TimeoutError:
            log.warning(
                "%s.fetch_authorized_decision timed out for approval_id=%s; treating as pending",
                type(self).__name__,
                approval_id,
            )
            return ApprovalPollResult.pending()
        if raw.status == "decided" and await is_authorized(raw.decided_by):
            return raw
        return raw if raw.status != "decided" else ApprovalPollResult.pending()

    @final
    async def mark_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: dict | BaseModel,
        options: dict | BaseModel | None = None,
    ) -> None:
        """Best-effort post-resolution update.  Failures logged, never raised.

        A timeout in ``update_resolved`` is logged and swallowed — consistent
        with the "best-effort" contract: a slow resolution-comment write must
        never block the agent from continuing.
        """
        try:
            cfg = self._validate_config(config)
            opts = self._validate_options(options) if options is not None else None
            await self._call_with_timeout(
                "update_resolved",
                self.update_resolved(handle, decision, decided_by, config=cfg, options=opts),
            )
        except Exception as e:
            log.warning(
                "%s.update_resolved failed (non-fatal): %s",
                type(self).__name__,
                e,
            )

    # ------------------------------------------------------------------
    # ABSTRACT — every adapter MUST implement these
    # ------------------------------------------------------------------

    @abc.abstractmethod
    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: BaseModel,
        options: BaseModel,
    ) -> dict:
        """Create the external artifact (Slack message, Jira issue, …).

        Return an opaque handle dict that ``fetch_decision`` and
        ``update_resolved`` will receive back verbatim.
        """

    @abc.abstractmethod
    async def fetch_decision(
        self,
        handle: dict,
        *,
        config: BaseModel,
        options: BaseModel,
    ) -> ApprovalPollResult:
        """Poll the provider for a human decision.

        Return ``ApprovalPollResult.pending()`` when no decision yet.
        Return ``.decided(approved, decided_by)`` when a qualified human has
        acted.  ``decided_by`` MUST be an adapter-native identifier (Slack user
        id, Jira accountId, email, …) — the same format your allow-list uses.
        """

    @abc.abstractmethod
    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: BaseModel,
        options: BaseModel | None,
    ) -> None:
        """Post-resolution update (``chat_update``, resolution comment, …).

        Called best-effort after CAS succeeds; errors are logged, not raised.
        """

    # ------------------------------------------------------------------
    # HOOK-OVERRIDE — safe default, override for group ACLs
    # ------------------------------------------------------------------

    async def fetch_authorized_decision(
        self,
        handle: dict,
        *,
        config: BaseModel,
        options: BaseModel,
        is_authorized: Callable[[str], Awaitable[bool]],
    ) -> ApprovalPollResult:
        """Poll for a decision, given a way to ask whether a decider is an approver.

        Override when the provider can surface several candidate decisions (a
        comment thread, say) and an unauthorized one must not hide an
        authorized one that follows it.  Return the first decision whose
        ``decided_by`` passes ``is_authorized``.  ``poll`` re-checks the
        returned decider, so this hook can only narrow the result, never widen it.

        Default: defer to :meth:`fetch_decision`.
        """
        return await self.fetch_decision(handle, config=config, options=options)

    async def validate_request(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: BaseModel,
        options: BaseModel,
    ) -> None:
        """Raise when :meth:`post` would fail for a reason known without I/O (for example args too large to show).

        The gate calls it for every member of a batch before posting any of them, so one bad member cannot
        leave its batch-mates' prompts live with nobody to resolve them. Default: no check.
        """
        return None

    async def own_identities(self, *, config: BaseModel, options: BaseModel) -> set[str]:
        """Return the identifiers the adapter itself acts as (bot user id, service accountId).

        ``poll`` never accepts a decision from one of these: the agent can usually write through the same
        account (a Jira comment, a Slack post), so honouring it would let the agent approve its own call.
        Identifiers use the same format as ``decided_by``.

        Default: empty set.
        """
        return set()

    async def resolve_user_identities(self, identity: str, *, config: BaseModel) -> set[str]:
        """Return *all* identifiers this user is known by.

        The returned set is checked against ``allowed_approvers.users``.  The
        raw *identity* (platform-native ID) is always included automatically
        by ``_authorize``, so adapters only need to return **additional** forms
        — email, username, display-name, etc.

        Default: empty set (only the raw identity is matched).
        """
        return set()

    async def resolve_groups(self, identity: str, *, config: BaseModel) -> set[str]:
        """Return the group names *identity* belongs to.

        The returned set is intersected with ``allowed_approvers.groups``.

        Default: empty set (no group expansion).
        """
        return set()

    def format_decided_by(self, decided_by: str) -> str:
        """Render *decided_by* in a human-friendly form for messages and prompts.

        ``decided_by`` is the adapter-native identifier returned by
        :meth:`fetch_decision` (Slack ``Uxxx`` user id, Jira accountId, …).
        It is correct for ACL matching but cryptic for humans.  This method
        is called wherever the framework needs to surface the decider in a
        human-facing string — most importantly the ``ConfirmationDecision``
        reason that flows back to the LLM (and from there into the agent's
        final reply, exposures, logs).

        Default: wrap in backticks so the raw id at least renders distinct
        from surrounding prose. Adapters override to produce native mentions
        (``<@Uxxx>`` for Slack, ``[~accountid:…]`` for Jira) so consumers
        downstream can render the user's display name.
        """
        s = (decided_by or "").strip()
        if not s:
            return "(unknown)"
        return f"`{s}`"

    # ------------------------------------------------------------------
    # INTERNAL CHOKE POINTS — @final, not overridable
    # ------------------------------------------------------------------

    @final
    async def _authorize(
        self,
        identity: str,
        allowed: AuthorizedApprovers,
        *,
        config: BaseModel,
    ) -> bool:
        """Return True iff *identity* is permitted to decide.

        Fail-closed on empty ACL, missing expansion, or exceptions.
        Two generic hooks — ``resolve_user_identities`` (user aliases) and
        ``resolve_groups`` (group memberships) — keep this method stable as
        new adapters are added.
        """
        if not allowed.users and not allowed.groups:
            return False

        # User check: raw identity + any adapter-provided aliases.
        if allowed.users:
            identities = {identity} | await self._resolve_safe(
                "resolve_user_identities",
                self.resolve_user_identities(identity, config=config),
            )
            if identities & set(allowed.users):
                return True

        # Group check: adapter-provided group memberships.
        if allowed.groups:
            groups = await self._resolve_safe(
                "resolve_groups",
                self.resolve_groups(identity, config=config),
            )
            if groups & set(allowed.groups):
                return True

        return False

    @final
    async def _own_identities_safe(self, config: BaseModel, options: BaseModel) -> set[str] | None:
        """Call ``own_identities`` with timeout; ``None`` when it cannot be resolved.

        Unlike the group/alias hooks an empty fallback would *widen* access (the adapter's own account would
        pass), so ``poll`` skips the scan while the lookup fails and retries on the next dispatch.
        """
        key = (
            f"{type(self).__module__}.{type(self).__qualname__}",
            self.own_identities_cache_key(config=config, options=options),
        )
        if key in _OWN_IDENTITIES_CACHE:
            return set(_OWN_IDENTITIES_CACHE[key])
        try:
            result = await self._call_with_timeout(
                "own_identities", self.own_identities(config=config, options=options)
            )
        except Exception as e:
            log.warning("%s.own_identities failed (%s); skipping decisions until it resolves", type(self).__name__, e)
            return None
        identities = set(result or ())
        if not identities and type(self) not in _WARNED_NO_OWN_IDENTITY:
            _WARNED_NO_OWN_IDENTITY.add(type(self))
            log.warning(
                "%s.own_identities returned nothing: the adapter's own account is not excluded from approvers, so an "
                "agent writing through it could approve its own call. Override own_identities().",
                type(self).__name__,
            )
        _OWN_IDENTITIES_CACHE[key] = frozenset(identities)
        return identities

    def own_identities_cache_key(self, *, config: BaseModel, options: BaseModel) -> str:
        """Key under which :meth:`own_identities` is cached for the process.

        Default: a hash of *config* (credentials and targeting; never the secret itself). Override to add the
        *options* fields the result depends on; options that vary per run (``thread_ts``, issue ``summary``)
        must stay out or every run misses the cache.
        """
        return fingerprint_config(config)

    @final
    async def _resolve_safe(self, hook_name: str, coro: Any) -> set[str]:
        """Call a resolution hook with timeout; return empty set on failure.

        Normalises the result to ``set[str]`` regardless of what the hook
        returns, so a misbehaving adapter that yields ``None`` or a ``list``
        cannot cause a ``TypeError`` inside ``_authorize``.
        """
        try:
            result = await self._call_with_timeout(hook_name, coro)
            return set(result) if result is not None else set()
        except TimeoutError:
            log.warning(
                "%s.%s timed out; falling back to empty set",
                type(self).__name__,
                hook_name,
            )
        except Exception as e:
            log.warning(
                "%s.%s failed (%s); falling back to empty set",
                type(self).__name__,
                hook_name,
                e,
            )
        return set()

    @classmethod
    def _resolve_timeout(cls) -> float | None:
        """Effective per-call timeout: env override > class attr > ``None``."""
        env_raw = os.environ.get(_ENV_ADAPTER_TIMEOUT)
        if env_raw is not None:
            stripped = env_raw.strip()
            if stripped == "" or stripped.lower() == "none":
                return None
            try:
                value = float(stripped)
            except ValueError:
                log.warning(
                    "%s=%r is not a number; ignoring and using class default %r",
                    _ENV_ADAPTER_TIMEOUT,
                    env_raw,
                    cls.adapter_timeout_seconds,
                )
                return cls.adapter_timeout_seconds
            return value if value > 0 else None
        return cls.adapter_timeout_seconds

    async def _call_with_timeout(
        self,
        name: str,
        coro: Awaitable[_T],
    ) -> _T:
        """Run *coro* guarded by :attr:`adapter_timeout_seconds`.

        ``asyncio.wait_for`` cancels *coro* when the timeout elapses, so an
        HTTP call stuck in ``await`` is torn down and resources can be freed
        — the framework never blocks on a rogue adapter. A ``None`` timeout
        disables the guard (yields the coroutine unchanged).
        """
        timeout = self._resolve_timeout()
        if timeout is None:
            return await coro
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except TimeoutError:
            log.warning(
                "%s.%s exceeded adapter timeout (%.1fs); cancelled",
                type(self).__name__,
                name,
                timeout,
            )
            raise

    def _validate_config(self, config: dict | BaseModel) -> BaseModel:
        if isinstance(config, self.ConfigSchema):
            return config
        if isinstance(config, BaseModel):
            return self.ConfigSchema.model_validate(config.model_dump())
        return self.ConfigSchema.model_validate(config or {})

    def _validate_options(self, options: dict | BaseModel | None) -> BaseModel:
        if options is None:
            return self.OptionsSchema.model_validate({})
        if isinstance(options, self.OptionsSchema):
            return options
        if isinstance(options, BaseModel):
            return self.OptionsSchema.model_validate(options.model_dump())
        return self.OptionsSchema.model_validate(options or {})


__all__ = ["BaseExternalApproval"]
