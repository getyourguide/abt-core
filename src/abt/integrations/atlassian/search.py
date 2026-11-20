"""Shared Atlassian search — single choke point for retrievers and agent tools."""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

from abt.integrations._resilience import IntegrationError, integration_error_from_http_status, with_retry
from abt.integrations.atlassian.client import confluence_base_url, confluence_client, jira_client
from abt.integrations.atlassian.markdown import html_to_markdown

_DEFAULT_JIRA_FIELDS = "summary,status,assignee,priority,description"
_JIRA_DETAIL_FIELDS = [
    "summary",
    "status",
    "issuetype",
    "priority",
    "resolution",
    "assignee",
    "reporter",
    "labels",
    "components",
    "fixVersions",
    "created",
    "updated",
    "parent",
    "issuelinks",
    "description",
]
# One page of a Confluence page read; with the header and note it stays inside the tool output cap.
_PAGE_CHARS = 60_000


def _escape_quoted(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _is_jira_project_key(key: str) -> bool:
    """Validate a Jira project key (e.g. ENG, DA_2): uppercase ASCII, digits and ``_``."""
    if not key or not key.isascii() or not key[0].isupper() or not key[0].isalpha():
        return False
    return all(c.isupper() or c.isdigit() or c == "_" for c in key)


# Confluence space keys are not Jira project keys: they keep the case shown in the space URL
# (``/wiki/spaces/Engineering/``) and personal spaces use ``~<username|accountId>``. The charset
# excludes whitespace, quotes, backslashes, commas and parentheses, so a key can never break
# out of the quoted CQL literal it is interpolated into.
_CONFLUENCE_SPACE_KEY = re.compile(r"~?[A-Za-z0-9][A-Za-z0-9_.:-]*")


def _is_confluence_space_key(key: str) -> bool:
    return _CONFLUENCE_SPACE_KEY.fullmatch(key) is not None


def _split_atlassian_keys(raw: str, *, label: str, is_valid: Callable[[str], bool], hint: str) -> list[str]:
    keys = [k.strip() for k in raw.split(",") if k.strip()]
    for key in keys:
        if not is_valid(key):
            raise ValueError(f"Invalid {label} key {key!r}; {hint}")
    return keys


def strip_html(text: str) -> str:
    """Remove HTML tags, drop style/script blocks, decode entities and collapse whitespace."""
    text = re.sub(r"<(style|script)\b.*?</\1>", " ", text, flags=re.IGNORECASE | re.DOTALL)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


# The most comments jira_view will show; the tool validates its argument against this.
_MAX_COMMENTS = 50
_JIRA_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-\d+")


def extract_jira_issue_key(issue_key_or_url: str) -> str:
    """Issue key from a bare key, a ``/browse/KEY-1`` URL or a board URL carrying ``selectedIssue``."""
    text = issue_key_or_url.strip()
    if not text:
        raise ValueError("issue_key must not be empty")
    candidate = text
    if "://" in text:
        parsed = urlparse(text)
        selected = parse_qs(parsed.query).get("selectedIssue")
        candidate = selected[0] if selected else parsed.path.rstrip("/").rsplit("/", 1)[-1]
    key = candidate.strip().upper()
    if _JIRA_ISSUE_KEY.fullmatch(key):
        return key
    raise ValueError(f"Could not find a Jira issue key in {text!r}. Pass a key like ENG-123 or a /browse/ENG-123 URL.")


def _tiny_link_to_page_id(tiny: str) -> str:
    """Decode the ``/wiki/x/<code>`` short link: the page id as little-endian bytes in URL-safe base64.

    Confluence drops trailing zero sextets, so a length of 1 mod 4 is padded back with ``A``.
    """
    b64 = tiny.replace("-", "+").replace("_", "/")
    if len(b64) % 4 == 1:
        b64 += "A"
    b64 += "=" * (-len(b64) % 4)
    try:
        page_id = int.from_bytes(base64.b64decode(b64), "little")
    except ValueError as exc:
        raise ValueError(f"Could not decode the Confluence short link {tiny!r}.") from exc
    return str(page_id)


_PAGE_PATH = re.compile(r"/pages/(?:edit-v2/|edit/)?(\d+)(?:/|$)")
_TINY_PATH = re.compile(r"/wiki/x/([A-Za-z0-9_-]+)/?$")


def parse_confluence_page_ref(page_id_or_url: str) -> str:
    """Extract a Confluence page ID from a numeric ID or a page, legacy ``viewpage.action`` or short-link URL."""
    text = page_id_or_url.strip()
    if not text:
        raise ValueError("page_id must not be empty")
    if text.isdigit():
        return text
    parsed = urlparse(text)
    legacy = parse_qs(parsed.query).get("pageId")
    if legacy and legacy[0].isdigit():
        return legacy[0]
    if match := _PAGE_PATH.search(parsed.path):
        return match.group(1)
    if match := _TINY_PATH.search(parsed.path):
        return _tiny_link_to_page_id(match.group(1))
    raise ValueError(
        f"Could not parse Confluence page ID from {text!r}. "
        "Pass a numeric page_id or a wiki URL (/pages/<id>, viewpage.action?pageId=<id> or /wiki/x/<code>)."
    )


_STATUS_HINTS = {
    401: "Check credentials.atlassian username and api_token; API tokens expire.",
    404: "It does not exist, or this account cannot see it.",
}


def _error_parts(body: dict[str, Any]) -> list[str]:
    """Messages from Jira (``errorMessages`` + field ``errors`` map) and Confluence (``message``, or v2 ``errors`` list)."""
    messages = body.get("errorMessages") or []
    parts = [str(m) for m in ([messages] if isinstance(messages, str) else messages)]
    errors = body.get("errors")
    if isinstance(errors, dict):
        parts += [f"{field}: {message}" for field, message in errors.items()]
    elif isinstance(errors, list):
        for item in errors:
            parts.append(
                ": ".join(str(item[k]) for k in ("title", "detail", "message") if item.get(k))
                if isinstance(item, dict)
                else str(item)
            )
    if body.get("message"):
        parts.append(str(body["message"]))
    return [p for p in parts if p]


def _service_message(exc: Exception) -> str:
    """The service's own error text, without the SDK's request URL and response-header dump."""
    raw = getattr(exc, "text", None) or getattr(getattr(exc, "response", None), "text", None) or ""
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if isinstance(body, dict) and (parts := _error_parts(body)):
        return "; ".join(parts)
    text = " ".join(str(raw).split())
    return text[:500] if text else (str(exc).strip().splitlines() or [type(exc).__name__])[0]


def _raise_atlassian_error(context: str, exc: Exception) -> None:
    status_code = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "status_code", None)
    message = f"{context} failed: {_service_message(exc)}"
    if status_code is not None:
        code = int(status_code)
        raise integration_error_from_http_status(message, code, hint=_STATUS_HINTS.get(code)) from exc
    raise IntegrationError(message, retryable=False) from exc


