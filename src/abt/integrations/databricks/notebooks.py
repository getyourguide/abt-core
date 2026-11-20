"""Databricks workspace notebook/file listing and export via databricks-sdk."""

from __future__ import annotations

import base64
from typing import Any

from abt.integrations.databricks.client import call_databricks, get_databricks_client
from abt.integrations.databricks.utils import (
    clamp_limit,
    enum_value,
    extract_command_id,
    extract_notebook_object_id,
    is_editor_notebook_url,
    more_results_line,
    take_page,
)
from abt.packages.tool_output import resolve_output_limit


def list_workspace_notebooks(
    path: str = "/",
    *,
    recursive: bool = False,
    limit: int = 50,
    credentials: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    client = get_databricks_client(credentials)
    cap = clamp_limit(limit, default=50, maximum=500)
    # The SDK walks sub-directories lazily, so stopping at the cap never loads the rest of the tree.
    objects, more = call_databricks(
        f"workspace.list({path})", lambda: take_page(client.workspace.list(path, recursive=recursive), cap)
    )
    items: list[dict[str, Any]] = []
    for obj in objects:
        items.append(
            {
                "path": obj.path,
                "object_type": enum_value(obj.object_type),
                "language": enum_value(obj.language),
            }
        )
    return items, more


def format_notebook_list_markdown(items: list[dict[str, Any]], *, path: str, more: bool = False) -> str:
    if not items:
        return f"No workspace objects found under `{path}`."
    lines = [f"# Workspace objects under `{path}`", ""]
    for obj in items:
        lang = f", {obj['language']}" if obj.get("language") else ""
        lines.append(f"- `{obj.get('path')}` ({obj.get('object_type')}{lang})")
    text = "\n".join(lines)
    return text + more_results_line(len(items), narrow_with="a deeper path") if more else text


def list_workspace_notebooks_markdown(
    path: str = "/",
    *,
    recursive: bool = False,
    limit: int = 50,
    credentials: dict[str, str] | None = None,
) -> str:
    """List workspace notebooks; returns markdown (single choke point for tools and retrievers)."""
    items, more = list_workspace_notebooks(path, recursive=recursive, limit=limit, credentials=credentials)
    return format_notebook_list_markdown(items, path=path, more=more)


def _export_format_source() -> Any:
    from databricks.sdk.service.workspace import ExportFormat

    return ExportFormat.SOURCE


def export_notebook_source(
    path: str,
    *,
    credentials: dict[str, str] | None = None,
) -> str:
    """Export notebook source text from a workspace path."""
    workspace_path = path.strip()
    if not workspace_path:
        raise ValueError("path must not be empty")

    try:
        export_format = _export_format_source()
    except ImportError as exc:
        raise ImportError(
            "Databricks integration requires the 'databricks-sdk' package. "
            "Install with: uv pip install 'abt-core[databricks] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc

    client = get_databricks_client(credentials)

    def _export() -> Any:
        return client.workspace.export(workspace_path, format=export_format)

    response = call_databricks(f"workspace.export({workspace_path})", _export)
    raw = getattr(response, "content", None) or ""
    if not raw:
        raise ValueError(f"workspace.export({workspace_path}) returned empty content")

    limit = resolve_output_limit()
    max_b64_chars = (limit * 4 // 3) + 16
    if len(raw) > max_b64_chars:
        raise ValueError(
            f"workspace.export({workspace_path}) payload exceeds {limit} bytes export limit; "
            "notebook is too large to decode safely"
        )

    try:
        text = base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception as exc:
        raise ValueError(f"workspace.export({workspace_path}): failed to decode notebook content") from exc

    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > limit:
        text = encoded[:limit].decode("utf-8", errors="replace")
        return text + f"\n[NOTEBOOK SOURCE TRUNCATED at {limit} bytes]"
    return text


# Per-call source budget: under the tools' 75,000-character response cap with room for the framing text.
_SOURCE_PAGE_CHARS = 60_000
# Minified or generated notebooks can hold one line larger than a whole page; paging by line cannot split it.
_SOURCE_LINE_CHARS = 10_000


def _clip_line(line: str) -> str:
    if len(line) <= _SOURCE_LINE_CHARS:
        return line
    return f"{line[:_SOURCE_LINE_CHARS]} [... {len(line) - _SOURCE_LINE_CHARS} characters of this line cut]"


def page_source(content: str, start_line: int) -> tuple[str, str | None]:
    """The lines from *start_line* that fit one response, plus a note saying where to continue.

    A long notebook has no filter to narrow, so the model reads it in pages instead of losing the tail.
    """
    lines = content.splitlines()
    total = len(lines)
    if start_line < 1 or (total and start_line > total):
        raise ValueError(f"start_line must be between 1 and {total}, got {start_line}.")
    page: list[str] = []
    used = 0
    clipped = 0
    for raw in lines[start_line - 1 :]:
        line = _clip_line(raw)
        if page and used + len(line) + 1 > _SOURCE_PAGE_CHARS:
            break
        clipped += line != raw
        page.append(line)
        used += len(line) + 1
    last = start_line - 1 + len(page)
    notes: list[str] = []
    if not (start_line == 1 and last == total):
        notes.append(f"Showing lines {start_line}-{last} of {total}.")
        if last < total:
            notes.append(f"Call again with start_line={last + 1} to continue.")
    if clipped:
        notes.append(f"{clipped} line(s) longer than {_SOURCE_LINE_CHARS:,} characters are shown cut.")
    if not notes:
        return content, None
    return "\n".join(page), " ".join(notes)


def format_notebook_export_markdown(path: str, content: str) -> str:
    lines = [f"# Notebook: `{path}`", ""]
    lines.append("```")
    lines.append(content.rstrip())
    lines.append("```")
    return "\n".join(lines)


def _get_current_user_email(client: Any) -> str | None:
    def _fetch() -> dict[str, Any]:
        raw = client.api_client.do("GET", "/api/2.0/preview/scim/v2/Me")
        return raw if isinstance(raw, dict) else {}

    try:
        me = call_databricks("scim.Me", _fetch)
    except Exception:
        return None
    for entry in me.get("emails") or []:
        if entry.get("primary") and entry.get("value"):
            return str(entry["value"])
    emails = me.get("emails") or []
    if emails and emails[0].get("value"):
        return str(emails[0]["value"])
    return None


def _find_workspace_path_by_object_id(
    client: Any,
    object_id: int,
    *,
    search_roots: list[str],
    max_nodes: int = 500,
) -> str | None:
    visited = 0
    stack = list(reversed(search_roots))
    seen: set[str] = set()
    while stack and visited < max_nodes:
        path = stack.pop()
        if path in seen:
            continue
        seen.add(path)
        visited += 1
        try:
            for obj in client.workspace.list(path):
                if getattr(obj, "object_id", None) == object_id:
                    return str(obj.path)
                if "DIRECTORY" in str(getattr(obj, "object_type", "")):
                    stack.append(str(obj.path))
        except Exception:  # noqa: S112 — skip paths the token cannot list
            continue
    return None


def resolve_notebook_workspace_path(
    notebook_object_id: str | int,
    credentials: dict[str, str] | None = None,
) -> str | None:
    """Map a notebook editor object ID to a workspace path (scoped search)."""
    client = get_databricks_client(credentials)
    target = int(notebook_object_id)
    roots: list[str] = []
    if email := _get_current_user_email(client):
        roots.append(f"/Users/{email}")
    return _find_workspace_path_by_object_id(client, target, search_roots=roots)


def get_notebook_object_info(
    notebook_object_id: str | int,
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch notebook metadata from the editor object ID API."""
    notebook_id = str(notebook_object_id).strip()
    if not notebook_id.isdigit():
        raise ValueError("notebook_object_id must be numeric")
    client = get_databricks_client(credentials)

    def _fetch() -> dict[str, Any]:
        raw = client.api_client.do("GET", f"/api/2.0/notebooks/{notebook_id}")
        if not isinstance(raw, dict):
            raise ValueError(f"notebooks.get({notebook_id}) returned unexpected payload")
        return raw

    raw = call_databricks(f"notebooks.get({notebook_id})", _fetch)
    metadata = raw.get("notebook_metadata") if isinstance(raw.get("notebook_metadata"), dict) else {}
    return {
        "notebook_object_id": notebook_id,
        "notebook_name": raw.get("notebook_name"),
        "notebook_language": raw.get("notebook_language"),
        "folder": raw.get("folder"),
        "metadata": metadata,
    }


def get_notebook_command_info(
    notebook_object_id: str | int,
    command_id: str | int,
    credentials: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch one notebook cell/command definition (source text, not live output)."""
    notebook_id = str(notebook_object_id).strip()
    command = str(command_id).strip()
    if not notebook_id.isdigit() or not command.isdigit():
        raise ValueError("notebook_object_id and command_id must be numeric")
    client = get_databricks_client(credentials)

    def _fetch() -> dict[str, Any]:
        raw = client.api_client.do("GET", f"/api/2.0/notebooks/{notebook_id}/commands/{command}")
        if not isinstance(raw, dict):
            raise ValueError(f"notebooks.commands.get({notebook_id}, {command}) returned unexpected payload")
        return raw

    raw = call_databricks(f"notebooks.commands.get({notebook_id}, {command})", _fetch)
    return {
        "command_id": command,
        "command_text": raw.get("command_text") or "",
        "title": raw.get("title") or "",
        "metadata": raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {},
    }


def format_notebook_debug_markdown(
    *,
    path: str | None,
    object_info: dict[str, Any] | None,
    command_info: dict[str, Any] | None,
    content: str | None,
    content_note: str | None = None,
) -> str:
    lines: list[str] = []
    if path:
        lines.extend([f"# Notebook: `{path}`", ""])
    elif object_info:
        name = object_info.get("notebook_name") or object_info.get("notebook_object_id")
        lines.extend([f"# Notebook object: {name}", ""])
        lines.append(f"- **Object ID**: {object_info.get('notebook_object_id')}")
        if object_info.get("notebook_language"):
            lines.append(f"- **Language**: {object_info.get('notebook_language')}")
        if object_info.get("folder"):
            lines.append(f"- **Folder**: {object_info.get('folder')}")
        if not path:
            lines.append("- **Workspace path**: not resolved (searched `/Users/<current user>` only)")
        lines.append("")

    if command_info:
        lines.extend([f"## Command {command_info.get('command_id')}", ""])
        if command_info.get("title"):
            lines.append(f"- **Title**: {command_info['title']}")
        meta = command_info.get("metadata") or {}
        if meta:
            lines.append(f"- **Metadata**: `{meta}`")
        lines.extend(
            [
                "",
                "_Interactive cell output is not available via API after execution; use SQL history for warehouse queries or job run output for scheduled runs._",
                "",
                "```",
                str(command_info.get("command_text") or "").rstrip(),
                "```",
            ]
        )

    if content:
        if command_info:
            lines.extend(["", "## Full notebook source", ""])
        lines.append("```")
        lines.append(content.rstrip())
        lines.append("```")
        if content_note:
            lines.append(f"_{content_note}_")
    elif not command_info:
        lines.append("_No notebook source exported._")

    return "\n".join(lines).rstrip()


def fetch_notebook_markdown(
    path: str,
    *,
    start_line: int = 1,
    credentials: dict[str, str] | None = None,
) -> str:
    """Export notebook source; returns markdown (single choke point for tools and retrievers).

    Accepts a workspace path or a notebook editor URL / object ID. Editor URLs may
    include ``#command/<id>`` to include the referenced cell source.
    """
    raw = path.strip()
    if not raw:
        raise ValueError("path must not be empty")

    command_id = extract_command_id(raw)
    object_info: dict[str, Any] | None = None
    command_info: dict[str, Any] | None = None
    workspace_path = raw

    if is_editor_notebook_url(raw):
        notebook_id = extract_notebook_object_id(raw)
        object_info = get_notebook_object_info(notebook_id, credentials)
        workspace_path = resolve_notebook_workspace_path(notebook_id, credentials) or ""
        if command_id:
            command_info = get_notebook_command_info(notebook_id, command_id, credentials)

    content: str | None = None
    content_note: str | None = None
    if workspace_path.startswith("/"):
        content, content_note = page_source(export_notebook_source(workspace_path, credentials=credentials), start_line)
    elif not command_info:
        raise ValueError(
            "Could not resolve notebook editor URL to a workspace path. Pass the workspace path from job_get if known."
        )

    return format_notebook_debug_markdown(
        path=workspace_path or None,
        object_info=object_info,
        command_info=command_info,
        content=content,
        content_note=content_note,
    )
