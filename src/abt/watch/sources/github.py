"""GitHub event source — polls the repo Events API for PR/issue activity."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from abt.infra.http_redirect import urlopen_same_origin_headers
from abt.log import get_logger
from abt.watch.models import TriggerConfig, TriggerEvent
from abt.watch.sources._backoff import capped_exponential_backoff

logger = get_logger(__name__)

_EVENT_TYPE_MAP: dict[str, str] = {
    "PullRequestEvent": "pull_request",
    "PullRequestReviewEvent": "pull_request_review",
    "PullRequestReviewCommentEvent": "pull_request_review_comment",
    "IssueCommentEvent": "issue_comment",
    "IssuesEvent": "issues",
    "PushEvent": "push",
}


class GitHubPollEventSource:
    """GitHub event source using the repo Events API with polling.

    Supports ETag-based conditional requests to minimize API quota usage.
    """

    def __init__(self, trigger: TriggerConfig, *, credentials: dict[str, Any] | None = None) -> None:
        self._config = trigger.config
        self._filter = trigger.filter
        self._credentials = credentials or {}
        self._repo: str = self._config.get("repo", "")
        self._events_wanted: set[str] = set(self._config.get("events", ["pull_request"]))
        self._actions_wanted: set[str] = set(self._config.get("actions", []))
        self._poll_interval: float = float(self._config.get("poll_interval_seconds", 30))
        self._ignore_bots: bool = self._filter.get("ignore_bots", True)
        self._branches: set[str] = set(self._filter.get("branches", []))
        self._labels: set[str] = set(self._filter.get("labels", []))
        self._running = False
        self._last_event_id: str | None = None
        self._etag: str | None = None

    def _resolve_token(self) -> str:
        from abt.adapters.github.client import get_github_token

        token = get_github_token(token_override=self._credentials.get("token"))
        if not token:
            raise ValueError("GitHub trigger requires credentials.github.token or GITHUB_TOKEN env var")
        return token

    async def start(self) -> None:
        if not self._repo:
            raise ValueError("GitHub trigger requires config.repo as 'owner/name'")
        from abt.adapters.github.client import _github_owner_repo_segments

        self._repo = self._repo.strip()
        _github_owner_repo_segments(self._repo)  # fail fast on malformed repo
        self._resolve_token()
        self._running = True
        logger.info(
            "GitHub event source started (poll): repo=%s, events=%s, interval=%.0fs",
            self._repo,
            sorted(self._events_wanted),
            self._poll_interval,
        )

    async def stop(self) -> None:
        self._running = False
        logger.info("GitHub event source stopped")

    async def stream(self) -> AsyncIterator[TriggerEvent]:
        """Poll GitHub events API and yield matching TriggerEvents."""
        consecutive_errors = 0
        while self._running:
            try:
                events = await self._poll_events()
                consecutive_errors = 0
            except asyncio.CancelledError:
                raise
            except Exception:
                events = []
                consecutive_errors += 1
                if consecutive_errors == 1 or consecutive_errors % 10 == 0:
                    logger.warning(
                        "GitHub poll failed for %s (attempt %d)",
                        self._repo,
                        consecutive_errors,
                        exc_info=(consecutive_errors == 1),
                    )

            for ev in events:
                yield ev

            if not self._running:
                break

            await asyncio.sleep(capped_exponential_backoff(self._poll_interval, consecutive_errors))

    async def _poll_events(self) -> list[TriggerEvent]:
        """Fetch repo events, filter, and return new TriggerEvents since last poll."""
        from abt.adapters.github.client import (
            _GITHUB_API,
            _github_headers,
            _github_owner_repo_segments,
        )

        token = self._resolve_token()
        owner, name = _github_owner_repo_segments(self._repo)
        url = f"{_GITHUB_API}/repos/{quote(owner, safe='')}/{quote(name, safe='')}/events?per_page=100"

        headers = _github_headers(token)
        if self._etag:
            headers["If-None-Match"] = self._etag

        req = Request(url, headers=headers, method="GET")
        loop = asyncio.get_running_loop()

        try:
            status, response_headers, raw = await loop.run_in_executor(None, lambda: self._do_request(req))
        except (HTTPError, URLError, OSError) as exc:
            raise RuntimeError(f"GitHub events poll failed for {self._repo}: {exc}") from exc

        if status == 304:
            return []

        if "etag" in response_headers:
            self._etag = response_headers["etag"]

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise RuntimeError("GitHub events API returned invalid JSON") from exc

        if not isinstance(payload, list):
            return []

        # First successful poll (even if empty): seed watermark, emit nothing.
        if self._last_event_id is None:
            if payload:
                self._last_event_id = str(payload[0].get("id", ""))
            else:
                self._last_event_id = ""
            return []

        results: list[TriggerEvent] = []
        new_last_id: str | None = None

        for gh_event in payload:
            event_id = str(gh_event.get("id", ""))
            if not new_last_id:
                new_last_id = event_id

            if event_id == self._last_event_id:
                break

            trigger_event = self._convert_event(gh_event)
            if trigger_event is not None:
                results.append(trigger_event)

        if new_last_id:
            self._last_event_id = new_last_id

        results.reverse()
        return results

    @staticmethod
    def _do_request(req: Request) -> tuple[int, dict[str, str], bytes]:
        """Synchronous HTTP request — run in executor."""
        try:
            with urlopen_same_origin_headers(req, timeout=30) as resp:
                headers = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, headers, resp.read()
        except HTTPError as exc:
            if exc.code == 304:
                return 304, {}, b""
            raise

    def _convert_event(self, gh_event: dict[str, Any]) -> TriggerEvent | None:
        """Convert a GitHub event dict to TriggerEvent, applying filters."""
        gh_type = gh_event.get("type", "")
        event_type = _EVENT_TYPE_MAP.get(gh_type)
        if event_type is None or event_type not in self._events_wanted:
            return None

        payload = gh_event.get("payload", {})
        action = payload.get("action", "")

        if self._actions_wanted and action not in self._actions_wanted:
            return None

        actor = gh_event.get("actor", {})
        if self._ignore_bots and actor.get("type", "").lower() == "bot":
            return None

        if not self._passes_branch_filter(payload):
            return None

        if not self._passes_label_filter(payload):
            return None

        # scope_id=repo, thread_id=PR/issue number: TriggerEvent's fields are
        # source-agnostic (see models.py) so the dedup key and vars template
        # are identical in shape whether the source is Slack or GitHub.
        return TriggerEvent(
            source_type="github",
            event_type=event_type,
            scope_id=self._repo,
            thread_id=self._extract_thread_id(payload),
            user_id=actor.get("login"),
            text=self._extract_text(event_type, payload),
            raw={"type": gh_type, "action": action, "actor": actor, **payload},
            timestamp=self._parse_timestamp(gh_event),
            # GitHub's own event id: created_at only has second resolution, so two
            # distinct events on the same PR/issue within the same second would
            # otherwise collide on timestamp alone.
            event_id=str(gh_event.get("id", "")) or None,
        )

    def _passes_branch_filter(self, payload: dict[str, Any]) -> bool:
        if not self._branches:
            return True
        pr = payload.get("pull_request", {})
        if pr:
            head_ref = pr.get("head", {}).get("ref", "")
            base_ref = pr.get("base", {}).get("ref", "")
            return head_ref in self._branches or base_ref in self._branches
        ref = payload.get("ref", "")
        if ref:
            return ref.removeprefix("refs/heads/") in self._branches
        return True

    def _passes_label_filter(self, payload: dict[str, Any]) -> bool:
        if not self._labels:
            return True
        pr = payload.get("pull_request") or payload.get("issue") or {}
        pr_labels = {lb.get("name", "") for lb in (pr.get("labels") or [])}
        return bool(self._labels & pr_labels)

    @staticmethod
    def _extract_thread_id(payload: dict[str, Any]) -> str | None:
        pr = payload.get("pull_request") or payload.get("issue")
        if pr:
            return str(pr.get("number", ""))
        return payload.get("ref")

    @staticmethod
    def _extract_text(event_type: str, payload: dict[str, Any]) -> str | None:
        if event_type == "issue_comment":
            return (payload.get("comment") or {}).get("body", "")
        pr = payload.get("pull_request") or payload.get("issue")
        if pr:
            return pr.get("title", "")
        return None

    @staticmethod
    def _parse_timestamp(gh_event: dict[str, Any]) -> float:
        created = gh_event.get("created_at", "")
        if not created:
            return time.time()
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            return dt.timestamp()
        except (ValueError, TypeError):
            return time.time()