def _atlassian_call(context: str, fn: Any) -> Any:
    return with_retry(lambda: fn(), attempts=3)


def _more_results_note(shown: int, *, narrow_with: str) -> str:
    return f"\n\n[NOTE] More results exist beyond these {shown}; narrow with {narrow_with} to see them."


def build_confluence_cql(
    query: str,
    *,
    spaces: str | None = None,
    cql_extra: str | None = None,
) -> str:
    """Build CQL for free-text page search."""
    # CQL text search runs the literal through Lucene, which rejects a lone trailing backslash.
    text = query.strip().rstrip("\\").rstrip()
    if not text.strip():
        raise ValueError("query has no searchable text; pass keywords.")
    cql = f'text ~ "{_escape_quoted(text)}" AND type = page'
    spaces_raw = (spaces or "").strip()
    if spaces_raw:
        keys = _split_atlassian_keys(
            spaces_raw,
            label="Confluence space",
            is_valid=_is_confluence_space_key,
            hint="use the key from the space URL (/wiki/spaces/<KEY>/), e.g. MOCK, Engineering or ~accountId",
        )
        if keys:
            space_list = ", ".join(f'"{_escape_quoted(k)}"' for k in keys)
            cql += f" AND space IN ({space_list})"
    extra = (cql_extra or "").strip()
    if extra:
        cql += f" AND {extra}"
    return cql + " ORDER BY lastmodified DESC"


def format_confluence_results(
    results: list[dict[str, Any]],
    *,
    base_url: str,
    include_body: bool = True,
    more: bool = False,
    cql: str | None = None,
) -> str:
    """Format CQL ``results`` list as markdown."""
    if not results:
        return "(no Confluence results found" + (f" for CQL: {cql})" if cql else ")")
    page_base = confluence_base_url(base_url)
    lines: list[str] = []
    for item in results:
        content = item.get("content") or item
        title = str(content.get("title", ""))
        space_key = (content.get("space") or {}).get("key", "")
        page_id = str(content.get("id", ""))
        page_url = (
            f"{page_base}/wiki/spaces/{space_key}/pages/{page_id}"
            if page_id and space_key
            else (f"{page_base}/wiki/pages/{page_id}" if page_id else "")
        )

        body_html = ""
        if include_body:
            body_html = ((content.get("body") or {}).get("view") or {}).get("value", "") or (item.get("excerpt") or "")
        body_text = strip_html(body_html)[:800] if body_html else ""

        header = f"## {title}"
        if page_url:
            header += f"\n{page_url}"
        if space_key:
            header += f"\nSpace: {space_key}"
        if modified := str(item.get("lastModified") or "")[:10]:
            header += f"\nUpdated: {modified}"
        lines.append(header + (f"\n{body_text}" if body_text else ""))
    text = "\n\n".join(lines)
    return (
        text + _more_results_note(len(results), narrow_with="spaces, more specific keywords or a CQL filter")
        if more
        else text
    )


