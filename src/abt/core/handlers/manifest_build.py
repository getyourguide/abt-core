"""Compile-time → manifest conversion for handlers (registry → :class:`HandlerResource` map)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.context import VarCallable
from abt.contracts.handlers import (
    AgentHandlerDefaults,
    HandlerInitParam,
    HandlerResource,
    HandlerUseSiteRef,
    ProjectHandlersConfig,
    RunLifecycleHandlers,
)
from abt.core.handlers.registry import HandlerRegistry
from abt.core.handlers.resolve import resolve_handler_use_sites

__all__ = [
    "build_handlers_map",
    "build_project_handlers_config",
]


def _init_params(handler) -> list[HandlerInitParam]:
    out: list[HandlerInitParam] = []
    for p in handler.init_signature:
        kind_val = p.kind if p.kind in ("keyword", "positional", "var_keyword") else "keyword"
        out.append(
            HandlerInitParam(
                name=p.name,
                kind=kind_val,  # type: ignore[arg-type]
                required=p.required,
                annotation=p.annotation,
                default_repr=p.default_repr,
            )
        )
    if handler.accepts_var_keyword:
        out.append(HandlerInitParam(name="kwargs", kind="var_keyword", required=False))
    return out


def build_handlers_map(
    registry: HandlerRegistry,
    *,
    project_root: Path,
) -> dict[str, HandlerResource]:
    """Return ``{class_name -> HandlerResource}`` ready to attach to ``WritableManifest.handlers``."""
    out: dict[str, HandlerResource] = {}
    # Resolve both sides for the relative-path comparison: the stored result is the
    # relative string (rotation-safe), and handler.file_path may come from
    # inspect.getfile() (physical), so canonicalizing both avoids a logical/physical mismatch.
    root = project_root.resolve()
    for name, handler in registry.items():
        try:
            rel_path = str(handler.file_path.resolve().relative_to(root))
        except ValueError:
            rel_path = str(handler.file_path)
        out[name] = HandlerResource(
            class_name=name,
            file_path=rel_path,
            module_path=handler.module_path,
            is_async_run=handler.is_async_run,
            init_signature=_init_params(handler),
            accepts_var_keyword=handler.accepts_var_keyword,
            source_hash=handler.source_hash,
            description=handler.description,
        )
    return out


_CONFIG_HANDLER_KEYS = frozenset({"run_lifecycle", "agent_defaults", "fail_fast"})
_RUN_LIFECYCLE_KEYS = frozenset({"on_start", "on_end"})
_AGENT_DEFAULTS_KEYS = frozenset({"on_success", "on_failure"})


def _reject_unknown_keys(mapping: dict[str, Any], *, allowed: frozenset[str], where: str) -> None:
    unknown = sorted(str(key) for key in mapping if key not in allowed)
    if unknown:
        raise ValueError(
            f"{where}: unknown key {', '.join(repr(key) for key in unknown)} (allowed: {', '.join(sorted(allowed))})"
        )


def build_project_handlers_config(
    raw: dict[str, Any] | None,
    *,
    registry: HandlerRegistry,
    var_callable: VarCallable | None,
) -> ProjectHandlersConfig:
    """Parse & validate ``abt.yaml`` ``config.handlers`` into a frozen Pydantic model.

    ``raw`` is the ``config.handlers:`` mapping (or ``None``). Any bare / single-key
    entries under ``run_lifecycle.on_start``, ``run_lifecycle.on_end``,
    ``agent_defaults.{on_success,on_failure}`` are validated against the
    handler registry and rendered with *var_callable* — identical to per-site
    frontmatter so the manifest view is uniform. Unknown keys at any of those
    levels are rejected: they would otherwise be dropped without a trace.
    """
    if not raw:
        return ProjectHandlersConfig()

    _reject_unknown_keys(raw, allowed=_CONFIG_HANDLER_KEYS, where="config.handlers")
    rl_raw = raw.get("run_lifecycle") or {}
    ad_raw = raw.get("agent_defaults") or {}
    if isinstance(rl_raw, dict):
        _reject_unknown_keys(rl_raw, allowed=_RUN_LIFECYCLE_KEYS, where="config.handlers.run_lifecycle")
    if isinstance(ad_raw, dict):
        _reject_unknown_keys(ad_raw, allowed=_AGENT_DEFAULTS_KEYS, where="config.handlers.agent_defaults")
    # Raw YAML value — ProjectHandlersConfig's ``_coerce_fail_fast`` validator handles
    # string/int forms ("false", "no", 0, …). Wrapping in ``bool()`` here would
    # turn the string ``"false"`` into ``True`` before the validator ever sees it.
    fail_fast_raw = raw.get("fail_fast", False)

    def _resolve(raw_list: Any, *, site_label: str, event: str) -> list[HandlerUseSiteRef]:
        return resolve_handler_use_sites(
            raw_list,
            registry=registry,
            site_label=site_label,
            event=event,
            var_callable=var_callable,
            source="config",
        )

    return ProjectHandlersConfig(
        run_lifecycle=RunLifecycleHandlers(
            on_start=_resolve(rl_raw.get("on_start"), site_label="config.handlers.run_lifecycle", event="on_start"),
            on_end=_resolve(rl_raw.get("on_end"), site_label="config.handlers.run_lifecycle", event="on_end"),
        ),
        agent_defaults=AgentHandlerDefaults(
            on_success=_resolve(
                ad_raw.get("on_success"), site_label="config.handlers.agent_defaults", event="on_success"
            ),
            on_failure=_resolve(
                ad_raw.get("on_failure"), site_label="config.handlers.agent_defaults", event="on_failure"
            ),
        ),
        fail_fast=fail_fast_raw,
    )
