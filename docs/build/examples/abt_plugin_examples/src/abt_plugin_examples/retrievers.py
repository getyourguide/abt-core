"""``abt.retriever_providers`` example: grep the project tree for a query.

Built-ins hit Jira/Confluence/S3 search; this one demonstrates the contract
with a local, dependency-free "search" so you can test retrieval wiring
without any credentials at all.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any


class LocalGrepRetriever:
    def retrieve(
        self,
        *,
        query: str,
        config: dict[str, Any],
        project_root: Path,
        credentials: dict[str, str],
    ) -> str:
        glob = str(config.get("glob", "**/*.md"))
        max_hits = int(config.get("max_hits", 10))
        hits: list[str] = []
        for path in sorted(project_root.glob(glob)):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if query.lower() in line.lower():
                    hits.append(f"{path.relative_to(project_root)}:{lineno}: {line.strip()}")
                    if len(hits) >= max_hits:
                        break
            if len(hits) >= max_hits:
                break
        return "\n".join(hits) if hits else f"No matches for {query!r} under {glob!r}."


local_grep_retriever = LocalGrepRetriever()

__all__ = ["LocalGrepRetriever", "local_grep_retriever"]
