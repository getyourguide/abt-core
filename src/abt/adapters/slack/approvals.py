"""SlackExternalApproval — external-approval provider for Slack.

Approval flow (``trigger_mode: reaction``, default):
  1. ``post()``: posts an approval-request message (Block Kit) to the configured
     channel (or thread).  Returns a handle with ``channel`` and ``ts``.
  2. ``fetch_decision()``: calls ``reactions.get`` on that message and checks for
     ``approve_emoji`` / ``deny_emoji``.  Approve takes precedence when both are
     present.  Returns the first reactor's user ID as ``decided_by``.
  3. ``update_resolved()``: calls ``chat.update`` to replace the original message
     with a resolution summary so the channel is not left in an ambiguous state.

Approval flow (``trigger_mode: mention_command`` — for webhook/bot-tag flows):
  1. ``post()``: same as above.
  2. ``fetch_decision()``: calls ``conversations.replies`` on the approval
     thread and looks for replies posted after the approval request of the
     form ``<@BOT_USER_ID> approve | deny | proceed | reject`` from an
     authorized user.  The first matching reply wins.  This mode is designed for Slack workspaces where reactions
     are too noisy (every emoji reaction on the approval message would fire
     a webhook) and an explicit command is preferred.
  3. ``update_resolved()``: same as above.

The ``mention_command`` mode does not *replace* polling — ``abt dispatch``
still drives the resume phase and polls the thread — but it is designed to
coexist with an external webhook listener that pokes ``abt dispatch`` when
a bot mention arrives (see ``docs/build/approvals.md`` for the full flow).

Register in ``abt.yaml`` approvals block::

    approvals:
      resources:
        slack_approvals:
          type: slack
          config:
            channel_id: C0XXXXXXX
          credentials:
            bot_token: "xoxb-..."
          # Optional — defaults to "reaction".
          options:
            trigger_mode: "mention_command"
            bot_user_id: "U0BOTUSERID"
            approve_keywords: ["approve", "proceed", "ok"]
            deny_keywords: ["deny", "reject", "no"]

``SecretStr`` keeps bot_token out of the store.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from abt.infra.approvals.external_approval import BaseExternalApproval, fingerprint_config
from abt.infra.approvals.models import ApprovalDecision, ApprovalPollResult
from abt.infra.approvals.registry import external_approval_for
from abt.infra.approvals.tool_args import render_tool_args_json, tool_args_hash
from abt.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from abt.contracts.confirmation import ConfirmationRequest

log = get_logger(__name__)

_APPROVE_EMOJI_DEFAULT = "white_check_mark"
_DENY_EMOJI_DEFAULT = "x"
_APPROVE_KEYWORDS_DEFAULT: tuple[str, ...] = ("approve", "proceed", "ok", "yes")
_DENY_KEYWORDS_DEFAULT: tuple[str, ...] = ("deny", "reject", "no", "cancel")
# Typographic quotes would otherwise split "don’t" into two words.
_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u02bc": "'", "\u201c": '"', "\u201d": '"'})
# Approving is the unsafe direction, so only formatting, sentence punctuation and an explicit list of positive emoji
# may surround an approve keyword ("*approve*", "approve!", "approve :+1:"); any other emoji (":x:", "👎") or "?"
# leaves the request pending.
_POSITIVE_EMOJI = (":+1:", ":thumbsup:", ":white_check_mark:", ":heavy_check_mark:", "\U0001f44d", "\u2705", "\u2714")
_SKIN_TONES = ("", *(f":skin-tone-{n}:" for n in range(2, 7)), *(chr(c) for c in range(0x1F3FB, 0x1F400)))
_TRAILING_SUFFIXES = tuple(sorted((e + t for e in _POSITIVE_EMOJI for t in _SKIN_TONES), key=len, reverse=True))
_DECORATION_CHARS = frozenset(".!*_~`\ufe0f")
_LEADING_DECORATION_CHARS = " \t\n\r*_~`"
_ZERO_WIDTH_SPACE = "\u200b"
# Bounds the reply scan (200 messages per page) so a runaway thread cannot keep a poll busy.
_MAX_REPLY_PAGES = 10
# Slack caps a section's text at 3000 chars; leave room for the code fence.
_ARGS_CHUNK_CHARS = 2800


def _slack_webclient(bot_token: str) -> Any:
    try:
        from slack_sdk import WebClient
    except ImportError as exc:
        raise RuntimeError(
            "Slack approval adapter requires 'slack_sdk'. Install: uv pip install 'abt-core[slack] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
    return WebClient(token=bot_token)


class SlackApprovalConfig(BaseModel):
    """Resource-level config — auth + channel targeting.

    ``bot_token`` must be a ``SecretStr`` so it is never persisted.

    ``extra="ignore"`` (not "forbid"): resource.py merges the *entire*
    ``credentials.slack`` profile namespace into this config, and that
    namespace is shared with the Slack watch trigger, which also needs
    ``app_token`` (Socket Mode) — a field this REST-only adapter doesn't use.
    Rejecting it would break the common case of one shared `credentials:
    slack` block powering both features.
    """

    model_config = ConfigDict(extra="ignore", frozen=True)

    bot_token: SecretStr
    """Slack bot OAuth token (``xoxb-...``).  Required."""

    channel_id: str
    """Destination channel ID (``C0XXXXXXX``).  Required."""


class SlackApprovalOptions(BaseModel):
    """Per-workflow runtime options — UX tweaks only, no secrets."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approve_emoji: str = _APPROVE_EMOJI_DEFAULT
    """Emoji name (without colons) that signals approval.  Default: ``white_check_mark``."""

    deny_emoji: str = _DENY_EMOJI_DEFAULT
    """Emoji name (without colons) that signals denial.  Default: ``x``."""

    mention: str | None = None
    """Optional Slack user / group mention prepended to the message (e.g. ``<!here>`` or ``<@U123>``)."""

    broadcast: bool = False
    """If ``True``, uses ``reply_broadcast=True`` when posting into a thread."""

    thread_ts: str | None = None
    """Post the approval request as a reply to this thread timestamp.  ``None`` = top-level post."""

    trigger_mode: Literal["reaction", "mention_command"] = "reaction"
    """How decisions are recognised:

    - ``reaction`` (default): first ``approve_emoji`` /
      ``deny_emoji`` reaction wins (``reactions.get``).
    - ``mention_command``: first ``<@bot_user_id> <approve|deny|…>`` reply in
      the approval thread wins (``conversations.replies``).  Designed for
      webhook-driven ops where reactions are too noisy and an explicit bot
      mention is the canonical "proceed" signal.
    """

    bot_user_id: str = ""
    """Slack user ID of the bot (``Uxxxxxxx``) — required when
    ``trigger_mode == "mention_command"`` so ``fetch_decision`` can identify
    mentions addressed to the bot.  Not used in ``reaction`` mode."""

    approve_keywords: list[str] = Field(default_factory=lambda: list(_APPROVE_KEYWORDS_DEFAULT))
    """Case-insensitive keywords that mean "approve" in ``mention_command`` mode."""

    deny_keywords: list[str] = Field(default_factory=lambda: list(_DENY_KEYWORDS_DEFAULT))
    """Case-insensitive keywords that mean "deny" in ``mention_command`` mode."""

    @field_validator("approve_keywords", "deny_keywords")
    @classmethod
    def _keywords_are_not_blank(cls, value: list[str]) -> list[str]:
        # A blank keyword would match every reply (startswith("")) or none, silently breaking the command.
        if any(not k.strip() for k in value):
            raise ValueError("keywords must be non-empty strings")
        return value


