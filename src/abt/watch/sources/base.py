"""Base protocol for event sources."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Protocol

from abt.watch.models import TriggerConfig, TriggerEvent


class EventSource(Protocol):
    """Protocol for pluggable event sources (Slack, Jira, GitHub, etc.)."""

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def stream(self) -> AsyncIterator[TriggerEvent]: ...


def build_event_source(trigger: TriggerConfig, *, credentials: dict[str, Any] | None = None) -> EventSource:
    """Factory: build the right EventSource from trigger config."""
    source_type = trigger.type.strip().lower()

    if source_type == "slack":
        from abt.watch.sources.slack import SlackBoltEventSource

        return SlackBoltEventSource(trigger, credentials=credentials)

    if source_type == "github":
        from abt.watch.sources.github import GitHubPollEventSource

        return GitHubPollEventSource(trigger, credentials=credentials)

    if source_type == "cron":
        from abt.watch.sources.cron import CronEventSource

        return CronEventSource(trigger, credentials=credentials)

    if source_type == "jira":
        from abt.watch.sources.jira import JiraPollEventSource

        return JiraPollEventSource(trigger, credentials=credentials)

    raise ValueError(f"Unknown trigger type '{trigger.type}'. Supported: slack, github, cron, jira")
