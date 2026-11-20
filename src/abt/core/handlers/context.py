"""Build the ``**context`` dict passed to :meth:`abt.sdk.Handler.run`.

Centralized here so every dispatch seam (per-agent in the orchestrator,
per-agent in ``dispatch_run``, per-run in the CLI decorator) produces the
same shape — the :class:`abt.sdk.HandlerContext` TypedDict is the documented
contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from abt.contracts.types import RunResult

if TYPE_CHECKING:
    from abt.artifacts.models import WritableManifest

    from .api import HandlerApi


__all__ = [
    "RunStatus",
    "build_agent_context",
    "build_run_context",
    "run_status",
]

#: ``status`` a handler sees. ``timeout``/``paused`` come from the typed ``RunResult.warning``
#: the stream processor and the approvals gate set — never from matching error text.
RunStatus = Literal["ok", "failed", "timeout", "paused"]
_PAUSED_WARNINGS = frozenset({"paused", "paused_for_approval"})

HookEvent = Literal[
    "on_success",
    "on_failure",
    "on_start",
    "on_end",
]


def run_status(result: RunResult | None) -> RunStatus:
    """The one mapping from a :class:`RunResult` to a handler ``status`` (``None`` = never ran)."""
    if result is None:
        return "failed"
    warning = getattr(result, "warning", "") or ""
    if warning in _PAUSED_WARNINGS:
        return "paused"
    if result.ok:
        return "ok"
    return "timeout" if warning == "timeout" else "failed"


def _error_payload(result: RunResult | None) -> dict[str, str] | None:
    if result is None or result.ok:
        return None
    return {
        "code": "",  # best-effort; orchestrator may attach a stable code later.
        "message": (result.error or "").strip(),
    }


def _token_usage_for_result(result: RunResult) -> dict[str, int]:
    return {
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "total_input_tokens": result.total_input_tokens,
        "total_output_tokens": result.total_output_tokens,
    }


def _base_context(
    *,
    event: HookEvent,
    run_id: str,
    api: HandlerApi,
) -> dict[str, Any]:
    return {
        "event": event,
        "run_id": run_id,
        "abt": api,
    }


def build_agent_context(
    *,
    event: HookEvent,
    run_id: str,
    agent_name: str,
    result: RunResult,
    manifest: WritableManifest | None,
    class_name: str,
    run_results_dir: str | None = None,
    project_name: str | None = None,
    source_thread_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Context for an agent-scoped handler (:class:`HandlerContext` ``scope="agent"``)."""
    ctx = _base_context(event=event, run_id=run_id, api=_api_for(class_name, manifest=manifest))
    ctx.update(
        {
            "scope": "agent",
            "agent_name": agent_name,
            "status": run_status(result),
            "text": result.text,
            "structured": result.structured,
            "token_usage": _token_usage_for_result(result),
            "elapsed_seconds": round(result.elapsed_seconds, 6),
        }
    )
    if run_results_dir:
        ctx["run_results_dir"] = run_results_dir
    if project_name:
        ctx["project_name"] = project_name
    if source_thread_keys:
        ctx["source_thread_keys"] = list(source_thread_keys)
    err = _error_payload(result)
    if err is not None:
        ctx["error"] = err
    return ctx


def build_run_context(
    *,
    event: HookEvent,
    run_id: str,
    aggregated_token_usage: dict[str, int],
    cli_args: list[str] | None,
    target_profile: str | None,
    manifest: WritableManifest | None,
    class_name: str,
    status: RunStatus = "ok",
) -> dict[str, Any]:
    """Context for a run-invocation-scoped handler (:class:`HandlerContext` ``scope="run"``)."""
    ctx = _base_context(event=event, run_id=run_id, api=_api_for(class_name, manifest=manifest))
    ctx.update(
        {
            "scope": "run",
            "status": status,
            "token_usage": dict(aggregated_token_usage),
            "cli_args": list(cli_args or []),
            "target_profile": target_profile or "",
        }
    )
    return ctx


def _api_for(class_name: str, *, manifest: WritableManifest | None) -> HandlerApi:
    from .api import build_handler_api

    return build_handler_api(class_name, manifest=manifest)