def _confluence_statement(query: str, *, spaces: str | None, cql_extra: str | None, cql: str | None) -> str:
    """The CQL to run: a raw *cql* as given, else built from *query*. Mixing the two is ambiguous, so it is refused."""
    raw = (cql or "").strip()
    if raw:
        if query.strip() or (spaces or "").strip():
            raise ValueError("Pass either query (with optional spaces) or cql, not both.")
        return raw
    if not query.strip():
        raise ValueError("Pass query (keywords) or cql.")
    return build_confluence_cql(query, spaces=spaces, cql_extra=cql_extra)


def search_confluence_pages(
    *,
    query: str = "",
    spaces: str | None = None,
    limit: int = 5,
    include_body: bool = True,
    cql_extra: str | None = None,
    cql: str | None = None,
    cloud: bool = True,
    credentials: dict[str, str] | None = None,
) -> str:
    """Search Confluence pages via CQL; returns markdown."""
    statement = _confluence_statement(query, spaces=spaces, cql_extra=cql_extra, cql=cql)
    client, url = confluence_client(credentials, context="confluence_search", cloud=cloud)
    max_results = min(max(1, limit), 25)
    # /rest/api/search wraps each page in ``content``; unprefixed expands apply to the wrapper and are ignored.
    expand = "content.space,content.title,content.body.view" if include_body else "content.space,content.title"

    def _call() -> Any:
        try:
            return client.cql(statement, limit=max_results, expand=expand)
        except Exception as exc:
            _raise_atlassian_error("confluence_search", exc)
            raise  # unreachable

    response = _atlassian_call("confluence_search", _call) or {}
    results = response.get("results", [])
    more = (response.get("totalSize") or 0) > len(results)
    return format_confluence_results(
        results, base_url=url, include_body=include_body, more=more, cql=statement if cql else None
    )


def _jql_statement(query: str, *, projects: str | None, jql_extra: str | None, jql: str | None) -> str:
    """The JQL to run: a raw *jql* as given, else built from *query*. Mixing the two is ambiguous, so it is refused."""
    raw = (jql or "").strip()
    if raw:
        if query.strip() or (projects or "").strip():
            raise ValueError("Pass either query (with optional projects) or jql, not both.")
        return raw
    if not query.strip():
        raise ValueError("Pass query (keywords) or jql.")
    return build_jira_jql(query, projects=projects, jql_extra=jql_extra)


def build_jira_jql(
    query: str,
    *,
    projects: str | None = None,
    jql_extra: str | None = None,
) -> str:
    """Build JQL for free-text issue search."""
    jql = f'text ~ "{_escape_quoted(query)}"'
    projects_raw = (projects or "").strip()
    if projects_raw:
        keys = _split_atlassian_keys(
            projects_raw,
            label="Jira project",
            is_valid=_is_jira_project_key,
            hint="expected format like ENG or DA",
        )
        if keys:
            project_list = ", ".join(keys)
            jql += f" AND project IN ({project_list})"
    extra = (jql_extra or "").strip()
    if extra:
        jql += f" AND {extra}"
    return jql + " ORDER BY updated DESC"


