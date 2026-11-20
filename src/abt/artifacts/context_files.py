"""On-disk layout of resolved context files (``<root>/<provider>/<stem>.md``) and the run's own copy of them."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from abt.artifacts.models import ContextResource, WritableManifest
from abt.infra.io.path_sanitize import safe_path_segment, safe_unicode_filename_stem
from abt.infra.io.private_files import PRIVATE_DIR_MODE, write_private_text

#: Contexts of the manifest the current run executes. ``target/context/`` is rebuilt by every compile in
#: the workspace, so under overlapping runs compiled from different vars (``abt watch``) it holds whichever
#: compile finished last, not the one this run's prompts point at. ``None`` outside a run.
current_run_contexts: contextvars.ContextVar[tuple[ContextResource, ...] | None] = contextvars.ContextVar(
    "abt_current_run_contexts", default=None
)


@contextmanager
def run_contexts_scope(manifest: WritableManifest) -> Iterator[None]:
    """Bind *manifest*'s contexts as the source of this run's ``/workspace/context/`` snapshot."""
    token = current_run_contexts.set(tuple(manifest.contexts))
    try:
        yield
    finally:
        current_run_contexts.reset(token)


def context_provider_dir_name(provider: str) -> str:
    """Safe folder name for ``target/context/<provider>/``."""
    p = safe_path_segment((provider or "").strip())
    if p in {"", "_"}:
        return "local"
    return p


def context_layout(resources: list[ContextResource]) -> list[tuple[ContextResource, str, str]]:
    """``(resource, provider_dir, safe_stem)`` per resource; rejects two resources sharing one file."""
    taken: dict[tuple[str, str], str] = {}
    rows: list[tuple[ContextResource, str, str]] = []
    for resource in resources:
        provider = context_provider_dir_name(resource.provider)
        stem = safe_unicode_filename_stem(resource.name.replace("/", "_"))
        key = (provider, stem)
        prev_name = taken.get(key)
        if prev_name is not None and prev_name != resource.name:
            raise ValueError(
                "Context filename collision under target/context: "
                f"{prev_name!r} and {resource.name!r} -> {provider}/{stem}.md. "
                "Rename one of the context resources."
            )
        taken[key] = resource.name
        rows.append((resource, provider, stem))
    return rows


def write_context_files(resources: list[ContextResource], root: Path) -> dict[str, tuple[str, str]]:
    """Write *resources* under *root*; returns ``context_name -> (provider_dir, safe_stem)``."""
    rows = context_layout(resources)

    def _write_row(item: tuple[ContextResource, str, str]) -> tuple[str, tuple[str, str]]:
        resource, provider, stem = item
        out_dir = root / provider
        out_dir.mkdir(mode=PRIVATE_DIR_MODE, parents=True, exist_ok=True)
        write_private_text(out_dir / f"{stem}.md", resource.content)
        return resource.name, (provider, stem)

    if len(rows) > 8:
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="abt_ctx_mat") as pool:
            return dict(pool.map(_write_row, rows))
    return dict(_write_row(r) for r in rows)
