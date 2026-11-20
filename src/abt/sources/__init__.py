"""Declarative source resources and runtime fetching helpers."""

from __future__ import annotations

import contextvars
import inspect
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from abt.context import VarCallable
from abt.context.io_config_template import ConfigPath, render_runtime_config_tree, render_runtime_config_value
from abt.context.jinja_refs import (
    io_required_var_names_from_config,
)
from abt.contracts.credentials import atlassian_triple_complete, github_env_token_present
from abt.exceptions import ManifestError
from abt.infra.suggest import did_you_mean
from abt.infra.yaml.resource_discovery import discover_yaml_resources
from abt.infra.yaml.yaml_helpers import normalize_non_empty_str_list
from abt.io_gating import apply_freshness, has_credentials, missing_template_vars
from abt.io_models import IoFreshness
from abt.log import get_logger
from abt.profiles import ProfileTarget
from abt.project import _load_abt_yaml, _merge_dict
from abt.runtime_context import get_project_config
from abt.sources.registry import list_source_provider_types, resolve_source_provider, resolve_source_thread_key_fn

logger = get_logger(__name__)


class SourceResource(BaseModel):
    """Serialisable source definition loaded from ``sources/*.yaml``."""

    model_config = ConfigDict(frozen=True)

    unique_id: str
    name: str
    type: str
    description: str = ""
    credentials_ns: str
    config: dict[str, Any] = Field(default_factory=dict)
    #: Paths in ``config`` that compile kept as templates (they use ``env_var()``); only these render at
    #: run time, so a ``var()`` value that looks like a template stays inert. ``None``: never compiled
    #: (built in code), every template string renders.
    deferred_config: tuple[ConfigPath, ...] | None = None
    #: Required ``var('…')`` names inferred at discovery (stable after compile renders ``config``).
    io_required_var_names: tuple[str, ...] = Field(default_factory=tuple)
    freshness: IoFreshness = Field(default_factory=IoFreshness)
    source_path: str
    used_by: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    #: Optional YAML ``thread_key_override:`` override; Jinja-rendered at runtime with the
    #: same ``var_callable`` + rendered config as ``fetch_source_payload``.
    #: When set it takes precedence over the provider's ``thread_key()`` return value.
    thread_key_override: str | None = None
    #: ``requires_credentials: false`` opts a source out of the credentials-presence
    #: gate in :func:`fetch_source_payload` entirely — for a provider that genuinely
    #: needs none (e.g. ``static_text``), profiles.yaml will never have a matching
    #: namespace, so the gate would otherwise always silently fail the fetch.
    requires_credentials: bool = True


def discover_sources(
    sources_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, SourceResource]:
    """Scan ``sources/*.y(a)ml`` into ``SourceResource`` entries."""

    def _build(name: str, raw: dict, path: Path) -> SourceResource:
        typ = str(raw.get("type", "")).strip()
        if not typ:
            raise ManifestError(f"Source '{name}' is missing required 'type'", code="E_INVALID_RESOURCE_YAML")
        creds = str(raw.get("credentials", typ)).strip() or typ
        desc = str(raw.get("description", "") or "")
        cfg = raw.get("config")
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ManifestError(
                f"Source '{name}' has invalid config (expected mapping)", code="E_INVALID_RESOURCE_YAML"
            )
        freshness_raw = raw.get("freshness")
        if freshness_raw is None:
            freshness_raw = {}
        if not isinstance(freshness_raw, dict):
            raise ManifestError(
                f"Source '{name}' has invalid freshness (expected mapping)",
                code="E_INVALID_RESOURCE_YAML",
            )
        freshness = IoFreshness.model_validate(freshness_raw)
        tags = normalize_non_empty_str_list(raw.get("tags"), field_name="tags")
        req_names = io_required_var_names_from_config(cfg)
        raw_thread_key = raw.get("thread_key_override")
        thread_key_override = str(raw_thread_key).strip() if raw_thread_key else None
        requires_credentials = raw.get("requires_credentials", True)
        if not isinstance(requires_credentials, bool):
            raise ManifestError(
                f"Source '{name}' has invalid requires_credentials (expected true/false)",
                code="E_INVALID_RESOURCE_YAML",
            )
        return SourceResource(
            unique_id=f"source.{project_name}.{name}",
            name=name,
            type=typ,
            description=desc,
            credentials_ns=creds,
            config=cfg,
            io_required_var_names=req_names,
            freshness=freshness,
            source_path=str(path.relative_to(project_root)),
            used_by=[],
            tags=tags,
            thread_key_override=thread_key_override or None,
            requires_credentials=requires_credentials,
        )

    return discover_yaml_resources(
        sources_dir,
        project_root=project_root,
        resource_label="source",
        build=_build,
    )