@external_approval_for("slack")
class SlackExternalApproval(BaseExternalApproval):
    """Slack reaction-based approval provider."""

    ConfigSchema = SlackApprovalConfig
    OptionsSchema = SlackApprovalOptions

    def format_decided_by(self, decided_by: str) -> str:
        """Render Slack user IDs (``Uxxxxxxx`` / ``Wxxxxxxx``) as mentions.

        Slack expands ``<@Uxxx>`` to the user's display name in any channel
        the message lands in, so once the decision string flows back to the
        LLM and gets echoed into a Slack reply (the most common case for a
        Slack-gated workflow), reviewers see a name instead of an opaque id.
        ``W``-prefixed ids are Enterprise Grid workspace owner accounts.
        Anything else (emails, test sentinels) falls back to the base impl.
        """
        s = (decided_by or "").strip()
        if s.startswith(("U", "W")):
            return f"<@{s}>"
        return super().format_decided_by(decided_by)

    async def own_identities(self, *, config: SlackApprovalConfig, options: SlackApprovalOptions) -> set[str]:
        """The bot's own user id, so the bot can never decide its own request.

        Uses ``options.bot_user_id`` when set; otherwise asks Slack (``auth.test``). ``poll`` caches the result
        per process. Raises when it cannot be resolved, which makes ``poll`` skip every decision.
        """
        configured = (options.bot_user_id or "").strip()
        if configured:
            return {configured}
        import asyncio

        client = _slack_webclient(config.bot_token.get_secret_value())
        resp = await asyncio.get_running_loop().run_in_executor(None, client.auth_test)
        user_id = resp.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            raise RuntimeError("auth.test returned no user_id")
        return {user_id}

    async def validate_request(
        self, req: ConfirmationRequest, approval_id: str, *, config: SlackApprovalConfig, options: SlackApprovalOptions
    ) -> None:
        """Render the message up front so oversized args fail before anything is posted."""
        _build_approval_message(req, approval_id, options)

    def own_identities_cache_key(self, *, config: SlackApprovalConfig, options: SlackApprovalOptions) -> str:
        """Credentials plus the configured bot id, the only option the result depends on."""
        return f"{fingerprint_config(config)}:{(options.bot_user_id or '').strip()}"

    # ------------------------------------------------------------------
    # post
    # ------------------------------------------------------------------

    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: SlackApprovalConfig,
        options: SlackApprovalOptions,
    ) -> dict:
        """Post an approval-request message; return handle with channel + ts."""
        import asyncio

        token = config.bot_token.get_secret_value()
        client = _slack_webclient(token)

        text, blocks = _build_approval_message(req, approval_id, options)

        kwargs: dict[str, Any] = {
            "channel": config.channel_id,
            "text": text,
            "blocks": blocks,
        }
        if options.thread_ts:
            kwargs["thread_ts"] = options.thread_ts
            kwargs["reply_broadcast"] = options.broadcast

        loop = asyncio.get_running_loop()
        resp = await loop.run_in_executor(None, lambda: client.chat_postMessage(**kwargs))
        # Persist the rendered blocks + plain text in the handle so
        # ``update_resolved`` can re-post them with a resolution banner
        # prepended (keeps the audit trail \u2014 tool, args, approval_id \u2014 visible
        # after approval/denial).  The handle is stored verbatim in the
        # approvals table and handed back unchanged to ``fetch_decision`` and
        # ``update_resolved``.
        return {
            "channel": resp["channel"],
            "ts": resp["ts"],
            "text": text,
            "blocks": blocks,
        }

    # ------------------------------------------------------------------
    # fetch_decision
    # ------------------------------------------------------------------

    async def fetch_decision(
        self,
        handle: dict,
        *,
        config: SlackApprovalConfig,
        options: SlackApprovalOptions,
    ) -> ApprovalPollResult:
        """Return the first decision found on the approval message.

        Branches on ``options.trigger_mode``:

        - ``reaction``: ``reactions.get`` → first approve/deny emoji.
        - ``mention_command``: ``conversations.replies`` → first reply of
          the form ``<@bot_user_id> <approve|deny|…>``.
        """
        import asyncio

        channel = handle.get("channel", "")
        ts = handle.get("ts", "")
        if not channel or not ts:
            log.warning("SlackExternalApproval.fetch_decision: handle missing channel/ts")
            return ApprovalPollResult.pending()

        token = config.bot_token.get_secret_value()
        client = _slack_webclient(token)
        loop = asyncio.get_running_loop()

        if options.trigger_mode == "mention_command":
            return await _fetch_decision_mention_command(
                client=client,
                loop=loop,
                channel=channel,
                ts=ts,
                options=options,
            )

        # Default — reaction mode.
        try:
            resp = await loop.run_in_executor(
                None,
                lambda: client.reactions_get(channel=channel, timestamp=ts, full=True),
            )
        except Exception as exc:
            log.warning("SlackExternalApproval: reactions.get failed; returning pending: %s", exc)
            return ApprovalPollResult.pending()

        message = resp.get("message") or {}
        reactions: list[dict] = message.get("reactions") or []

        approve_user = _first_reactor(reactions, options.approve_emoji)
        if approve_user:
            return ApprovalPollResult.decided(approved=True, decided_by=approve_user)

        deny_user = _first_reactor(reactions, options.deny_emoji)
        if deny_user:
            return ApprovalPollResult.decided(approved=False, decided_by=deny_user)

        return ApprovalPollResult.pending()

    async def fetch_authorized_decision(
        self,
        handle: dict,
        *,
        config: SlackApprovalConfig,
        options: SlackApprovalOptions,
        is_authorized: Callable[[str], Awaitable[bool]],
    ) -> ApprovalPollResult:
        """``mention_command``: skip replies from non-approvers so they cannot shadow an approver's later reply.

        ``reaction`` mode keeps :meth:`fetch_decision` (``reactions.get`` reports only the first reactor).
        """
        if options.trigger_mode != "mention_command":
            return await self.fetch_decision(handle, config=config, options=options)
        import asyncio

        channel = handle.get("channel", "")
        ts = handle.get("ts", "")
        if not channel or not ts:
            log.warning("SlackExternalApproval.fetch_decision: handle missing channel/ts")
            return ApprovalPollResult.pending()
        return await _fetch_decision_mention_command(
            client=_slack_webclient(config.bot_token.get_secret_value()),
            loop=asyncio.get_running_loop(),
            channel=channel,
            ts=ts,
            options=options,
            is_authorized=is_authorized,
        )

    # ------------------------------------------------------------------
    # update_resolved
    # ------------------------------------------------------------------

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: SlackApprovalConfig,
        options: SlackApprovalOptions | None,
    ) -> None:
        """Replace the approval-request message with a resolution summary.

        Keeps the original Block Kit content (workflow, agent, tool, args,
        approval_id) and prepends a resolution banner plus appends a resolver
        context block, so the thread retains a durable audit record of what
        was approved/denied and by whom.
        """
        import asyncio

        token = config.bot_token.get_secret_value()
        client = _slack_webclient(token)

        channel = handle.get("channel", "")
        ts = handle.get("ts", "")
        if not channel or not ts:
            return

        approved = decision == ApprovalDecision.approved
        verdict = "\u2705 *Approved*" if approved else "\u274c *Denied*"
        who = self.format_decided_by(decided_by)
        banner = f"{verdict} by {who} \u2014 abt workflow can now resume."

        # Prefer re-rendering the original Block Kit (saved in the handle) with
        # a resolution banner on top + resolver footer, so the thread keeps
        # the tool + args audit trail visible.  Fallback to the single-line
        # banner for handles posted by older versions (no ``blocks`` key).
        original_blocks = handle.get("blocks")
        if isinstance(original_blocks, list) and original_blocks:
            resolved_blocks: list[dict] = [
                {"type": "section", "text": {"type": "mrkdwn", "text": banner}},
                {"type": "divider"},
                *_strip_instruction_blocks(original_blocks),
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": f"Resolved by {who} \u2014 {verdict}"}],
                },
            ]
        else:
            resolved_blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": banner}}]
        # Plain-text fallback (what Slack shows in notifications / when blocks
        # can't render): keep it to the banner \u2014 no stale "React ..." line from
        # the original request.
        text = banner

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            lambda: client.chat_update(channel=channel, ts=ts, text=text, blocks=resolved_blocks),
        )

    # ------------------------------------------------------------------
    # resolve_groups (optional: Slack usergroups expansion)
    # ------------------------------------------------------------------

    async def resolve_groups(self, identity: str, *, config: SlackApprovalConfig) -> set[str]:
        """Return Slack usergroup handles the identity belongs to.

        Uses a single ``usergroups.list(include_users=True)`` call (requires the
        ``usergroups:read`` scope) and filters members client-side.  A prior
        implementation fanned out one ``usergroups.users.list`` per group, which
        is a tier-2 endpoint (~20 req/min): on workspaces with many usergroups
        (observed in the hundreds on large workspaces) that fan-out trivially
        exceeds the adapter timeout budget.  The ``include_users=True`` variant
        returns membership in the same response (sub-second even at hundreds of
        groups), so one call is strictly better and keeps us well within the
        adapter budget.

        Falls back to an empty set on any error (fail-closed by the base class).
        """
        import asyncio

        token = config.bot_token.get_secret_value()
        client = _slack_webclient(token)
        loop = asyncio.get_running_loop()

        try:
            ug_resp = await loop.run_in_executor(None, lambda: client.usergroups_list(include_users=True))
        except Exception:
            log.debug("SlackExternalApproval.resolve_groups: usergroups.list failed", exc_info=True)
            return set()

        groups: set[str] = set()
        for ug in ug_resp.get("usergroups") or []:
            ug_id = ug.get("id") or ""
            if not ug_id:
                continue
            if ug.get("date_deleted"):
                continue
            users = ug.get("users") or []
            if identity not in users:
                continue
            handle = ug.get("handle") or ""
            if handle:
                groups.add(handle)
            groups.add(ug_id)
        return groups


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_INSTRUCTION_MARKERS: tuple[str, ...] = (
    "React with :",
    "React :",
    "Reply in-thread with ",
)


