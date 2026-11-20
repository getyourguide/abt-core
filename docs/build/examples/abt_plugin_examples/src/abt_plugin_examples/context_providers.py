"""``abt.context_providers`` example: read a file relative to the project root.

Used from a prompt as ``{{ context.local_file('readme', path='README.md') }}``
— the first positional arg is a cache/slot name (any unique string), *not*
part of the file path; a kwargs-only call is silently dropped at compile time
and fails at runtime with ``'context' is undefined``. Built-ins (Confluence,
GitHub) hit a network API; this one demonstrates the contract with a plain
local read.
"""

from __future__ import annotations

from pathlib import Path

from abt.context.refs import ContextRef


class LocalFileContextProvider:
    def fetch(self, *, ref: ContextRef, project_root: Path) -> str:
        rel_path = str(ref.kwargs.get("path", "")).strip()
        if not rel_path:
            raise ValueError("local_file context ref requires a 'path' kwarg")
        target = (project_root / rel_path).resolve()
        if project_root.resolve() not in target.parents and target != project_root.resolve():
            raise ValueError(f"local_file path {rel_path!r} escapes project_root")
        return target.read_text(encoding="utf-8")

    def source_string(self, ref: ContextRef) -> str:
        return f"local_file:{ref.kwargs.get('path', '')}"


local_file_context_provider = LocalFileContextProvider()

__all__ = ["LocalFileContextProvider", "local_file_context_provider"]