def apply_abt_yaml_source_overrides(
    sources: dict[str, SourceResource],
    project_root: Path,
) -> dict[str, SourceResource]:
    """Deep-merge ``sources.<name>.config`` from ``abt.yaml`` into discovered sources."""
    root = Path(project_root).absolute()
    data = _load_abt_yaml(root)
    raw = data.get("sources")
    if not isinstance(raw, dict) or not raw:
        return sources

    for name in raw:
        if name not in sources:
            logger.warning(
                "abt.yaml sources: unknown source %r (ignored). Declared sources: %s",
                name,
                ", ".join(sorted(sources)) or "(none)",
            )

    out: dict[str, SourceResource] = {}
    for name, src in sources.items():
        ovr = raw.get(name)
        if not isinstance(ovr, dict):
            out[name] = src
            continue
        cfg_ovr = ovr.get("config")
        if isinstance(cfg_ovr, dict) and cfg_ovr:
            merged_cfg = _merge_dict(dict(src.config), cfg_ovr)
            req_names = io_required_var_names_from_config(merged_cfg)
            out[name] = src.model_copy(
                update={
                    "config": merged_cfg,
                    "io_required_var_names": req_names,
                }
            )
        else:
            out[name] = src
    return out


#: Hard cap on concurrent provider fetch threads. A fetch that overruns its timeout can't be
#: killed (Python threads aren't interruptible) and keeps running until the provider's own
#: I/O returns, so it keeps its worker. A shared bounded pool caps how many such stragglers
#: can pile up; once every worker is stuck, new fetches wait in the queue and time out
#: instead of spawning more threads.
_FETCH_WORKERS = 8
_fetch_executor: ThreadPoolExecutor | None = None
_fetch_executor_lock = threading.Lock()


def _source_fetch_executor() -> ThreadPoolExecutor:
    """The shared fetch pool, built once even when first used from several threads at once."""
    global _fetch_executor
    if _fetch_executor is None:
        with _fetch_executor_lock:
            if _fetch_executor is None:
                _fetch_executor = ThreadPoolExecutor(max_workers=_FETCH_WORKERS, thread_name_prefix="abt-source-fetch")
    return _fetch_executor


def _call_source_provider_fetch(
    provider: Any,
    *,
    credentials: dict[str, str],
    config: dict[str, Any],
) -> str:
    """Invoke a registered provider (``fetch`` or callable) with ``credentials`` and ``config`` only.

    Bounded by ``source_fetch_timeout_seconds``; see :data:`_FETCH_WORKERS` for what happens to
    a fetch that overruns it.
    """
    timeout_seconds = max(1.0, get_project_config().source_fetch_timeout_seconds)
    impl = provider() if inspect.isclass(provider) else provider
    fn = impl.fetch if hasattr(impl, "fetch") else impl  # type: ignore[attr-defined]

    ctx = contextvars.copy_context()
    future = _source_fetch_executor().submit(ctx.run, fn, credentials=credentials, config=config)
    try:
        return str(future.result(timeout=timeout_seconds) or "")
    except FuturesTimeoutError:
        future.cancel()  # drops it if it never left the queue; a running fetch finishes on its own
        raise TimeoutError(f"Source provider fetch timed out after {timeout_seconds}s") from None


