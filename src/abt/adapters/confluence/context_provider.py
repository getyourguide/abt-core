"""``abt.context_providers`` entry point for Confluence pages.

Registered in ``pyproject.toml`` under::

    [project.entry-points."abt.context_providers"]
    confluence = "abt.adapters.confluence.context_provider:confluence_context_provider"
"""

from __future__ import annotations

from pathlib import Path

from abt.adapters.confluence.context_fetch import fetch_page
from abt.context.refs import ContextRef


class ConfluenceContextProvider:
    """Fetches one Confluence page as plain text for ``{{ context.confluence(...) }}``."""

    def fetch(self, *, ref: ContextRef, project_root: Path) -> str:
        return fetch_page(
            page_id=str(ref.kwargs.get("page_id", "")).strip(),
            space=str(ref.kwargs.get("space", "")).strip() or None,
        )

    def source_string(self, ref: ContextRef) -> str:
        pid = ref.kwargs.get("page_id", "")
        space = ref.kwargs.get("space", "")
        base = f"confluence:{pid}"
        return f"{base} (space: {space})" if space else base


confluence_context_provider = ConfluenceContextProvider()

__all__ = ["ConfluenceContextProvider", "confluence_context_provider"]