def format_jira_issues(
    issues: list[Any],
    *,
    base_url: str,
    include_description: bool = True,
    more: bool = False,
    jql: str | None = None,
) -> str:
    """Format Jira issues as markdown."""
    if not issues:
        return "(no Jira issues found" + (f" for JQL: {jql})" if jql else ")")
    site = base_url.rstrip("/")
    lines: list[str] = []
    for issue in issues:
        key = str(issue.key)
        f = issue.fields
        summary = str(getattr(f, "summary", "") or "")
        status = str(getattr(getattr(f, "status", None), "name", "") or "")
        assignee = str(getattr(getattr(f, "assignee", None), "displayName", "") or "unassigned")
        priority = str(getattr(getattr(f, "priority", None), "name", "") or "")
        issue_url = f"{site}/browse/{key}"

        header = f"## [{key}] {summary}\n{issue_url}"
        meta_parts = []
        if status:
            meta_parts.append(f"status: {status}")
        if priority:
            meta_parts.append(f"priority: {priority}")
        if assignee:
            meta_parts.append(f"assignee: {assignee}")
        if meta_parts:
            header += "\n" + " · ".join(meta_parts)

        description = ""
        if include_description:
            raw_desc = str(getattr(f, "description", "") or "")
            description = strip_html(raw_desc)[:600]

        lines.append(header + (f"\n{description}" if description else ""))
    text = "\n\n".join(lines)
    return (
        text + _more_results_note(len(issues), narrow_with="projects, more specific keywords or a JQL filter")
        if more
        else text
    )


def search_jira_issues(
    *,
    query: str = "",
    projects: str | None = None,
    limit: int = 10,
    fields: str | None = None,
    jql_extra: str | None = None,
    jql: str | None = None,
    include_description: bool = True,
    credentials: dict[str, str] | None = None,
) -> str:
    """Search Jira issues via JQL; returns markdown."""
    statement = _jql_statement(query, projects=projects, jql_extra=jql_extra, jql=jql)
    client, url = jira_client(credentials, context="jira_search")
    max_results = min(max(1, limit), 50)
    fields_str = (fields or _DEFAULT_JIRA_FIELDS).strip()
    field_list = [f.strip() for f in fields_str.split(",") if f.strip()]

    def _call() -> Any:
        try:
            return client.search_issues(statement, maxResults=max_results, fields=field_list)
        except Exception as exc:
            _raise_atlassian_error("jira_search", exc)
            raise

    issues = _atlassian_call("jira_search", _call)
    # Cloud's enhanced search has no total; a next-page token is the only sign that more matched.
    more = getattr(issues, "nextPageToken", None) is not None
    return format_jira_issues(
        issues, base_url=url, include_description=include_description, more=more, jql=statement if jql else None
    )


def _person(user: Any, *, missing: str) -> str:
    """``Name (accountId)``; the id is what a ``[~accountid:…]`` mention needs. *missing* names an absent user."""
    if user is None:
        return missing
    name = str(getattr(user, "displayName", "") or "unknown")
    account_id = getattr(user, "accountId", None)
    return f"{name} ({account_id})" if account_id else name


def _timestamp(value: Any) -> str:
    return re.sub(r"\.\d+", "", str(value or ""))


def _named(items: Any) -> str:
    return ", ".join(str(getattr(i, "name", i)) for i in items or [])


def _issue_link_lines(links: Any) -> list[str]:
    lines = []
    for link in links or []:
        outward = getattr(link, "outwardIssue", None)
        other = outward or getattr(link, "inwardIssue", None)
        if other is None:
            continue
        kind = link.type.outward if outward else link.type.inward
        summary = getattr(getattr(other, "fields", None), "summary", "") or ""
        status = getattr(getattr(getattr(other, "fields", None), "status", None), "name", "")
        lines.append(f"- {kind} {other.key}: {summary}" + (f" [{status}]" if status else ""))
    return lines


def _issue_header_lines(issue: Any, site: str) -> list[str]:
    f = issue.fields
    parent = getattr(f, "parent", None)
    facts = [
        ("Type", getattr(getattr(f, "issuetype", None), "name", "")),
        ("Status", getattr(getattr(f, "status", None), "name", "")),
        ("Priority", getattr(getattr(f, "priority", None), "name", "")),
        ("Resolution", getattr(getattr(f, "resolution", None), "name", "")),
        ("Assignee", _person(getattr(f, "assignee", None), missing="unassigned")),
        ("Reporter", _person(getattr(f, "reporter", None), missing="")),
        ("Labels", _named(getattr(f, "labels", None))),
        ("Components", _named(getattr(f, "components", None))),
        ("Fix versions", _named(getattr(f, "fixVersions", None))),
        ("Created", _timestamp(getattr(f, "created", ""))),
        ("Updated", _timestamp(getattr(f, "updated", ""))),
        ("Parent", f"{parent.key}: {parent.fields.summary}" if parent is not None else ""),
    ]
    lines = [f"# [{issue.key}] {getattr(f, 'summary', '')}", f"{site}/browse/{issue.key}", ""]
    return lines + [f"- **{label}**: {value}" for label, value in facts if value]