def _strip_instruction_blocks(blocks: list[dict]) -> list[dict]:
    """Drop "React with :x: to approve/deny \u2026" sections from the original message.

    Used by :meth:`SlackExternalApproval.update_resolved` \u2014 once the decision
    has been made, the reaction-instruction blocks are noise in the audit
    trail.  Divider blocks that become adjacent are coalesced so the resolved
    message reads cleanly.
    """
    kept: list[dict] = []
    for b in blocks:
        if b.get("type") == "section":
            text_obj = b.get("text") or {}
            text_val = text_obj.get("text") if isinstance(text_obj, dict) else None
            if isinstance(text_val, str) and any(
                text_val.lstrip().startswith(marker) for marker in _INSTRUCTION_MARKERS
            ):
                continue
        kept.append(b)

    # Coalesce runs of adjacent dividers that the strip may have produced.
    coalesced: list[dict] = []
    for b in kept:
        if b.get("type") == "divider" and coalesced and coalesced[-1].get("type") == "divider":
            continue
        coalesced.append(b)
    return coalesced


def _first_reactor(reactions: list[dict], emoji_name: str) -> str | None:
    """Return the first user ID that added *emoji_name*, or None."""
    for reaction in reactions:
        if reaction.get("name") == emoji_name:
            users: list[str] = reaction.get("users") or []
            if users:
                return users[0]
    return None


