"""Exposure dispatcher registry and post-run dispatch."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import orjson

from abt.context import VarCallable
from abt.context.io_config_template import (
    deferred_config_paths,
    render_io_config_value,
    render_runtime_config_tree,
)
from abt.context.jinja_refs import (
    io_required_var_names_from_config,
)
from abt.contracts.credentials import (
    atlassian_triple_complete,
    email_credentials_complete,
    github_env_token_present,
)
from abt.contracts.protocols import ExposureDispatcher
from abt.contracts.registry import PluginRegistry
from abt.contracts.types import RunResult
from abt.exposures import ExposureResource
from abt.infra.debug_log import log_debug_event, preview_text_for_log
from abt.infra.suggest import did_you_mean
from abt.io_gating import apply_freshness, has_credentials, missing_template_vars
from abt.log import get_logger
from abt.packages.discovery import provider_dirs_for_active_project
from abt.profiles import ProfileTarget

logger = get_logger(__name__)
_debug_diag = logging.getLogger("abt.infra.debug_log")

_EXPOSURE_DISPATCHER_ATTR = "__abt_exposure_dispatcher_type__"
_ENTRYPOINT_GROUP = "abt.exposure_dispatchers"


def exposure_dispatcher(type_name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator for project-level exposure dispatchers."""
    normalized = str(type_name or "").strip()
    if not normalized:
        raise ValueError("exposure_dispatcher requires a non-empty type_name")

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, _EXPOSURE_DISPATCHER_ATTR, normalized)
        return fn

    return _decorate


def _is_dispatcher_like(obj: Any) -> bool:
    return callable(obj) or (hasattr(obj, "send") and callable(obj.send))


def _project_dispatcher_ok(attr: Any, _typ: str) -> bool:
    return _is_dispatcher_like(attr)


_EXPOSURE_REGISTRY = PluginRegistry[ExposureDispatcher](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_EXPOSURE_DISPATCHER_ATTR,
    module_prefix="_abt_dispatcher",
    module_kind="dispatcher",
    entrypoint_accept=_is_dispatcher_like,
    project_accept=_project_dispatcher_ok,
)


def resolve_exposure_dispatcher(
    type_name: str,
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> ExposureDispatcher | None:
    return _EXPOSURE_REGISTRY.resolve(
        type_name,
        providers_dir=providers_dir,
        package_provider_dirs=provider_dirs_for_active_project(project_root),
    )


def list_exposure_dispatcher_types(
    *,
    providers_dir: Path | None = None,
    project_root: Path | None = None,
) -> list[str]:
    """Every exposure ``type:`` with a resolvable dispatcher (built-in, entry point, or project-local)."""
    return sorted(
        _EXPOSURE_REGISTRY.list_available(
            providers_dir=providers_dir,
            package_provider_dirs=provider_dirs_for_active_project(project_root),
        )
    )


_CREDENTIAL_FREE_TYPES: frozenset[str] = frozenset({"local"})

_ATLASSIAN_TYPES: frozenset[str] = frozenset({"jira", "confluence"})

_EMAIL_TYPES: frozenset[str] = frozenset({"email"})

#: Appended to a stopped run's answer at delivery. The reader of a Slack thread or a ticket has no other way to
#: tell a partial answer from a finished one; ``RunResult.text`` itself stays free of it.
PARTIAL_ANSWER_NOTE = "_Incomplete: this run was ended early by a runtime limit, so the answer may be partial._"


def label_partial_answer(result: RunResult) -> RunResult:
    """*result* with :data:`PARTIAL_ANSWER_NOTE` appended when a guard ended the run and it has an answer."""
    if result.stop is None or not result.text.strip():
        return result
    return replace(result, text=f"{result.text.rstrip()}\n\n{PARTIAL_ANSWER_NOTE}")


async def dispatch_exposure(
    exposure: ExposureResource,
    *,
    result: RunResult,
    profile: ProfileTarget,
    var_callable: VarCallable,
    providers_dir: Path | None = None,
) -> None:
    missing = missing_template_vars(exposure, var_callable)
    if missing:
        log_debug_event(
            "[EXPOSURE]",
            "skip",
            reason="missing_vars",
            name=exposure.name,
            type=exposure.type,
            missing=missing,
        )
        apply_freshness(
            exposure.freshness.on_missing_vars,
            message=(
                f"Exposure '{exposure.name}' missing required vars: {', '.join(missing)} "
                "(set via --vars or abt.yaml vars)"
            ),
        )
        return

    if exposure.type not in _CREDENTIAL_FREE_TYPES:
        creds_preview = profile.get_credentials(exposure.credentials_ns)
        if exposure.type in _ATLASSIAN_TYPES:
            creds_ok = atlassian_triple_complete(creds_preview)
        elif exposure.type in _EMAIL_TYPES:
            creds_ok = email_credentials_complete(creds_preview)
        elif exposure.credentials_ns == "github":
            creds_ok = has_credentials(creds_preview) or github_env_token_present()
        else:
            creds_ok = has_credentials(creds_preview)
        if not creds_ok:
            log_debug_event(
                "[EXPOSURE]",
                "skip",
                reason="missing_credentials",
                name=exposure.name,
                type=exposure.type,
                credentials_ns=exposure.credentials_ns,
            )
            apply_freshness(
                exposure.freshness.on_missing_credentials,
                message=(
                    f"Exposure '{exposure.name}' has no usable credentials under namespace "
                    f"'{exposure.credentials_ns}' in profiles.yaml"
                    + (
                        f" ({exposure.type.capitalize()}: use credentials.atlassian with "
                        "url/server, username/email, and api_token)"
                        if exposure.type in _ATLASSIAN_TYPES
                        else " (Email: use credentials.email with host and from_address)"
                        if exposure.type in _EMAIL_TYPES
                        else ""
                    )
                ),
            )
            return
        credentials = creds_preview
    else:
        credentials = {}

    dispatcher = resolve_exposure_dispatcher(exposure.type, providers_dir=providers_dir)
    if dispatcher is None:
        registered = list_exposure_dispatcher_types(providers_dir=providers_dir)
        raise ValueError(
            f"No exposure dispatcher registered for type '{exposure.type}' (exposure '{exposure.name}')."
            f"{did_you_mean(exposure.type, registered)} Registered exposure types: {', '.join(registered)}. "
            "Install the package that provides it or register a dispatcher."
        )
    result = label_partial_answer(result)
    config = render_runtime_config_tree(exposure.config, var_callable=var_callable, paths=exposure.deferred_config)
    if _debug_diag.isEnabledFor(logging.DEBUG):
        payload_text = build_exposure_payload(result)
        log_debug_event(
            "[EXPOSURE]",
            "dispatch_begin",
            name=exposure.name,
            type=exposure.type,
            config=config,
            payload_chars=len(payload_text),
            payload_preview=preview_text_for_log(payload_text),
            result_ok=result.ok,
        )
    send = dispatcher.send if hasattr(dispatcher, "send") else dispatcher  # type: ignore[attr-defined]
    if _is_async_callable(send):
        await send(result=result, config=config, credentials=credentials)
    else:
        # Built-in adapters are sync (smtplib, slack_sdk, urlopen): keep them off the event loop.
        maybe_result = await asyncio.to_thread(send, result=result, config=config, credentials=credentials)
        if inspect.isawaitable(maybe_result):
            await maybe_result
    log_debug_event("[EXPOSURE]", "dispatch_returned", name=exposure.name, type=exposure.type)


def _is_async_callable(fn: Any) -> bool:
    """True for ``async def`` functions/methods and objects with an ``async def __call__``."""
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)


