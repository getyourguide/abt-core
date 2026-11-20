"""Compile-time resolution of context resources (local files + external fetches)."""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

from tenacity import (
    before_sleep_log,
    retry,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from abt.context.refs import ContextRef
from abt.context.registry import resolve_context_provider
from abt.log import get_logger

logger = get_logger(__name__)

_MAX_RETRIES = 3

# Do not retry permanent failures (bad args, missing files); same spirit as MCPRegistry._is_retryable_mcp_error.
_CONTEXT_FETCH_NO_RETRY: tuple[type[BaseException], ...] = (
    ValueError,
    FileNotFoundError,
    TypeError,
    KeyError,
    UnicodeDecodeError,
)


def fetch_timeout_seconds() -> float:
    from abt.infra.config.settings import get_settings

    return max(1.0, get_settings().context_fetch_timeout)


def _run_with_timeout(fn: Callable[..., str], kwargs: dict[str, Any], timeout: float) -> str:
    """Run *fn* in a dedicated worker thread with *timeout* seconds.

    Uses a fresh :class:`~concurrent.futures.ThreadPoolExecutor` per call so a
    burst of timed-out or hung external fetches cannot exhaust a shared pool and
    block unrelated context resolution. Compile-time context already resolves
    multiple externals in parallel in :mod:`abt.artifacts.context_workflow`; each
    fetch still uses its own single-worker executor so one stuck provider cannot
    wedge a shared pool.

    On timeout, ``shutdown(wait=False)`` returns without waiting for the worker;
    the thread may keep running until process exit.

    Copies the current :mod:`contextvars` into the worker so
    :func:`abt.runtime_context.get_profile` (and other ContextVar state) matches
    the calling thread — required after runtime state moved off process globals.
    """
    ctx = contextvars.copy_context()

    def _call_in_context() -> str:
        return fn(**kwargs)

    ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="abt_ctx")
    try:
        fut = ex.submit(ctx.run, _call_in_context)
        try:
            return fut.result(timeout=timeout)
        except FuturesTimeoutError as exc:
            raise RuntimeError(f"Context fetch timed out after {timeout}s") from exc
    finally:
        ex.shutdown(wait=False, cancel_futures=True)


def _resolve_local(name: str, project_root: Path) -> str:
    path = (project_root / "context" / f"{name}.md").resolve()
    ctx_root = (project_root / "context").resolve()
    try:
        path.relative_to(ctx_root)
    except ValueError as exc:
        raise ValueError(f"Invalid context path for {name!r}") from exc
    if not path.is_file():
        raise FileNotFoundError(f"Context file not found: context/{name}.md")
    return path.read_text(encoding="utf-8")


@retry(
    stop=stop_after_attempt(_MAX_RETRIES),
    wait=wait_exponential(multiplier=1, min=1, max=5),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    retry=retry_if_not_exception_type(_CONTEXT_FETCH_NO_RETRY),
    reraise=True,
)
def _fetch_external_with_retry(
    ref: ContextRef,
    project_root: Path,
    *,
    providers_dir: Path | None = None,
) -> str:
    """Dispatch to registered :class:`~abt.context.registry.ContextProvider`; retries transient failures."""
    prov = resolve_context_provider(ref.provider, providers_dir=providers_dir, project_root=project_root)
    if prov is None:
        raise ValueError(f"No context provider registered for {ref.provider!r}")
    timeout = fetch_timeout_seconds()

    def _invoke() -> str:
        return prov.fetch(ref=ref, project_root=project_root)  # type: ignore[union-attr]

    return _run_with_timeout(lambda: _invoke(), {}, timeout)


def _resolve_external(
    ref: ContextRef,
    project_root: Path,
    *,
    providers_dir: Path | None = None,
) -> str:
    if ref.provider == "local":
        raise ValueError("local context is not resolved via _resolve_external")
    try:
        return _fetch_external_with_retry(ref, project_root, providers_dir=providers_dir)
    except Exception as exc:
        exc.add_note(
            f"While resolving external context provider={ref.provider!r}, name={ref.name!r} "
            f"(up to {_MAX_RETRIES} attempts via _fetch_external_with_retry)."
        )
        raise


def _ensure_compile_profile(project_root: Path) -> None:
    """Load ``profiles.yaml`` when resolving external context outside the CLI.

    ``abt compile`` calls :func:`abt.runtime_context.activate_project` first, so
    :func:`abt.runtime_context.get_profile` already works. Programmatic
    :func:`abt.artifacts.compile_manifest` does not — activate here so Confluence/S3
    fetches see the same credentials as the CLI.
    """
    from abt.exceptions import ProfileError
    from abt.runtime_context import activate_project, get_profile

    try:
        get_profile()
    except (RuntimeError, ProfileError):
        try:
            activate_project(project_root)
        except Exception as exc:
            logger.debug(
                "Skipping compile-time profile activation (external context may fail): %s",
                exc,
            )


def resolve_context_content(
    ref: ContextRef,
    project_root: Path,
    *,
    providers_dir: Path | None = None,
) -> str:
    """Resolve a single ref to full text (raises on failure or empty external content)."""
    if ref.provider == "local":
        text = _resolve_local(ref.name, project_root)
    else:
        from abt.infra.config.settings import get_settings

        if get_settings().mock_external_context:
            logger.warning(
                "ABT_MOCK_EXTERNAL_CONTEXT is set: returning stub for external context %s %r",
                ref.provider,
                ref.name,
            )
            return (
                f"[MOCK] {ref.provider}:{ref.name} — content unavailable in this environment.\n"
                f"Do NOT attempt to fetch or read this resource further; answer from other available context.\n"
            )
        _ensure_compile_profile(project_root)
        text = _resolve_external(ref, project_root, providers_dir=providers_dir)
    if not text.strip():
        raise RuntimeError(f"Context {ref.provider!r} {ref.name!r} resolved to empty content")
    return text


def context_source_string(ref: ContextRef, *, providers_dir: Path | None = None) -> str:
    if ref.provider == "local":
        return f"context/{ref.name}.md"
    prov = resolve_context_provider(ref.provider, providers_dir=providers_dir)
    if prov is not None and hasattr(prov, "source_string"):
        return prov.source_string(ref)  # type: ignore[no-any-return]
    return ref.provider


def topo_sort_local_contexts(
    *,
    local_names: set[str],
    edges: dict[str, set[str]],
) -> list[str]:
    """Topological order of local context names; *edges* maps child -> set of deps."""
    from abt.infra.graph import stable_topological_order

    deps = {n: set(edges.get(n, set())) & local_names for n in local_names}
    try:
        return stable_topological_order(nodes=local_names, predecessors=deps, on_cycle="error")
    except ValueError as exc:
        raise ValueError("Circular dependency detected in context/*.md references") from exc


__all__ = [
    "ContextRef",
    "context_source_string",
    "fetch_timeout_seconds",
    "resolve_context_content",
    "topo_sort_local_contexts",
]