async def _fetch_decision_mention_command(
    *,
    client: Any,
    loop: Any,
    channel: str,
    ts: str,
    options: SlackApprovalOptions,
    is_authorized: Callable[[str], Awaitable[bool]] | None = None,
) -> ApprovalPollResult:
    """Scan the thread for ``<@bot_user_id> <keyword>`` decision replies posted after the request.

    Only replies strictly newer than the approval request count, so an earlier
    message in a shared thread (the message that triggered the run, an approval
    of a previous request) cannot decide this one.  A reply is a command when
    the mention is followed by a deny keyword (denies) or by exactly an approve
    keyword (approves); anything else is ignored. Replies from users who fail
    ``is_authorized`` are skipped, so a non-approver cannot decide first.  Reply
    authorization (``allowed`` users / groups) is enforced by
    :meth:`BaseExternalApproval.poll` — this helper returns the raw Slack user
    id in ``decided_by`` so the base class's authorization hook decides
    whether to honour it.
    """
    bot_id = (options.bot_user_id or "").strip()
    if not bot_id:
        log.warning(
            "SlackExternalApproval.fetch_decision (mention_command): "
            "options.bot_user_id is empty; cannot identify mentions addressed "
            "to the bot — returning pending."
        )
        return ApprovalPollResult.pending()

    messages = await _fetch_replies_after(client=client, loop=loop, channel=channel, ts=ts)
    if messages is None:
        return ApprovalPollResult.pending()
    approve_kw = frozenset(_normalise(k) for k in options.approve_keywords or _APPROVE_KEYWORDS_DEFAULT)
    deny_kw = frozenset(_normalise(k) for k in options.deny_keywords or _DENY_KEYWORDS_DEFAULT)
    mention_marker = f"<@{bot_id}>"
    request_ts = _slack_ts(ts)

    for msg in messages:
        if msg.get("bot_id") or msg.get("subtype") == "bot_message":
            continue
        msg_ts = _slack_ts(msg.get("ts"))
        if request_ts is None or msg_ts is None or msg_ts <= request_ts:
            continue
        text = (msg.get("text") or "").strip()
        if not text.startswith(mention_marker):
            continue  # text before the mention ("no, <@bot> approve") makes the reply a hedge
        user = msg.get("user") or ""
        # Authorise before parsing: the text comes from any channel member, and a non-approver's reply must not
        # shadow an approver's later one.
        if is_authorized is not None and not await is_authorized(user):
            continue
        approved = _parse_decision(_strip_separator(text[len(mention_marker) :]), approve_kw, deny_kw)
        if approved is not None:
            return ApprovalPollResult.decided(approved=approved, decided_by=user)

    return ApprovalPollResult.pending()