def build_ad_hoc_exposure(raw: str, *, var_callable: VarCallable | None = None) -> ExposureResource:
    """Parse ad-hoc ``--expose type:value`` syntax into resource.

    With *var_callable*, like a compiled exposure, ``var()`` is rendered here and only ``env_var()`` is kept
    for the run-time render. Without it nothing is rendered here and the run-time render handles every
    template in the operator-written text.
    """
    text = str(raw or "").strip()
    if ":" not in text:
        raise ValueError("--expose must use type:value syntax")
    typ, payload = text.split(":", 1)
    typ = typ.strip()
    payload = payload.strip()
    if not typ or not payload:
        raise ValueError("--expose must use type:value syntax")

    credentials_ns = typ
    if typ == "slack":
        channel_id = payload
        thread_ts = ""
        if ":" in payload:
            channel_id, thread_ts = payload.split(":", 1)
        cfg: dict[str, Any] = {"channel_id": channel_id.strip(), "thread_ts": thread_ts.strip()}
    elif typ == "jira":
        cfg = {"issue_key": payload}
        credentials_ns = "atlassian"
    elif typ == "confluence":
        cfg = {"page_id": payload}
        credentials_ns = "atlassian"
    elif typ == "github_pr_comment":
        if "#" not in payload:
            raise ValueError("--expose github_pr_comment requires owner/repo#pr_number")
        repo_part, pr_part = payload.rsplit("#", 1)
        try:
            pr_number = int(pr_part.strip())
        except ValueError as exc:
            raise ValueError(
                f"--expose github_pr_comment: PR number must be an integer, got {pr_part.strip()!r}"
            ) from exc
        cfg = {"repo": repo_part.strip(), "pr_number": pr_number}
        credentials_ns = "github"
    elif typ == "local":
        cfg = {"path": payload}
        credentials_ns = "local"
    elif typ == "email":
        cfg = {"to": payload}
        credentials_ns = "email"
    elif typ == "webhook":
        cfg = {"url": payload}
    else:
        cfg = {"value": payload}
    req_names = io_required_var_names_from_config(cfg)
    deferred = None
    if var_callable is not None:
        deferred = deferred_config_paths(cfg, nested_templates=False)
        cfg = {k: render_io_config_value(v, var_callable=var_callable, defer_env_var=True) for k, v in cfg.items()}
    return ExposureResource(
        unique_id="exposure.adhoc.cli",
        name="adhoc",
        type=typ,
        credentials_ns=credentials_ns,
        config=cfg,
        deferred_config=deferred,
        io_required_var_names=req_names,
        source_path="(cli --expose)",
    )


def build_exposure_payload(result: RunResult) -> str:
    """Common markdown/text payload for outbound integrations."""
    if result.text.strip():
        return result.text
    return orjson.dumps(
        {
            "ok": result.ok,
            "error": result.error,
            "warning": result.warning,
            "footnote": result.footnote,
        },
        default=str,
    ).decode()


__all__ = [
    "PARTIAL_ANSWER_NOTE",
    "ExposureDispatcher",
    "build_ad_hoc_exposure",
    "build_exposure_payload",
    "dispatch_exposure",
    "exposure_dispatcher",
    "list_exposure_dispatcher_types",
    "resolve_exposure_dispatcher",
]
