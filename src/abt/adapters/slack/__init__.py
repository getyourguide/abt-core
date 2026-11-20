"""Slack source provider and exposure dispatcher."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.infra._middleware_bridge import coerce_bool
from abt.integrations.slack.channel_digest import fetch_channel_digest
from abt.integrations.slack.client import slack_client
from abt.integrations.slack.thread import fetch_slack_thread_with_images
from abt.log import get_logger
from abt.sources.registry import format_thread_key as _format_thread_key
from abt.sources.registry import source_provider as _source_provider
from abt.sources.registry import source_thread_key as _source_thread_key

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Slack mrkdwn normalisation
# ---------------------------------------------------------------------------
#
# LLMs generate text in *standard Markdown* — ``**bold**`` for bold, bare user
# ids like ``U0MOCK00001`` when echoing a decider, fenced code blocks, etc.
# Slack's ``mrkdwn`` subset speaks a different dialect: ``*bold*`` for bold,
# ``<@Uxxx>`` for user mentions.  The consequence, if we post the raw LLM
# output into a ``section`` block with ``type: "mrkdwn"``:
#
# * ``**denied**``      → literal ``**denied**`` (no bold)
# * ``U0MOCK00001``     → literal id, not a clickable mention
#
# Normalising inside the adapter is agent-agnostic, LLM-agnostic, and composable: any agent that lands
# a final answer in Slack gets correct rendering without touching its prompt. Asking the LLM to emit
# mrkdwn through a SKILL is unreliable across models, runs, and temperatures, and every project would
# have to duplicate that skill.

#: Match code regions we must NOT rewrite.  Slack renders both triple-backtick
#: fences AND single-backtick inline spans as code, so normalising inside
#: either dialect could corrupt identifiers / examples the agent intentionally
#: formatted as code (e.g. ``the `**literal**` token``).  Fenced blocks are
#: matched first in the alternation so ``` …inline backticks… ``` stays intact.
_CODE_REGION_RE = re.compile(
    r"```.*?```"  # fenced block (non-greedy, DOTALL-aware)
    r"|`[^`\n]+?`",  # inline span: single backticks, no newline, non-empty
    re.DOTALL,
)

#: Match ``**bold**`` without consuming surrounding whitespace.  We accept
#: one or more non-asterisk characters so pathological ``****`` runs don't
#: collapse into ``**``.
_STD_BOLD_RE = re.compile(r"\*\*([^*\n][^*\n]*?)\*\*")

#: Match a bare Slack user id that is NOT already wrapped in ``<@…>`` and
#: NOT preceded by ``@`` (to leave ``@U…`` alone — Slack renders neither
#: form but ``@U…`` is likely a user-typed echo rather than an id to expand).
#: Slack user ids are ``U`` or ``W`` + 8–13 uppercase-alphanumeric chars.
_BARE_SLACK_USER_ID_RE = re.compile(r"(?<![<@\w])((?:U|W)[A-Z0-9]{8,13})(?![A-Z0-9>])")


def _normalise_to_mrkdwn(text: str) -> str:
    """Convert LLM-style Markdown to Slack mrkdwn.

    Transformations (applied OUTSIDE code regions only — both triple-backtick
    fences AND single-backtick inline spans):

    - ``**X**``  → ``*X*``  (bold)
    - ``Uxxx``   → ``<@Uxxx>``  (user mention)

    Italic (``*X*`` in standard Markdown) is deliberately NOT translated:
    in Slack's dialect ``*X*`` is already bold, and any mapping we pick
    would silently flip an LLM's emphasis.  Writers who need italics
    should emit ``_X_`` directly (handled identically by both dialects).
    """
    if not text:
        return text

    def _convert_segment(segment: str) -> str:
        segment = _STD_BOLD_RE.sub(r"*\1*", segment)
        segment = _BARE_SLACK_USER_ID_RE.sub(r"<@\1>", segment)
        return segment

    out: list[str] = []
    last = 0
    for match in _CODE_REGION_RE.finditer(text):
        out.append(_convert_segment(text[last : match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(_convert_segment(text[last:]))
    return "".join(out)


@_source_thread_key("slack_thread")
def slack_thread_key(
    *,
    credentials: dict[str, Any],
    config: dict[str, Any],
) -> str | None:
    """Return ``slack:{channel_id}:{thread_ts}`` or ``None`` when fields are missing."""
    channel_id = str(config.get("channel_id", "") or "").strip()
    thread_ts = str(config.get("thread_ts", "") or "").strip()
    return _format_thread_key("slack", channel_id, thread_ts) if channel_id and thread_ts else None


@_source_provider("slack_thread")
def slack_thread_provider(
    *,
    credentials: dict[str, str],
    config: dict[str, Any],
) -> str:
    """Fetch one Slack thread and return flattened markdown text.

    Image attachments are included by default: they're downloaded from the same API
    response and pushed to :func:`~abt.infra.llm.image_support.push_source_images` so the
    workflow can attach them to the LLM prompt as multimodal content blocks. Set
    ``config.include_images: false`` on the source block to opt out.
    """
    token = str(credentials.get("bot_token", "") or "").strip()
    if not token:
        raise ValueError("Slack source provider requires credentials.slack.bot_token")
    channel_id = str(config.get("channel_id", "") or "").strip()
    thread_ts = str(config.get("thread_ts", "") or "").strip()
    if not channel_id or not thread_ts:
        return ""
    raw_limit = config.get("max_messages", 100)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        limit = 100

    if not coerce_bool(config.get("include_images", True)):
        from abt.integrations.slack.thread import fetch_slack_thread

        return fetch_slack_thread(channel_id=channel_id, thread_ts=thread_ts, limit=limit, credentials=credentials)

    text, images = fetch_slack_thread_with_images(
        channel_id=channel_id,
        thread_ts=thread_ts,
        bot_token=token,
        limit=limit,
        credentials=credentials,
    )
    if images:
        from abt.infra.llm.image_support import push_source_images

        push_source_images(images)
    return text


def _parse_positive_config_number(raw: Any, *, field_name: str, caster: type) -> Any | None:
    """Parse an optional positive numeric config field; ``None`` passes through unset."""
    if raw is None:
        return None
    try:
        value = caster(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"slack_channel_digest config.{field_name} must be a {caster.__name__}, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"slack_channel_digest config.{field_name} must be positive, got {value!r}")
    return value


@_source_provider("slack_channel_digest")
def slack_channel_digest_provider(
    *,
    credentials: dict[str, str],
    config: dict[str, Any],
) -> str:
    """Fetch channel messages, each item separating the parent (problem) from thread replies (answers).

    Every filter below is optional and independent — set any subset, or none, to dump the whole
    scanned window as a plain channel digest.

    - ``config.reaction`` (optional): restricts matches to messages carrying this emoji. Omit to
      include every top-level message in the scanned window.
    - ``config.lookback_hours`` (optional, positive number): bounds the scan to messages posted in
      the last N hours — set this when the workflow is triggered repeatedly (e.g. a ``cron``
      trigger) so each run only re-scans its own window instead of the whole channel history.
    - ``config.max_messages`` (optional, positive integer): caps the number of digest items
      (most-recent-first) — unset means unbounded.
    - ``config.limit`` (optional, positive integer, default 200): page size of each
      ``conversations.history`` call, clamped to Slack's 200-message max per page. Distinct from
      ``max_messages`` — this bounds API call size, not digest item count.
    """
    channel_id = str(config.get("channel_id", "") or "").strip()
    reaction = str(config.get("reaction", "") or "").strip() or None
    if not channel_id:
        return ""
    limit = _parse_positive_config_number(config.get("limit"), field_name="limit", caster=int) or 200
    lookback_hours = _parse_positive_config_number(
        config.get("lookback_hours"), field_name="lookback_hours", caster=float
    )
    oldest = time.time() - lookback_hours * 3600 if lookback_hours is not None else None
    max_messages = _parse_positive_config_number(config.get("max_messages"), field_name="max_messages", caster=int)
    return fetch_channel_digest(
        channel_id=channel_id,
        reaction=reaction,
        limit=limit,
        oldest=oldest,
        max_messages=max_messages,
        credentials=credentials,
    )


_SECTION_BLOCK_MAX = 3000
_CONTEXT_ELEMENT_MAX = 2000


def _slack_footnote_enabled() -> bool:
    """Return True when footnotes should be attached to Slack messages.

    Behavior:
    - When the environment variable is unset or empty, footnotes are enabled by default.
    - When set, standard truthy values enable it: ``1``/``true``/``yes``/``on`` (case-insensitive).
    - Any other value (for example ``0``/``false``/``no``/``off``) disables it.
    """
    val = os.environ.get("ABT_SLACK_FOOTNOTE")
    if val is None or val.strip() == "":
        return True
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _build_slack_blocks(payload_text: str, footnote: str) -> list[dict[str, Any]]:
    """Return a Block Kit blocks array: section block(s) for the main text, context block for the footnote.

    Slack limits section block text to 3 000 characters and context element text to 2 000
    characters; long content is split into multiple section blocks automatically.

    The footnote (token/tool stats) goes into a context block — rendered as smaller secondary
    text below the message body — rather than being appended to the main text field.
    """
    blocks: list[dict[str, Any]] = []
    text = payload_text or ""
    for start in range(0, max(1, len(text)), _SECTION_BLOCK_MAX):
        chunk = text[start : start + _SECTION_BLOCK_MAX]
        if chunk:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": chunk}})
    if footnote:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": footnote[:_CONTEXT_ELEMENT_MAX]}],
            }
        )
    return blocks


@_exposure_dispatcher("slack")
def slack_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Post final result text to Slack channel or thread.

    Footnote behaviour is enabled by default. The environment variable
    :envvar:`ABT_SLACK_FOOTNOTE` may be used to override:

    - Unset / empty (default): footnotes are attached (Block Kit ``context`` block).
    - Set to ``0``/``false``/``no``/``off`` (case-insensitive): footnotes are disabled.
    - Set to ``1``/``true``/``yes``/``on``: footnotes are enabled.

    When a footnote is attached and present on *result*, the message is sent with Slack
    Block Kit: the main text goes into one or more ``section`` blocks and the footnote into a
    ``context`` block (rendered as smaller secondary text). The top-level ``text`` field
    always holds the plain payload for notifications and accessibility, and never includes
    the footnote.

    ``config.require_thread_ts`` (optional, default ``false``): a blank/missing
    ``thread_ts`` normally posts as a new top-level message — the documented way to
    have a workflow start a fresh channel post (e.g. a digest). Set this to ``true``
    for a workflow that is only ever supposed to *reply* (its ``thread_ts`` is meant
    to come from the triggering event, e.g. ``{{ event.thread_id }}``): if that
    template resolves empty — a missing/renamed var, a template typo, an upstream
    bug — the dispatcher raises instead of silently posting an orphaned, unthreaded
    message into the channel.

    ``config.attach_path`` (optional): a local file path (image, PDF, ...) to upload
    alongside the message instead of a plain ``chat.postMessage``. Absent/blank (the
    default) keeps the plain-text behavior — this is the per-exposure on/off switch,
    there is no separate boolean. Needs the ``files:write`` bot scope.

    Known limitation: Slack's file-upload API (``files.completeUploadExternal``, wrapped
    by ``files_upload_v2``) only accepts a plain-text ``initial_comment`` — it has no
    Block Kit support, unlike ``chat.postMessage``. So when a footnote is present
    alongside an attachment, it is concatenated into that plain-text comment instead of
    rendering as a distinct footer, and a warning is logged noting the degradation.

    A templated ``attach_path`` (e.g. an agent that only sometimes writes a report to a
    deterministic path) that resolves to a file that doesn't exist falls back to a plain
    text post with a warning logged, rather than failing the dispatch outright — the
    Slack reply is the workflow's primary deliverable, an occasional missing attachment
    should not drop it.
    """
    token = str(credentials.get("bot_token", "") or "").strip()
    if not token:
        raise ValueError("Slack dispatcher requires credentials.slack.bot_token")
    channel_id = str(config.get("channel_id", "") or "").strip()
    if not channel_id:
        raise ValueError("Slack dispatcher requires destination channel_id")
    thread_ts = str(config.get("thread_ts", "") or "").strip()
    if not thread_ts and coerce_bool(config.get("require_thread_ts")):
        raise ValueError(
            "Slack dispatcher config.require_thread_ts is set but thread_ts resolved empty — "
            "refusing to post as an unthreaded top-level message."
        )
    # Normalise standard Markdown → Slack mrkdwn so ``**bold**`` renders as
    # bold and bare Slack user ids (``U06BD1…``) expand into ``<@…>``
    # mentions.  Applied to the body only — the footnote is machine-
    # generated and already uses mrkdwn-safe syntax.
    payload_text = _normalise_to_mrkdwn(build_exposure_payload(result))
    footnote = (result.footnote or "").strip()
    client = slack_client(token)

    attach_path = str(config.get("attach_path", "") or "").strip()
    if attach_path:
        path = Path(attach_path)
        if path.is_file():
            has_footer = bool(footnote) and _slack_footnote_enabled()
            if has_footer:
                logger.warning(
                    "Slack dispatcher config.attach_path is set alongside a footnote; "
                    "files_upload_v2's initial_comment has no Block Kit support, so the "
                    "footnote will be concatenated into the plain-text comment instead of "
                    "rendering as a separate footer"
                )
            comment = f"{payload_text}\n\n{footnote}" if has_footer else payload_text
            upload_kwargs: dict[str, Any] = {"channel": channel_id, "file": str(path), "initial_comment": comment}
            if thread_ts:
                upload_kwargs["thread_ts"] = thread_ts
            client.files_upload_v2(**upload_kwargs)
            return
        logger.warning("Slack dispatcher config.attach_path %r does not exist; posting text-only", attach_path)

    kwargs: dict[str, Any] = {"channel": channel_id, "text": payload_text}
    if thread_ts:
        kwargs["thread_ts"] = thread_ts
    if footnote and _slack_footnote_enabled():
        kwargs["blocks"] = _build_slack_blocks(payload_text, footnote)
    client.chat_postMessage(**kwargs)


__all__ = ["slack_channel_digest_provider", "slack_dispatcher", "slack_thread_key", "slack_thread_provider"]