def fetch_source_payload(
    src: SourceResource,
    *,
    var_callable: VarCallable,
    profile: ProfileTarget,
    providers_dir: Path | None = None,
) -> str:
    """Resolve one source payload from provider + runtime vars (in ``config`` templates)."""
    missing = missing_template_vars(src, var_callable)
    if missing:
        apply_freshness(
            src.freshness.on_missing_vars,
            message=(
                f"Source '{src.name}' missing required vars: {', '.join(missing)} (set via --vars or abt.yaml vars)"
            ),
        )
        return ""

    provider = resolve_source_provider(src.type, providers_dir=providers_dir)
    if provider is None:
        registered = list_source_provider_types(providers_dir=providers_dir)
        # Gated through the same freshness action as missing credentials (not an
        # unconditional raise): a source deliberately marked on_missing_credentials:
        # skip/warn for an environment-specific optional integration must keep
        # degrading gracefully there, even when that integration's extra isn't
        # installed at all — the action just now surfaces the real cause.
        apply_freshness(
            src.freshness.on_missing_credentials,
            message=(
                f"No source provider registered for type '{src.type}' (source '{src.name}')."
                f"{did_you_mean(src.type, registered)} Registered source types: {', '.join(registered)}. "
                "Install the package that provides it or register a provider."
            ),
        )
        return ""

    creds = profile.get_credentials(src.credentials_ns)
    if src.requires_credentials:
        if src.type == "jira_issue":
            creds_ok = atlassian_triple_complete(creds)
        elif src.credentials_ns == "github":
            # profiles.yaml is optional (deployments may only set GITHUB_TOKEN via env,
            # e.g. mock-service.yml's envFrom secretRef) — github_pr_provider's own token
            # resolution already falls back to that env var, so the gate must too.
            creds_ok = has_credentials(creds) or github_env_token_present()
        else:
            creds_ok = has_credentials(creds)
        if not creds_ok:
            apply_freshness(
                src.freshness.on_missing_credentials,
                message=(
                    f"Source '{src.name}' has no usable credentials under namespace "
                    f"'{src.credentials_ns}' in profiles.yaml"
                    + (
                        " (Jira: use credentials.atlassian with url, username, and api_token)"
                        if src.type == "jira_issue"
                        else ""
                    )
                ),
            )
            return ""

    rendered_cfg = render_runtime_config_tree(src.config, var_callable=var_callable, paths=src.deferred_config)
    return _call_source_provider_fetch(
        provider,
        credentials=creds,
        config=rendered_cfg,
    )


def get_source_thread_key(
    src: SourceResource,
    *,
    var_callable: VarCallable,
    profile: ProfileTarget,
    providers_dir: Path | None = None,
) -> str | None:
    """Derive the thread_key for *src* from its provider or YAML override.

    Resolution order:
    1. Rendered ``thread_key_override`` from the source YAML (if non-empty after rendering).
    2. Registered ``@source_thread_key`` callable for ``src.type``.

    Returns ``None`` if neither path produces a key (e.g. provider not registered,
    or required config fields are empty).  All exceptions are caught and treated
    as ``None`` (E-3) so a misconfigured source never blocks a run.
    """
    try:
        creds = profile.get_credentials(src.credentials_ns)
        rendered_cfg = render_runtime_config_tree(src.config, var_callable=var_callable, paths=src.deferred_config)
    except Exception:
        logger.warning(
            "source_thread_key credential/config resolution for %r (%s) raised; treating as None (E-3)",
            src.name,
            src.type,
            exc_info=True,
        )
        return None

    # YAML override takes precedence.
    if src.thread_key_override is not None:
        try:
            rendered = render_runtime_config_value(src.thread_key_override, var_callable=var_callable)
            rendered_s = str(rendered or "").strip()
            if rendered_s:
                return rendered_s
        except Exception:
            logger.warning(
                "source_thread_key override render for %r raised; ignoring override (E-3)",
                src.name,
                exc_info=True,
            )

    # Try registered @source_thread_key callable.
    fn = resolve_source_thread_key_fn(src.type, providers_dir=providers_dir)
    if fn is None:
        return None
    try:
        result = fn(credentials=creds, config=rendered_cfg)
        if result is None:
            return None
        return str(result).strip() or None
    except Exception:
        logger.warning(
            "source_thread_key for %r (%s) raised; treating as None (E-3)",
            src.name,
            src.type,
            exc_info=True,
        )
        return None


__all__ = [
    "SourceResource",
    "apply_abt_yaml_source_overrides",
    "discover_sources",
    "fetch_source_payload",
    "get_source_thread_key",
]
