"""Run lifecycle and output plumbing around a single node's execution.

Decorator/sink wiring that every dispatch entry point shares — split out of ``coordinator.py`` so lifecycle-wiring logic gets targeted unit tests without spinning up a real dispatch.
"""

from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.contracts.sinks import NodeSuccessSink, RunOutputSink
from abt.contracts.types import RunResult
from abt.infra.observability.config import is_braintrust_enabled
from abt.infra.run_identity import format_run_id, get_run_id
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.workflows import WorkflowResource

logger = get_logger(__name__)


def _build_node_success_sink(
    *,
    manifest: WritableManifest,
    profile: Any,
    project_root: Path,
    providers_dir: Path | None,
    transform_capture: dict[str, str],
) -> NodeSuccessSink:
    """Bind the agent-grain choke point to this dispatch's run-scoped state.

    ``seen`` is a fresh set per call — i.e. per dispatch invocation — so ``run_id`` dedup
    is scoped to one run, never leaks across unrelated dispatches sharing a
    long-lived process (``abt watch consume``, the SDK, tests).
    """
    from abt.exposures.firing import on_node_success

    seen: set[str] = set()

    async def _sink(result: RunResult) -> RunResult | None:
        return await on_node_success(
            result,
            manifest=manifest,
            seen=seen,
            profile=profile,
            project_root=project_root,
            providers_dir=providers_dir,
            transform_capture=transform_capture,
        )

    return _sink


def resolve_dispatch_workflow(manifest: WritableManifest, name: str) -> WorkflowResource:
    """The workflow *name* dispatches, or ``E_UNKNOWN_WORKFLOW`` (an agent name redirects to ``abt run``)."""
    from abt.exceptions import RuntimeExecutionError
    from abt.selector import resolve_workflow_selection

    try:
        return resolve_workflow_selection(manifest, name)
    except ValueError as exc:
        raise RuntimeExecutionError(str(exc), code="E_UNKNOWN_WORKFLOW", exit_code=1) from exc


def _with_run_lifecycle(fn: Any) -> Any:
    """Fire ``run_lifecycle.on_start`` / ``on_end`` around one workflow dispatch.

    Lives on :func:`run_manifest_workflow` itself (not the CLI) so every entry
    point — ``abt dispatch``, ``AbtRunner``/``abt watch``, ``abt chat``, the SDK —
    gets identical audit semantics: ``on_start`` may veto (``fail_fast`` →
    raised AbtError) before any model call; ``on_end`` fires in ``finally``
    and never raises.
    """
    import functools

    @functools.wraps(fn)
    async def wrapper(workflow_name: str, **kwargs: Any) -> Any:
        from abt.commands._run_lifecycle import run_lifecycle_scope
        from abt.core.handlers.dispatcher import suppress_handlers
        from abt.infra.observability.braintrust_callbacks import braintrust_workflow_span_scope
        from abt.runtime.effective_config import resolve_workflow_tags_inherit

        manifest = kwargs["manifest"]
        # Validate the name before on_start: an unknown workflow is not a run, so it must not
        # fire project run_lifecycle handlers.
        workflow = resolve_dispatch_workflow(manifest, workflow_name)
        rid = kwargs.get("run_id") or get_run_id() or format_run_id(kind="dispatch", subject=workflow_name)
        kwargs["run_id"] = rid
        target = kwargs.get("target") or ""
        span_name = workflow.name
        span_tags = None
        if workflow.tags and not resolve_workflow_tags_inherit(project_root=kwargs.get("project_root")):
            span_tags = tuple(workflow.tags)
            if not is_braintrust_enabled():
                logger.warning(
                    "workflow %r sets tags_inherit=false with tags=%s, but Braintrust isn't "
                    "enabled — these tags will not appear anywhere for this run",
                    workflow.name,
                    workflow.tags,
                )
        with (
            suppress_handlers() if kwargs.get("skip_exposures") else nullcontext(),
            braintrust_workflow_span_scope(span_name, tags=span_tags),
        ):
            async with run_lifecycle_scope(manifest=manifest, run_id=rid, target_profile=target) as lifecycle:
                kwargs["run_id"] = lifecycle.run_id
                lifecycle.result = await fn(workflow_name, **kwargs)
                return lifecycle.result

    return wrapper


def _emit_final_output(text: str, sink: RunOutputSink | None) -> None:
    """Print the entry node's final answer — used when live streaming was suppressed
    because a transformer was going to rewrite it: the transformed text is the
    only thing the user sees, not the raw answer followed by the transformed one."""
    if sink is not None:
        sink.append_markdown("\n" + text + "\n")
    else:
        sys.stdout.write("\n" + text + "\n")
        sys.stdout.flush()