async def _fetch_replies_after(*, client: Any, loop: Any, channel: str, ts: str) -> list[dict] | None:
    """Thread messages posted after the request, oldest first (paged); ``None`` when Slack cannot be read.

    ``oldest`` skips everything up to the request, so a request deep in a long thread is still reached.
    """
    messages: list[dict] = []
    cursor = ""
    for _ in range(_MAX_REPLY_PAGES):
        kwargs: dict[str, Any] = {"channel": channel, "ts": ts, "oldest": ts, "inclusive": False, "limit": 200}
        if cursor:
            kwargs["cursor"] = cursor
        try:
            resp = await loop.run_in_executor(None, lambda kw=kwargs: client.conversations_replies(**kw))
        except Exception as exc:
            log.warning(
                "SlackExternalApproval (mention_command): conversations.replies failed; returning pending: %s", exc
            )
            return None
        messages.extend(resp.get("messages") or [])
        cursor = (resp.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    return messages


def _defang_backtick_runs(text: str) -> str:
    """Split every run of backticks so args text can never close the code fence and forge text after it."""
    return re.sub(r"`(?=`)", "`" + _ZERO_WIDTH_SPACE, text)


def _slack_ts(value: Any) -> Decimal | None:
    """Parse a Slack message ts (``"1700000000.000100"``) exactly; ``None`` when malformed."""
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _strip_separator(tail: str) -> str:
    """Drop the ``:`` in ``<@bot>: approve``; leave ``<@bot>:+1:`` (an emoji shortcode) intact."""
    if tail.startswith(":") and (len(tail) == 1 or tail[1].isspace()):
        return tail[1:]
    return tail


def _normalise(text: str) -> str:
    """Lower-case, unify typographic quotes and collapse whitespace."""
    return " ".join(unicodedata.normalize("NFKC", text).translate(_QUOTES).casefold().split())


def _leads_with(text: str, keyword: str) -> bool:
    """True when *text* starts with *keyword* as a whole word / phrase."""
    if not text.startswith(keyword):
        return False
    rest = text[len(keyword) :]
    return not rest or not (keyword[-1].isalnum() or keyword[-1] == "_") or not (rest[0].isalnum() or rest[0] == "_")


def _strip_decoration(text: str) -> str:
    """Remove leading formatting and trailing formatting, ``.``/``!`` and positive emoji.

    A single backwards pass over indices: replies come from any channel member, so this must stay linear.
    """
    text = text.lstrip(_LEADING_DECORATION_CHARS)
    end = len(text)
    while end:
        if text[end - 1].isspace() or text[end - 1] in _DECORATION_CHARS:
            end -= 1
            continue
        for suffix in _TRAILING_SUFFIXES:
            if text.endswith(suffix, 0, end):
                end -= len(suffix)
                break
        else:
            break
    return text[:end]


def _parse_decision(tail: str, approve_kw: frozenset[str], deny_kw: frozenset[str]) -> bool | None:
    """Return True/False for a clear command in the text after the mention, else ``None``.

    Keywords are already normalised. A deny keyword leading the reply denies whatever follows it (the safe
    direction) and tolerates at least the decoration approving does. Approving needs the whole reply, minus
    decoration, to equal an approve keyword, so any hedge ("approve except prod", "approve only the first")
    leaves the request pending.
    """
    text = _normalise(tail)
    core = _strip_decoration(text)
    if any(_leads_with(core, kw) or _leads_with(text, kw) for kw in deny_kw):
        return False
    if text in approve_kw or core in approve_kw:
        return True
    return None


def _build_approval_message(
    req: ConfirmationRequest,
    approval_id: str,
    options: SlackApprovalOptions,
) -> tuple[str, list[dict]]:
    """Return (plain_text, blocks) for the approval-request message."""
    wf = req.metadata.get("workflow_name", "") if req.metadata else ""
    agent = req.agent_name or ""
    tool = req.tool_name or ""
    short_id = approval_id[:12]
    approve_emoji = options.approve_emoji
    deny_emoji = options.deny_emoji

    # Plain-text fallback (notifications / unfurl)
    mention_prefix = f"{options.mention} " if options.mention else ""
    plain = (
        f"{mention_prefix}🔐 abt approval request [{short_id}]: "
        f"agent '{agent}' wants to call `{tool}`. "
        f"React :{approve_emoji}: to approve or :{deny_emoji}: to deny."
    )

    # ---------- Block Kit ----------
    blocks: list[dict] = []

    # Header
    blocks.append(
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "🔐 Approval Required", "emoji": True},
        }
    )

    # Who is asking
    meta_lines: list[str] = []
    if options.mention:
        meta_lines.append(options.mention)
    if wf:
        meta_lines.append(f"*Workflow:* `{wf}`")
    if agent:
        meta_lines.append(f"*Agent:* `{agent}`")
    meta_lines.append(f"*Tool:* `{tool}`")
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(meta_lines)},
        }
    )

    # Tool arguments (if any). Shown in full across as many sections as needed: the approver must see exactly
    # what runs, so args beyond the display limit raise instead of being truncated.
    if req.tool_args:
        args_text = _defang_backtick_runs(render_tool_args_json(req.tool_args))
        chunks = [args_text[i : i + _ARGS_CHUNK_CHARS] for i in range(0, len(args_text), _ARGS_CHUNK_CHARS)]
        blocks.append({"type": "divider"})
        for index, chunk in enumerate(chunks, start=1):
            label = "*Arguments:*" if len(chunks) == 1 else f"*Arguments ({index}/{len(chunks)}):*"
            blocks.append(
                {
                    "type": "section",
                    "text": {"type": "mrkdwn", "text": f"{label}\n```\n{chunk}\n```"},
                }
            )

    # Instructions — mirror the active trigger mode so reviewers see the
    # canonical "how to decide" phrasing in the channel/thread.
    blocks.append({"type": "divider"})
    if options.trigger_mode == "mention_command":
        bot_mention = f"<@{options.bot_user_id}>" if options.bot_user_id else "@bot"
        approve_kw = (options.approve_keywords or list(_APPROVE_KEYWORDS_DEFAULT))[0]
        deny_kw = (options.deny_keywords or list(_DENY_KEYWORDS_DEFAULT))[0]
        instruction = (
            f"Reply in-thread with {bot_mention} *{approve_kw}* to approve "
            f"or {bot_mention} *{deny_kw}* to deny this action."
        )
    else:
        instruction = f"React with :{approve_emoji}: to *approve* or :{deny_emoji}: to *deny* this action."
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": instruction},
        }
    )

    # Footer — approval ID (and the args hash stored with it) for traceability
    footer = f"Approval ID: `{approval_id}`"
    if req.tool_args:
        footer += f" · Arguments hash: `{tool_args_hash(req.tool_args)}`"
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": footer}]})

    return plain, blocks
