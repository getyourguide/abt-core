"""Run one agent's head stream.

Entry point: ``execute_agent_in_workspace_core()``.  Assumes the workspace
directory is already prepared by the caller.

Execution order:
1. Validate hard timeout and token-budget policies before touching the LLM.
2. Execute the LangGraph agent stream with deadline/retry/guardrail policies.
3. Apply output-schema validation and attach dep-chain context to RunResult.

``extra_dep_results`` carries predecessor ``RunResult``s a caller already ran on this node's
behalf — the workflow executor (:mod:`abt.core.orchestrator.workflow_executor`) passes a node's
predecessor outputs this way so they roll up into this node's own footnote/dep chain, in the same way as any other dependency chain.

Returns a ``StreamRunOutcome`` — callers should check ``outcome.run_result.ok``
before consuming ``outcome.run_result.text``.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.checkpoint import CheckpointSpec, resolve_thread_id
from abt.checkpoint.thread_id import CheckpointConfigError
from abt.contracts.sinks import RunOutputSink
from abt.contracts.types import RunResult, RunStop
from abt.core.components.output_schema_step import apply_output_schema_validation
from abt.core.components.policies import (
    LlmStreamRetryPolicy,
    StreamExecutionPolicies,
    TokenBudgetPolicy,
)
from abt.core.components.stream_processor import StreamProcessor, combine_deadline_checks
from abt.core.components.workspace_phase import (
    AgentRunStreamState,
    attach_dep_chain_context,
)
from abt.core.orchestrator.guardrails import frozen_guardrails, log_guardrail_summary, report_guardrail_triggered
from abt.infra.debug_log import log_debug_event, preview_text_for_log
from abt.infra.io.workspace import workspace_dir_from_run_results_dir
from abt.infra.llm.constants import ABT_RUN_WARNING_OUTPUT_TRUNCATED
from abt.infra.llm.image_support import ImageAttachment
from abt.infra.llm.prompt_builder import build_messages
from abt.infra.stream_adapter import output_schema_tool_name_from_schema
from abt.infra.token_estimator import estimate_tokens
from abt.log import get_logger
from abt.runtime import AgentConfig

if TYPE_CHECKING:
    pass

logger = get_logger(__name__)

RunInWorkspace = Callable[..., Awaitable[RunResult]]


def _resolve_run_thread_id(
    *,
    thread_id: str | None,
    spec: CheckpointSpec,
    source_thread_keys: list[str] | None,
    config_name: str,
) -> str:
    try:
        run_thread_id = resolve_thread_id(
            explicit=thread_id or spec.thread_id,
            source_keys=source_thread_keys or [],
            agent_name=config_name,
            backend=spec.backend,
        )
    except CheckpointConfigError as exc:
        raise ValueError(str(exc)) from exc

    logger.info("[checkpoint] backend=%s thread_id=%r", spec.backend, run_thread_id)
    return run_thread_id


def _build_head_run_result(
    stream_result: Any,
    *,
    head_elapsed: float,
    config: AgentConfig,
    config_name: str,
    stream_state: AgentRunStreamState,
    rid: str,
) -> RunResult:
    """Turn a completed agent stream into the final ``RunResult``.

    Applies guardrail/warning classification, then output-schema validation,
    and attaches dep-chain context — covers the empty-response, guardrail-warned,
    and clean-success cases in one place so callers finalize the span/stream
    exactly once regardless of which branch was taken.
    """
    dep_results = stream_state.deps_for_head
    log_guardrail_summary(config_name, stream_result.guardrails, run_id=rid)
    frozen = frozen_guardrails(stream_result.guardrails)
    warn = stream_result.run_warning or ("recursion_limit" if stream_result.recursion_limited else "")
    # A pause is the run waiting on a human and a truncated answer is a finished one cut off by the model's
    # output limit; neither is a guard ending the run.
    stop = stream_result.stop or (
        RunStop(kind=warn) if warn and warn not in ("paused_for_approval", ABT_RUN_WARNING_OUTPUT_TRUNCATED) else None
    )

    # Common to every branch below.
    base_kwargs: dict[str, Any] = {"elapsed_seconds": head_elapsed, "guardrails": frozen, "stop": stop}
    # Execution stats: forwarded whenever the stream actually ran (both warn+no-text,
    # since a guardrail/recursion stop still executed tool calls, and the two
    # had-text branches) — but NOT the plain "Empty response" case, which never ran.
    execution_kwargs: dict[str, Any] = {
        "tools_used": stream_result.tools_used,
        "skills_used": stream_result.skills_used,
        "agents_used": stream_result.agents_used,
        "input_tokens": stream_result.total_in,
        "output_tokens": stream_result.total_out,
    }

    def _finalize(run_result: RunResult) -> RunResult:
        attached = attach_dep_chain_context(run_result, dep_results=dep_results, agent_name=config_name)
        return apply_output_schema_validation(
            config,
            attached,
            contract_fallback_text=stream_result.contract_fallback_text,
        )

    if warn:
        report_guardrail_triggered(
            guardrail=warn,
            agent_name=config_name,
            detail=f"detector={stop.detector} reason={stop.reason}" if stop and stop.detector else "",
            run_id=rid,
        )
        if not stream_result.had_text:
            detail = f"Run stopped due to {warn} before any response text was produced"
            return attach_dep_chain_context(
                RunResult(**base_kwargs, **execution_kwargs, ok=False, error=detail, warning=warn),
                dep_results=dep_results,
                agent_name=config_name,
            )
        return _finalize(
            RunResult(
                **base_kwargs,
                **execution_kwargs,
                ok=True,
                warning=warn,
                text=stream_result.full_text,
                footnote=stream_result.footnote,
            )
        )

    if not stream_result.had_text:
        logger.warning("Agent produced no text output")
        return attach_dep_chain_context(
            RunResult(**base_kwargs, ok=False, error="Empty response"),
            dep_results=dep_results,
            agent_name=config_name,
        )

    return _finalize(
        RunResult(
            **base_kwargs,
            **execution_kwargs,
            ok=True,
            text=stream_result.full_text,
            footnote=stream_result.footnote,
        )
    )


async def execute_agent_in_workspace_core(
    config: AgentConfig,
    prompt: str,
    *,
    thread_context: str | None,
    thread_id: str | None,
    run_results_dir: Path,
    rid: str,
    deadline_check: Callable[[], bool] | None,
    stream_processor: StreamProcessor | None,
    processor: StreamProcessor,
    config_name: str,
    sink: RunOutputSink,
    safe_stop_stream: Callable[[str | None], None],
    stream_state: AgentRunStreamState,
    checkpoint_spec: CheckpointSpec | None = None,
    source_thread_keys: list[str] | None = None,
    run_in_workspace: RunInWorkspace | None = None,
    extra_dep_results: tuple[RunResult, ...] = (),
    images: list[ImageAttachment] | None = None,
) -> RunResult:
    """Run the head agent stream, folding in any predecessor results the caller already ran."""
    import abt.core.orchestrator as orchestrator_pkg

    if run_in_workspace is None:
        from abt.core.orchestrator.agent_run import run_agent_in_workspace

        run_in_workspace = run_agent_in_workspace

    spec = checkpoint_spec or CheckpointSpec()

    run_thread_id = _resolve_run_thread_id(
        thread_id=thread_id,
        spec=spec,
        source_thread_keys=source_thread_keys,
        config_name=config_name,
    )

    workspace_dir = workspace_dir_from_run_results_dir(run_results_dir)

    backend = orchestrator_pkg.get_backend(spec.backend)
    normalizer = getattr(backend, "normalize_thread_id", None)
    if normalizer is not None:
        run_thread_id = normalizer(run_thread_id)

    skill_files: dict[str, Any] = {}

    async with backend.build(spec_config=spec.config, workspace_dir=workspace_dir) as saver:
        agent = orchestrator_pkg.create_agent_from_config(config, run_results_dir=run_results_dir, checkpointer=saver)
        logger.debug("[RUN] Agent runnable created for %r (run_id=%s)", config_name, rid)

        stream_state.deps_for_head = extra_dep_results
        head_thread_context = thread_context
        log_debug_event(
            "[AGENT_MESSAGES]",
            "head_thread_context",
            agent=config_name,
            thread_chars=len(head_thread_context or ""),
            thread_preview=preview_text_for_log(head_thread_context or ""),
        )

        initial_messages = build_messages(
            prompt,
            head_thread_context,
            few_shots=config.few_shots,
            images=images,
        )
        log_debug_event(
            "[AGENT_MESSAGES]",
            "user_prompt",
            agent=config_name,
            few_shot_messages=len(config.few_shots or ()),
            user_prompt_chars=len(prompt or ""),
            user_prompt_preview=preview_text_for_log(prompt or ""),
        )
        total_static_text = "".join(
            m.content if isinstance(m.content, str) else str(m.content) for m in initial_messages
        )
        logger.info(
            "Invoking agent: %d initial messages | %d chars | ~%d tokens",
            len(initial_messages),
            len(total_static_text),
            estimate_tokens(total_static_text),
        )

        effective_deadline = combine_deadline_checks(deadline_check)
        hard_timeout_seconds: float | None = None
        raw_hard = getattr(config, "hard_timeout_seconds", None)
        if raw_hard is not None:
            try:
                hs = float(raw_hard)
            except (TypeError, ValueError):
                hs = None
            if hs is not None and hs > 0:
                hard_timeout_seconds = hs
        budget = TokenBudgetPolicy()
        execution_policies = StreamExecutionPolicies(
            hard_timeout_seconds=hard_timeout_seconds,
            retry=LlmStreamRetryPolicy.from_settings(),
        )
        n_deps = 0
        total_agents = n_deps + 1
        head_t0 = time.monotonic()
        stream_state.head_t0 = head_t0
        sink.begin_agent_span(config_name, n_deps + 1, total_agents)
        stream_state.head_span_started = True

        def _end_head_span(rr: RunResult) -> None:
            sink.end_agent_span(
                config_name,
                elapsed_s=time.monotonic() - head_t0,
                input_tokens=rr.input_tokens,
                output_tokens=rr.output_tokens,
                ok=rr.ok,
                error=rr.error or "",
            )

        backend_extras = backend.extra_configurable(spec.config)

        try:
            stream_result = await processor.execute(
                agent=agent,
                initial_messages=initial_messages,
                skill_files=skill_files,
                sink=sink,
                thread_id=run_thread_id,
                deadline_check=effective_deadline,
                include_files=bool(config.subagents),
                stream_callbacks=budget.callbacks(),
                execution_policies=execution_policies,
                configurable_extras=backend_extras or None,
                output_schema_tool_name=output_schema_tool_name_from_schema(getattr(config, "output_schema", None)),
                run_id=rid,
                agent_name=config_name,
                agent_index=n_deps + 1,
                total_agents=total_agents,
                metadata=getattr(config, "meta", None),
                tags=getattr(config, "tags", None),
            )
        except Exception as stream_exc:
            head_elapsed = max(0.0, time.monotonic() - head_t0)
            err = str(stream_exc).strip() or type(stream_exc).__name__
            _end_head_span(
                RunResult(
                    ok=False,
                    error=err,
                    input_tokens=0,
                    output_tokens=0,
                    elapsed_seconds=head_elapsed,
                )
            )
            raise
        logger.debug("[RUN] Stream processor completed for %r (run_id=%s)", config_name, rid)

        head_elapsed = max(0.0, time.monotonic() - head_t0)
        run_result = _build_head_run_result(
            stream_result,
            head_elapsed=head_elapsed,
            config=config,
            config_name=config_name,
            stream_state=stream_state,
            rid=rid,
        )
        _end_head_span(run_result)
        safe_stop_stream(None)
        return run_result
