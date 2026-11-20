"""Built-in retriever implementations."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from abt.integrations.atlassian.search import search_confluence_pages, search_jira_issues
from abt.integrations.slack.search import search_slack_messages

# ``ddgs`` (DuckDuckGo) deadlocks when multiple ``DDGS()`` sessions run concurrently
# in threads — serialize web_search I/O so parallel retriever jobs remain safe.
_web_search_lock = threading.Lock()

__all__ = [
    "ConfluenceSearchRetriever",
    "DuckDuckGoWebSearchRetriever",
    "JiraSearchRetriever",
    "SlackSearchRetriever",
    "confluence_search_retriever",
    "jira_search_retriever",
    "slack_search_retriever",
    "web_search_retriever",
]


class DuckDuckGoWebSearchRetriever:
    """Free web search via the optional ``ddgs`` package (DuckDuckGo-backed, no API key)."""

    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        del project_root, credentials
        try:
            from ddgs import DDGS  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                "The web_search retriever requires the optional dependency. "
                "Install with: uv pip install 'abt-core[web-search] @ git+https://github.com/getyourguide/abt-core.git' (installs the `ddgs` package)."
            ) from exc
        max_results = int(config.get("max_results", 5))
        with _web_search_lock:
            with DDGS() as ddgs:
                results = list(ddgs.text(query, max_results=max_results))
        if not results:
            return "(no web results found)"
        lines: list[str] = []
        for r in results:
            title = str(r.get("title", ""))
            href = str(r.get("href", ""))
            body = str(r.get("body", ""))
            lines.append(f"## {title}\n{href}\n{body}")
        return "\n\n".join(lines)


class ConfluenceSearchRetriever:
    """Confluence search via CQL using the ``atlassian-python-api`` package.

    Credentials (from ``profiles.yaml`` under the matching namespace):

    .. code-block:: yaml

        credentials:
          atlassian:              # shared with jira_search
            url: https://your-org.atlassian.net
            username: your@email.com
            api_token: your-api-token

    Config keys (all optional):

    * ``max_results`` — number of pages to fetch (default 5, max 25).
    * ``spaces`` — comma-separated Confluence space keys to restrict the search
      (e.g. ``"ENG,OPS"``). When omitted the query searches all accessible spaces.
    * ``include_body`` — ``true`` (default) to append page body excerpt;
      ``false`` for title+URL only.
    * ``cql_extra`` — additional raw CQL clause appended with ``AND``
      (e.g. ``"ancestor=12345"``).
    * ``cloud`` — ``true`` (default) for Atlassian Cloud; set to ``false``
      for Confluence Server / Data Center.
    """

    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        del project_root
        cloud = str(config.get("cloud", "true")).lower() not in ("false", "0", "no")
        max_results = min(int(config.get("max_results", 5)), 25)
        include_body = str(config.get("include_body", "true")).lower() not in ("false", "0", "no")
        spaces_raw = str(config.get("spaces", "")).strip() or None
        cql_extra = str(config.get("cql_extra", "")).strip() or None
        try:
            return search_confluence_pages(
                query=query,
                spaces=spaces_raw,
                limit=max_results,
                include_body=include_body,
                cql_extra=cql_extra,
                cloud=cloud,
                credentials=credentials,
            )
        except Exception as exc:
            from abt.integrations._resilience import format_integration_error

            return format_integration_error(exc)


class JiraSearchRetriever:
    """Jira issue search via JQL using the ``jira`` package.

    Credentials (from ``profiles.yaml`` under the matching namespace):

    .. code-block:: yaml

        credentials:
          atlassian:              # shared with search
            url: https://your-org.atlassian.net
            username: your@email.com
            # For Atlassian Cloud use an API token; for Server use a password.
            api_token: your-api-token

    Config keys (all optional):

    * ``max_results`` — issues to return (default 10, max 50).
    * ``projects`` — comma-separated Jira project keys to restrict the search
      (e.g. ``"ENG,OPS"``). When omitted the query searches all accessible projects.
    * ``fields`` — comma-separated field names to include in output
      (default: ``"summary,status,assignee,priority,description"``).
    * ``jql_extra`` — additional raw JQL clause appended with ``AND``
      (e.g. ``"sprint in openSprints()"``).
    * ``include_description`` — ``true`` (default) to include a truncated description.
    """

    _DEFAULT_FIELDS = "summary,status,assignee,priority,description"

    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        del project_root
        max_results = min(int(config.get("max_results", 10)), 50)
        fields_str = str(config.get("fields", self._DEFAULT_FIELDS)).strip()
        projects_raw = str(config.get("projects", "")).strip() or None
        jql_extra = str(config.get("jql_extra", "")).strip() or None
        include_description = str(config.get("include_description", "true")).lower() not in (
            "false",
            "0",
            "no",
        )
        try:
            return search_jira_issues(
                query=query,
                projects=projects_raw,
                limit=max_results,
                fields=fields_str,
                jql_extra=jql_extra,
                include_description=include_description,
                credentials=credentials,
            )
        except Exception as exc:
            from abt.integrations._resilience import format_integration_error

            return format_integration_error(exc)


class SlackSearchRetriever:
    """Slack message search via ``conversations.history`` keyword scan.

    Credentials (from ``profiles.yaml``):

    .. code-block:: yaml

        credentials:
          slack:
            bot_token: xoxb-…

    Config keys:

    * ``channels`` — comma-separated conversation IDs (C/G/D/…), at most 3. Required unless the credentials hold a
      ``user_token``, which switches to workspace search.
    * ``match_mode`` — ``phrase`` (substring, default) or ``token`` (all query words must appear).
    * ``max_results`` — hits to return (default 10, max 25).
    """

    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        del project_root
        max_results = min(int(config.get("max_results", 10)), 25)
        channels_raw = str(config.get("channels", "")).strip() or None
        raw_mode = config.get("match_mode")
        match_mode = str(raw_mode).strip() if raw_mode else "phrase"
        return search_slack_messages(
            query=query,
            channels=channels_raw,
            limit=max_results,
            match_mode=match_mode,
            credentials=credentials,
        )


web_search_retriever = DuckDuckGoWebSearchRetriever()
confluence_search_retriever = ConfluenceSearchRetriever()
jira_search_retriever = JiraSearchRetriever()
slack_search_retriever = SlackSearchRetriever()