def _comment_blocks(fetched: list[Any], limit: int) -> list[str]:
    """Newest-first comment blocks; *fetched* holds up to ``limit + 1`` rows, the extra one only proving older ones exist."""
    shown = fetched[:limit]
    if not shown:
        return []
    blocks = [f"## Comments (newest first, {len(shown)} shown)"]
    for comment in shown:
        author = _person(getattr(comment, "author", None), missing="unknown author")
        blocks.append(f"### {author} · {_timestamp(getattr(comment, 'created', ''))}\n{getattr(comment, 'body', '')}")
    if len(fetched) > limit:
        blocks.append(
            "[NOTE] Older comments exist; raise comments to read them."
            if limit < _MAX_COMMENTS
            else f"[NOTE] Older comments exist beyond the {_MAX_COMMENTS} newest, which is the most this tool shows."
        )
    return blocks


def format_jira_issue_detail(
    issue: Any, *, base_url: str, fetched_comments: list[Any] | None = None, comments: int = 10
) -> str:
    """One issue in full: facts, links, the whole description and the newest comments (newest first)."""
    f = issue.fields
    parts = ["\n".join(_issue_header_lines(issue, base_url.rstrip("/")))]
    if link_lines := _issue_link_lines(getattr(f, "issuelinks", None)):
        parts.append("## Links\n" + "\n".join(link_lines))
    if description := str(getattr(f, "description", "") or "").strip():
        parts.append(f"## Description\n{description}")
    parts.extend(_comment_blocks(fetched_comments or [], comments))
    return "\n\n".join(parts)


def fetch_jira_issue(
    issue_key: str,
    *,
    comments: int = 10,
    credentials: dict[str, str] | None = None,
) -> str:
    """Fetch one Jira issue by key or URL (e.g. ENG-123); returns markdown."""
    key = extract_jira_issue_key(issue_key)
    client, url = jira_client(credentials, context="jira_view")

    def _issue() -> Any:
        try:
            return client.issue(key, fields=_JIRA_DETAIL_FIELDS)
        except Exception as exc:
            _raise_atlassian_error("jira_view", exc)
            raise

    def _newest_comments() -> list[Any]:
        # The issue's own ``comment`` field is capped (20 of 22 on a long issue); this endpoint pages exactly.
        try:
            return list(client.comments(key, order_by="-created", max_results=comments + 1) or [])
        except Exception as exc:
            _raise_atlassian_error("jira_view", exc)
            raise

    issue = _atlassian_call("jira_view", _issue)
    fetched = _atlassian_call("jira_view", _newest_comments) if comments > 0 else []
    return format_jira_issue_detail(issue, base_url=url, fetched_comments=fetched, comments=comments)


def _page_slice(text: str, offset: int) -> tuple[str, int | None]:
    """One page of *text* from *offset*, cut at a line end, and where the next page starts (None at the end)."""
    if offset >= len(text):
        raise ValueError(f"offset {offset} is past the end of the page ({len(text)} characters).")
    end = offset + _PAGE_CHARS
    if end >= len(text):
        return text[offset:], None
    line_end = text.rfind("\n", offset, end)
    if line_end > offset:
        end = line_end + 1
    return text[offset:end], end


def fetch_confluence_page(
    *,
    page_id: str,
    offset: int = 0,
    credentials: dict[str, str] | None = None,
) -> str:
    """Fetch one Confluence page as Markdown, one page of characters from *offset* (runtime drill-down)."""
    resolved_id = parse_confluence_page_ref(page_id)
    client, url = confluence_client(credentials, context="confluence_view")

    def _call() -> Any:
        try:
            return client.get_page_by_id(page_id=resolved_id, expand="body.view,version,space,title")
        except Exception as exc:
            _raise_atlassian_error("confluence_view", exc)
            raise

    page = _atlassian_call("confluence_view", _call) or {}
    text = html_to_markdown(((page.get("body") or {}).get("view") or {}).get("value", ""), base_url=url)
    if not text:
        raise IntegrationError(
            f"Confluence page {resolved_id!r} has no extractable text",
            hint="Try confluence_search to find a valid page_id.",
        )
    title = str(page.get("title") or resolved_id)
    space = str((page.get("space") or {}).get("key") or "")
    updated = str(((page.get("version") or {}).get("when")) or "")[:10]
    facts = " · ".join(p for p in (f"Space: {space}" if space else "", f"Updated: {updated}" if updated else "") if p)
    chunk, next_offset = _page_slice(text, offset)
    out = f"# {title}\n{facts}\n\n{chunk}" if facts else f"# {title}\n\n{chunk}"
    if next_offset is not None:
        out += (
            f"\n\n[NOTE] Characters {offset}-{next_offset} of {len(text)}. "
            f"Call again with offset={next_offset} to read on."
        )
    return out
