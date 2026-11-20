"""Built-in :class:`~abt.context.registry.ContextProvider` instances shipped with core.

Only zero-dep providers (S3) live here. Adapter-backed providers (Confluence, GitHub)
register themselves via the ``abt.context_providers`` entry-point group so
``abt.context`` never has to reach into ``abt.adapters``.
"""

from __future__ import annotations

from pathlib import Path

from abt.context.refs import ContextRef


class S3ContextProvider:
    def fetch(self, *, ref: ContextRef, project_root: Path) -> str:
        from abt.context.providers.s3 import download_object

        return download_object(
            bucket=str(ref.kwargs.get("bucket", "")).strip(),
            key=str(ref.kwargs.get("key", "")).strip(),
            region=str(ref.kwargs.get("region", "")).strip() or None,
        )

    def source_string(self, ref: ContextRef) -> str:
        return f"s3://{ref.kwargs.get('bucket', '')}/{ref.kwargs.get('key', '')}"


s3_context_provider = S3ContextProvider()

__all__ = ["S3ContextProvider", "s3_context_provider"]
