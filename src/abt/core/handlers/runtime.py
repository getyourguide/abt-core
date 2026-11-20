"""Process-wide runtime handler loader + post-run dispatch helper.

The compile workflow records every handler use-site as a
:class:`~abt.core.handlers.models.HandlerUseSiteRef`; at runtime we still need live
class references to instantiate and invoke, so we re-run
:func:`abt.core.handlers.discovery.discover_handlers` once per process (lazy + cached
by ``handlers_dir`` path).

Drift is handled by the manifest: every :class:`~abt.core.handlers.models.HandlerResource`
carries a ``source_hash`` that the runtime loader compares against the on-disk
hash. A mismatch is logged at WARNING (``HANDLER_DRIFT``) but does not block the
run — the new implementation wins, matching dbt's "run with freshest code".
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from abt.context.io_config_template import render_runtime_config_value
from abt.core.handlers.context import RunStatus, build_agent_context, build_run_context
from abt.core.handlers.discovery import discover_handlers
from abt.core.handlers.dispatcher import (
    HandlerDispatcher,
    HandlerDispatchPlan,
    PreparedHandlerInvocation,
    handlers_suppressed,
)
from abt.core.handlers.records import HandlerExecutionRecord
from abt.core.handlers.registry import HandlerRegistry
from abt.exceptions import AbtError
from abt.log import get_logger
from abt.sdk import Handler

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest
    from abt.contracts.handlers import HandlerUseSiteRef
    from abt.contracts.types import RunResult

__all__ = [
    "dispatch_agent_lifecycle_handlers",
    "dispatch_run_lifecycle_handlers",
    "get_runtime_handler_registry",
    "handler_fail_fast_scope",
    "reset_runtime_handler_registry",
    "resolve_fail_fast",
]

logger = get_logger(__name__)

_runtime_registry: HandlerRegistry | None = None
_runtime_registry_key: Path | None = None


def get_runtime_handler_registry(handlers_dir: Path | None = None) -> HandlerRegistry:
    """Return the process-wide handler registry, building it on first use.

    The cache is keyed by *handlers_dir* (resolved, defaulting to
    the active project's ``paths.handlers`` or ``./handlers``): calling with the same resolved path
    returns the same registry, but calling with a different path rebuilds.
    Tests can call :func:`reset_runtime_handler_registry` to force a re-scan of
    the current key.
    """
    global _runtime_registry, _runtime_registry_key
    if handlers_dir is None:
        from abt.project import active_project_context

        active = active_project_context()
        handlers_dir = active.handlers_dir if active is not None else Path("handlers")
    resolved = handlers_dir.resolve()
    if _runtime_registry is not None and _runtime_registry_key == resolved:
        return _runtime_registry
    result = discover_handlers(resolved)
    for err in result.import_errors:
        logger.warning("[HANDLERS] %s", err)
    _runtime_registry = result.registry
    _runtime_registry_key = resolved
    return result.registry


def reset_runtime_handler_registry() -> None:
    """Forget the cached registry (tests / hot-reload)."""
    global _runtime_registry, _runtime_registry_key
    _runtime_registry = None
    _runtime_registry_key = None


#: ``--fail-on-handler-error`` for the current invocation (``None`` = not given). A contextvar,
#: not ``os.environ``: an env write would leak into later runs of the same process (SDK, watch).
_fail_fast_override: ContextVar[bool | None] = ContextVar("abt_handlers_fail_fast", default=None)


@contextmanager
def handler_fail_fast_scope(value: bool | None) -> Iterator[None]:
    """Apply a ``--fail-on-handler-error`` override to every handler resolved inside this scope."""
    token = _fail_fast_override.set(value)
    try:
        yield
    finally:
        _fail_fast_override.reset(token)


def resolve_fail_fast(
    *,
    cli_flag: bool | None,
    manifest: WritableManifest | None,
) -> bool:
    """CLI flag (argument, else :func:`handler_fail_fast_scope`) → ``ABT_HANDLERS_FAIL_FAST`` env
    → manifest ``config.handlers.fail_fast`` → ``False``."""
    if cli_flag is None:
        cli_flag = _fail_fast_override.get()
    if cli_flag is not None:
        return bool(cli_flag)
    env = os.environ.get("ABT_HANDLERS_FAIL_FAST")
    if env is not None and env.strip():
        return env.strip().lower() in ("1", "true", "yes", "on")
    if manifest is not None:
        return manifest.project_config.handlers.fail_fast
    return False


def _instantiate_handler(
    registry: HandlerRegistry,
    *,
    class_name: str,
    kwargs: dict[str, Any],
    site_label: str,
) -> Handler:
    entry = registry.get(class_name)
    if entry is None:
        raise AbtError(
            f"{site_label}: handler {class_name!r} missing from runtime registry (was the handlers/ directory modified?)",
            code="E_HANDLER_UNKNOWN",
        )
    return entry.handler_cls(**kwargs)


def _resolve_deferred_kwargs(entry: Any, ref: HandlerUseSiteRef) -> dict[str, Any]:
    """Render the kwargs compile deferred (``env_var()``), then run the value check compile skipped for them."""
    kwargs = {
        k: render_runtime_config_value(v) if k in ref.deferred_kwargs else v for k, v in ref.kwargs_rendered.items()
    }
    check_values = getattr(entry.handler_cls, "validate_kwargs", None)
    if ref.deferred_kwargs and check_values is not None:
        check_values(kwargs)
    return kwargs


def _drift_check(
    entry: Any,
    manifest: WritableManifest | None,
    class_name: str,
) -> None:
    if manifest is None:
        return
    hres = manifest.handlers.get(class_name)
    if hres is None or not hres.source_hash or not entry.source_hash:
        return
    if hres.source_hash != entry.source_hash:
        logger.warning(
            "HANDLER_DRIFT: handler %s source changed since compile (%s → %s); running new code",
            class_name,
            hres.source_hash,
            entry.source_hash,
        )


def _build_plan(
    use_sites: tuple[HandlerUseSiteRef, ...],
    *,
    event: Literal[
        "on_success",
        "on_failure",
        "on_start",
        "on_end",
    ],
    scope: Literal["agent", "run"],
    context_builder,
    handlers_dir: Path | None,
    manifest: WritableManifest | None,
    site_label: str,
) -> HandlerDispatchPlan:
    # Before the registry loads: constructors can do I/O too, and a stale handler name must not fail a suppressed run.
    if handlers_suppressed.get():
        logger.info("handlers suppressed: skipping %d %s handler(s)", len(use_sites), event)
        return HandlerDispatchPlan(invocations=())
    registry = get_runtime_handler_registry(handlers_dir)
    invocations: list[PreparedHandlerInvocation] = []
    unresolved: list[HandlerExecutionRecord] = []
    for ref in use_sites:
        entry = registry.get(ref.class_name)
        kwargs = dict(ref.kwargs_rendered)
        if entry is not None and ref.deferred_kwargs:
            try:
                kwargs = _resolve_deferred_kwargs(entry, ref)
            except Exception as exc:
                # A record, not a skip: ``fail_fast`` / ``--fail-on-handler-error`` must see a handler that
                # could not run (an unset variable no longer fails the compile), e.g. a failure notifier.
                message = f"could not resolve kwargs: {exc}"
                logger.error("[HANDLERS] %s at %s: %s", ref.class_name, site_label, message)
                unresolved.append(
                    HandlerExecutionRecord(
                        class_name=ref.class_name,
                        event=event,
                        scope=scope,
                        ok=False,
                        elapsed_ms=0.0,
                        error_code="E_HANDLER_FAILED",
                        error_message=message,
                        source="config" if ref.source == "config" else "frontmatter",
                        fail_silent=bool(getattr(entry.handler_cls, "fail_silent", True)),
                    )
                )
                continue
        try:
            handler = _instantiate_handler(
                registry,
                class_name=ref.class_name,
                kwargs=kwargs,
                site_label=site_label,
            )
        except AbtError:
            raise
        except Exception as exc:
            logger.warning(
                "[HANDLERS] failed to instantiate %s at %s: %s (skipping)",
                ref.class_name,
                site_label,
                exc,
            )
            continue
        if entry is not None:
            _drift_check(entry, manifest, ref.class_name)
        context = context_builder(class_name=ref.class_name)
        context["event"] = event
        invocations.append(
            PreparedHandlerInvocation(
                class_name=ref.class_name,
                handler=handler,
                context=context,
                event=event,
                scope=scope,
                timeout_seconds=(
                    ref.timeout_seconds_override
                    if ref.timeout_seconds_override is not None
                    else getattr(handler, "timeout_seconds", 30.0)
                ),
                fail_silent=bool(getattr(handler, "fail_silent", True)),
                source="config" if ref.source == "config" else "frontmatter",
            )
        )
    return HandlerDispatchPlan(invocations=tuple(invocations), unresolved=tuple(unresolved))


async def dispatch_agent_lifecycle_handlers(
    *,
    agent_name: str,
    event: Literal["on_success", "on_failure"],
    use_sites: tuple[HandlerUseSiteRef, ...],
    result: RunResult,
    run_id: str,
    manifest: WritableManifest | None,
    handlers_dir: Path | None = None,
    fail_fast: bool = False,
    run_results_dir: str | None = None,
    project_name: str | None = None,
    source_thread_keys: list[str] | None = None,
) -> tuple[HandlerExecutionRecord, ...]:
    """Instantiate + dispatch the configured agent handler chain for *event*."""
    if not use_sites:
        return ()

    def _ctx(*, class_name: str) -> dict[str, Any]:
        return build_agent_context(
            event=event,
            agent_name=agent_name,
            run_id=run_id,
            result=result,
            class_name=class_name,
            manifest=manifest,
            run_results_dir=run_results_dir,
            project_name=project_name,
            source_thread_keys=source_thread_keys,
        )

    plan = _build_plan(
        use_sites,
        event=event,
        scope="agent",
        context_builder=_ctx,
        handlers_dir=handlers_dir,
        manifest=manifest,
        site_label=f"agent {agent_name} {event}",
    )
    started = time.monotonic()
    records = await HandlerDispatcher().dispatch(plan, fail_fast=fail_fast)
    logger.debug(
        "[HANDLERS] agent=%s event=%s dispatched=%d elapsed_ms=%.2f",
        agent_name,
        event,
        len(records),
        (time.monotonic() - started) * 1000.0,
    )
    return records


async def dispatch_run_lifecycle_handlers(
    *,
    event: Literal["on_start", "on_end"],
    use_sites: tuple[HandlerUseSiteRef, ...],
    run_id: str,
    manifest: WritableManifest | None,
    handlers_dir: Path | None = None,
    fail_fast: bool = False,
    aggregated_token_usage: dict[str, int] | None = None,
    cli_args: list[str] | None = None,
    target_profile: str | None = None,
    status: RunStatus = "ok",
) -> tuple[HandlerExecutionRecord, ...]:
    """Dispatch ``config.handlers.run_lifecycle`` handlers (one ``abt run`` invocation)."""
    if not use_sites:
        return ()

    def _ctx(*, class_name: str) -> dict[str, Any]:
        return build_run_context(
            event=event,
            run_id=run_id,
            class_name=class_name,
            manifest=manifest,
            aggregated_token_usage=aggregated_token_usage
            or {
                "input_tokens": 0,
                "output_tokens": 0,
            },
            cli_args=cli_args,
            target_profile=target_profile,
            status=status,
        )

    plan = _build_plan(
        use_sites,
        event=event,
        scope="run",
        context_builder=_ctx,
        handlers_dir=handlers_dir,
        manifest=manifest,
        site_label=f"run {event}",
    )
    return await HandlerDispatcher().dispatch(plan, fail_fast=fail_fast)
