"""Agent lifecycle handler dispatch at the orchestrator boundary."""

from __future__ import annotations

from dataclasses import replace

from abt.contracts.types import RunResult
from abt.log import get_logger
from abt.runtime import AgentConfig

logger = get_logger(__name__)

# Exception types that indicate internal framework bugs (not user handler failures).
_FRAMEWORK_BUG_TYPES = (TypeError, AttributeError, ImportError, RuntimeError)


async def dispatch_agent_handlers_if_configured(
    config: AgentConfig,
    result: RunResult,
    *,
    run_id: str,
    run_results_dir: str | None = None,
    project_name: str | None = None,
    source_thread_keys: list[str] | None = None,
) -> RunResult:
    """Fire ``on_success`` or ``on_failure`` handlers and attach their records to *result*.

    *run_id* must be the agent's workspace run id (``rid``) so handler-visible
    ``context["run_id"]`` matches ``run_results.json`` and ``logs/abt.log`` for
    this run — that correlation is what lets handler-emitted side effects
    (audit/metric/notify) be joined back to the authoritative artifact.

    No-op when the config has no handlers for the active event. All configured handlers
    run (``fail_fast=False`` at dispatch) so ``run_results.json`` captures the
    full chain; escalation happens afterward.

    Failures in user handler code never mutate :attr:`RunResult.ok` when the handler
    record has ``fail_silent=True`` (default failure isolation). Escalation
    flips ``result.ok=False`` and populates ``result.error`` with the
    ``E_HANDLER_FAILED`` summary when **any** failed handler has ``fail_silent=False``
    **or** resolved ``fail_fast`` is ``True`` — **only when the agent was ok
    before handlers**. If the agent already failed, the original ``result.error`` is
    preserved (a raising ``on_failure`` handler must not paint over the real root
    cause). Records are always attached so the artifact write captures both
    outcomes.
    """
    import abt.core.orchestrator as orchestrator_pkg

    attr = "on_success" if result.ok else "on_failure"
    use_sites = getattr(config, attr, ())
    if not use_sites:
        return result
    try:
        from abt.runtime.project_runtime import get_active_manifest

        manifest = get_active_manifest()
    except Exception:
        logger.debug("Could not retrieve active manifest (expected in stateless context)", exc_info=True)
        manifest = None
    _project_name = project_name
    if not _project_name and manifest is not None:
        _project_name = getattr(manifest.metadata, "project_name", None)
    fail_fast = orchestrator_pkg.resolve_fail_fast(cli_flag=None, manifest=manifest)
    try:
        records = await orchestrator_pkg.dispatch_agent_lifecycle_handlers(
            agent_name=config.name,
            event="on_success" if result.ok else "on_failure",
            use_sites=tuple(use_sites),
            result=result,
            run_id=run_id,
            manifest=manifest,
            fail_fast=False,
            run_results_dir=run_results_dir,
            project_name=_project_name,
            source_thread_keys=source_thread_keys,
        )
    except Exception as exc:
        if isinstance(exc, _FRAMEWORK_BUG_TYPES):
            logger.error(
                "Handler dispatch failed due to internal framework error for agent '%s': %s",
                config.name,
                exc,
                exc_info=True,
            )
        else:
            logger.exception(
                "Handler dispatch failed for agent '%s': %s",
                config.name,
                exc,
            )
        return result
    if not records:
        return result

    was_ok = result.ok
    failed = [rec for rec in records if not rec.ok]
    escalate = [rec for rec in failed if fail_fast or not rec.fail_silent]
    merged_records = (*result.handler_records, *records)
    if escalate and was_ok:
        first = escalate[0]
        msg = (
            f"handler {first.class_name} ({first.event}) failed: "
            f"{first.error_message or first.error_code or 'unknown error'}"
        )
        return replace(result, ok=False, error=msg, handler_records=merged_records)
    return replace(result, handler_records=merged_records)
