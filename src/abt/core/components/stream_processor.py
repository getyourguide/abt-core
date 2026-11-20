"""LangGraph streaming loop and token aggregation.

``recursion_limit`` is not set here: it is bound on the compiled agent via
``with_config`` in :func:`abt.runtime.create_agent_from_config` (see
:mod:`abt.runtime.effective_config` for resolution).

Run hard timeout from ``hard_timeout_seconds`` is enforced with ``asyncio.wait_for`` when
passed via :class:`StreamExecutionPolicies` from the orchestrator.
Optional caller ``deadline_check`` (e.g. sequential parent deadline) remains
cooperative inside the stream loop.
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Callable, Sequence
from typing import Any, NamedTuple

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from langgraph.errors import GraphRecursionError
from tenacity import retry_if_exception, stop_after_attempt
from tenacity.asyncio import AsyncRetrying
from tenacity.wait import wait_base

from abt.contracts.sinks import RunOutputSink
from abt.contracts.types import RunGuardrailSummary, RunStop
from abt.core.components.policies import (
    LlmStreamRetryPolicy,
    StreamExecutionPolicies,
    default_retryable_llm_stream_exception,
)
from abt.infra.llm.constants import ABT_RUN_WARNING_OUTPUT_TRUNCATED
from abt.infra.llm.logging_callback import TokenAuditCallback
from abt.infra.run_identity import correlation_run_id
from abt.infra.stream_adapter import (
    FootnoteConfig,
    StreamRunState,
    apply_stream_chunk,
    emit_final_structured_to_sink,
    finalize_stream_text,
    flush_pending_subagent_credits,
    stream_footnote,
)
from abt.log import get_logger

logger = get_logger(__name__)


class StreamRunOutcome(NamedTuple):
    had_text: bool
    footnote: str
    full_text: str
    recursion_limited: bool
    tools_used: tuple[str, ...]
    total_in: int
    total_out: int
    #: ``""`` | ``"recursion_limit"`` | ``"timeout"`` | ``"budget_exhausted"`` | ``"loop_detected"`` | ``"paused_for_approval"`` | ``"output_truncated"``
    run_warning: str = ""
    guardrails: RunGuardrailSummary | None = None
    #: Alternate contract text when streamed markdown differs from schema tool output.
    contract_fallback_text: str = ""
    #: Why a guard ended the run (detector, reason); ``None`` for every other outcome.
    stop: RunStop | None = None
    #: Skill slugs read during the run.
    skills_used: tuple[str, ...] = ()
    #: Deep Agents ``task`` delegations (subagent names) made during the run.
    agents_used: tuple[str, ...] = ()


def _finalize_stream_guardrails(state: StreamRunState) -> RunGuardrailSummary | None:
    """Copy stream accumulators into guardrails; return ``None`` when empty.

    Only sets ``middleware_warning`` when it hasn't already been set by a
    detector (preserves the first warning rather than silently overwriting).
    ``tools_used_count`` is a derived metric — set it only when other telemetry
    is present so an otherwise-empty guardrails block isn't emitted just because
    the agent used tools.
    """
    summary = state.guardrails
    if state.middleware_warning and not summary.middleware_warning:
        summary.middleware_warning = state.middleware_warning
    has_telemetry = (
        summary.model_calls > 0 or summary.thread_chars_peak > 0 or summary.middleware_warning or summary.loop_events
    )
    if has_telemetry:
        summary.tools_used_count = len(state.tools_seen)
    return None if summary.is_empty() else summary


_footnote_config_cache: dict[int, FootnoteConfig | None] = {}


def _resolve_footnote_config() -> FootnoteConfig | None:
    try:
        from abt.runtime_context import get_project_config

        cfg = get_project_config()
    except Exception:
        return None
    cache_key = id(cfg)
    if cache_key in _footnote_config_cache:
        return _footnote_config_cache[cache_key]
    result: FootnoteConfig | None = None
    if cfg.footnote is not None:
        try:
            result = FootnoteConfig.model_validate(cfg.footnote)
        except Exception:
            logger.warning("Invalid config.footnote in abt.yaml — using defaults")
    _footnote_config_cache[cache_key] = result
    return result


def _stream_outcome_from_state(
    state: StreamRunState,
    sink: RunOutputSink,
    *,
    recursion_limited: bool,
    run_warning: str,
) -> StreamRunOutcome:
    footnote = stream_footnote(
        state.tools_seen,
        state.agents_seen,
        state.skills_seen,
        state.total_in,
        state.total_out,
        config=_resolve_footnote_config(),
    )
    emit_final_structured_to_sink(sink, state)
    full_text, contract_fallback_text = finalize_stream_text(state)
    return StreamRunOutcome(
        had_text=state.had_text,
        footnote=footnote,
        full_text=full_text,
        recursion_limited=recursion_limited,
        tools_used=tuple(state.tools_seen),
        total_in=state.total_in,
        total_out=state.total_out,
        run_warning=run_warning,
        stop=state.middleware_stop if state.middleware_warning == run_warning else None,
        guardrails=_finalize_stream_guardrails(state),
        contract_fallback_text=contract_fallback_text,
        skills_used=tuple(state.skills_seen),
        agents_used=tuple(state.agents_seen),
    )


def combine_deadline_checks(
    *checks: Callable[[], bool] | None,
) -> Callable[[], bool] | None:
    """Return a single deadline, or ``None``. Fires if **any** constituent check is true."""
    parts = [c for c in checks if c is not None]
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    return lambda: any(c() for c in parts)


def _retry_sleep_seconds(policy: LlmStreamRetryPolicy, failed_attempt_index: int) -> float:
    """*failed_attempt_index* is 0-based (0 = after first failure, before second attempt)."""
    raw = policy.min_wait_seconds * (policy.exponential_base**failed_attempt_index)
    capped = min(policy.max_wait_seconds, raw)
    return capped * (0.5 + 0.5 * random.random())


class _WaitStreamRetry(wait_base):
    """Jittered backoff matching :func:`_retry_sleep_seconds`."""

    def __init__(self, policy: LlmStreamRetryPolicy) -> None:
        super().__init__()
        self.policy = policy

    def __call__(self, retry_state: object) -> float:  # type: ignore[override]
        # attempt_number is 1-based; first wait is before attempt 2 → index 0
        rs = retry_state
        n = int(getattr(rs, "attempt_number", 1))
        failed_idx = max(0, n - 2)
        return _retry_sleep_seconds(self.policy, failed_idx)


def _log_stream_end(
    thread_id: str,
    outcome: StreamRunOutcome,
    stream_started_at: float,
) -> None:
    logger.info(
        "[STREAM] END thread_id=%r warning=%s had_text=%s tools=%d tokens=%d/%d elapsed=%.2fs",
        thread_id,
        outcome.run_warning or "",
        outcome.had_text,
        len(outcome.tools_used),
        outcome.total_in,
        outcome.total_out,
        time.monotonic() - stream_started_at,
    )


async def _drive_stream_once(
    *,
    state: StreamRunState,
    agent: Any,
    initial_messages: list[BaseMessage],
    skill_files: dict[str, Any],
    sink: RunOutputSink,
    thread_id: str,
    deadline_check: Callable[[], bool] | None,
    include_files: bool,
    callbacks: list[BaseCallbackHandler],
    configurable_extras: dict[str, Any] | None = None,
    resume_command: Any | None = None,  # langgraph.types.Command for approval resume path
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
) -> StreamRunOutcome:
    graph_input: Any = resume_command if resume_command is not None else {"messages": initial_messages}
    if resume_command is None and include_files:
        graph_input["files"] = skill_files

    configurable: dict[str, Any] = {"thread_id": thread_id}
    if configurable_extras:
        configurable.update(configurable_extras)

    # A confirmation-gated tool call pauses the graph the same way regardless
    # of who resolves it. Slack/Jira (ExternalApprovalGate) resolve out of
    # process — bubble the pause up as "paused_for_approval" unchanged. Every other gate (CLI TTY,
    # serve-API SSE, bypass, or no gate at all) resolves synchronously right here and the
    # stream keeps going — there is no "pause and come back later" need for
    # those surfaces (see abt.infra.approvals.resolve_interactive).
    while True:
        timed_out = False
        try:
            async for chunk in agent.astream(
                graph_input,
                config={
                    "callbacks": callbacks,
                    "configurable": configurable,
                    "metadata": metadata or {},
                    "tags": list(tags or []),
                },
                stream_mode=["messages", "updates", "custom"],
                subgraphs=True,
                version="v2",
            ):
                sink.tick()
                apply_stream_chunk(chunk, state, sink)
                if deadline_check is not None and deadline_check():
                    logger.warning("Run deadline reached — stopping graph stream early")
                    timed_out = True
                    flush_pending_subagent_credits(state)
                    break
        except GraphRecursionError:
            logger.warning("[STREAM] recursion limit reached for thread_id=%r", thread_id)
            return _stream_outcome_from_state(state, sink, recursion_limited=True, run_warning="recursion_limit")

        if not timed_out and state.has_interrupt:
            from abt.infra.approvals.resolve_interactive import (
                InterruptBubblesUp,
                resolve_interactive_interrupt,
            )

            try:
                graph_input = await resolve_interactive_interrupt(agent, checkpoint_configurable=configurable)
            except InterruptBubblesUp:
                pass  # external (Slack/Jira) gate — fall through, report paused_for_approval
            else:
                state.has_interrupt = False
                continue  # resolved in-process — drive the stream again with the resume Command

        break

    # Precedence: a hard wall-clock ``timeout`` is the more urgent signal and
    # must not be masked by an earlier ``__interrupt__`` chunk still lingering
    # in ``state.has_interrupt``.  Both states can co-occur when an interrupt
    # is emitted mid-stream (resume path) and the deadline fires before the
    # loop exits; in that case the operator needs to see the timeout first —
    # the pending approval remains visible via ``abt approvals list`` and is
    # still resumable, independent of this warning field.
    #
    # ``middleware_warning`` carries the exact marker value from the middleware
    # that triggered the graceful wrap-up (``"budget_exhausted"`` or
    # ``"loop_detected"``).  It ranks lower than timeout/interrupt so those
    # signals are not obscured.
    if timed_out:
        run_warning = "timeout"
    elif state.has_interrupt:
        run_warning = "paused_for_approval"
    elif state.middleware_warning:
        run_warning = state.middleware_warning
    elif state.output_truncated:
        run_warning = ABT_RUN_WARNING_OUTPUT_TRUNCATED
    else:
        run_warning = ""

    return _stream_outcome_from_state(state, sink, recursion_limited=False, run_warning=run_warning)


class StreamProcessor:
    """Runs the compiled agent graph and forwards chunks to a :class:`RunOutputSink`."""

    async def execute(
        self,
        *,
        agent: Any,
        initial_messages: list[BaseMessage],
        skill_files: dict[str, Any],
        sink: RunOutputSink,
        thread_id: str,
        deadline_check: Callable[[], bool] | None = None,
        include_files: bool = True,
        stream_callbacks: Sequence[BaseCallbackHandler] | None = None,
        execution_policies: StreamExecutionPolicies | None = None,
        configurable_extras: dict[str, Any] | None = None,
        resume_command: Any | None = None,
        output_schema_tool_name: str | None = None,
        run_id: str = "",
        agent_name: str = "",
        agent_index: int = 0,
        total_agents: int = 0,
        metadata: dict[str, Any] | None = None,
        tags: Sequence[str] | None = None,
    ) -> StreamRunOutcome:
        return await run_agent_stream(
            agent=agent,
            initial_messages=initial_messages,
            skill_files=skill_files,
            sink=sink,
            thread_id=thread_id,
            deadline_check=deadline_check,
            include_files=include_files,
            stream_callbacks=stream_callbacks,
            execution_policies=execution_policies,
            configurable_extras=configurable_extras,
            resume_command=resume_command,
            output_schema_tool_name=output_schema_tool_name,
            run_id=run_id,
            agent_name=agent_name,
            agent_index=agent_index,
            total_agents=total_agents,
            metadata=metadata,
            tags=tags,
        )


async def run_agent_stream(
    *,
    agent: Any,
    initial_messages: list[BaseMessage],
    skill_files: dict[str, Any],
    sink: RunOutputSink,
    thread_id: str,
    deadline_check: Callable[[], bool] | None = None,
    include_files: bool = True,
    stream_callbacks: Sequence[BaseCallbackHandler] | None = None,
    execution_policies: StreamExecutionPolicies | None = None,
    configurable_extras: dict[str, Any] | None = None,
    resume_command: Any | None = None,
    output_schema_tool_name: str | None = None,
    run_id: str = "",
    agent_name: str = "",
    agent_index: int = 0,
    total_agents: int = 0,
    metadata: dict[str, Any] | None = None,
    tags: Sequence[str] | None = None,
) -> StreamRunOutcome:
    """Run the agent via astream v2 and stream progress through ``sink``."""
    from abt.infra.observability.hooks import (
        begin_agent_stream_observability,
        ensure_stream_callbacks,
        finalize_agent_stream_observability,
    )

    policies = execution_policies or StreamExecutionPolicies()
    retry = policies.retry or LlmStreamRetryPolicy(
        max_attempts=1,
        min_wait_seconds=0.0,
        max_wait_seconds=0.0,
    )
    max_attempts = max(1, retry.max_attempts)
    is_retryable = policies.retryable_exception or default_retryable_llm_stream_exception
    hard_s = policies.hard_timeout_seconds
    if hard_s is not None and hard_s <= 0:
        hard_s = None

    base_callbacks: list[BaseCallbackHandler] = (
        list(stream_callbacks) if stream_callbacks is not None else [TokenAuditCallback()]
    )
    effective_run_id = correlation_run_id(workspace_run_id=run_id, fallback=thread_id)
    callbacks = ensure_stream_callbacks(
        base_callbacks,
        run_id=effective_run_id,
        agent_name=agent_name,
    )

    stream_started_at = time.monotonic()
    begin_agent_stream_observability(
        run_id=effective_run_id,
        agent_name=agent_name or thread_id,
        agent_index=agent_index,
        total_agents=total_agents,
    )
    logger.info(
        "[STREAM] START thread_id=%r include_files=%s callbacks=%d hard_timeout=%s max_attempts=%d",
        thread_id,
        include_files,
        len(callbacks),
        hard_s,
        max_attempts,
    )

    def _retryable_stream_exc(exc: BaseException) -> bool:
        if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
            return False
        return is_retryable(exc)

    # Shared across stream retries so transient LLM errors do not drop credited subagent usage.
    # A full stream retry may re-run subagents and add credits again (matches provider billing).
    subagent_credits: dict[str, int] = {"total": 0}

    async def _single_attempt() -> StreamRunOutcome:
        extras = dict(configurable_extras) if configurable_extras else {}
        extras["_abt_subagent_credits"] = subagent_credits
        extras["_abt_subagent_credits_owner"] = True

        state = StreamRunState()
        if output_schema_tool_name:
            state.output_schema_tool_name = output_schema_tool_name
        state._subagent_credits = subagent_credits
        extras["_abt_guardrails"] = state.guardrails
        extras["_abt_guardrails_owner"] = True

        async def _one_pass() -> StreamRunOutcome:
            return await _drive_stream_once(
                state=state,
                agent=agent,
                initial_messages=initial_messages,
                skill_files=skill_files,
                sink=sink,
                thread_id=thread_id,
                deadline_check=deadline_check,
                include_files=include_files,
                callbacks=callbacks,
                configurable_extras=extras,
                resume_command=resume_command,
                metadata=metadata,
                tags=tags,
            )

        if hard_s is not None:
            try:
                return await asyncio.wait_for(_one_pass(), timeout=hard_s)
            except TimeoutError:
                logger.warning(
                    "[STREAM] hard timeout (asyncio.wait_for) for thread_id=%r after %.2fs",
                    thread_id,
                    hard_s,
                )
                flush_pending_subagent_credits(state)
                return _stream_outcome_from_state(state, sink, recursion_limited=False, run_warning="timeout")
        return await _one_pass()

    def _before_stream_sleep(retry_state: object) -> None:
        rs = retry_state
        out = getattr(rs, "outcome", None)
        exc = out.exception() if out is not None and out.failed else None
        exc_t = type(exc).__name__ if exc is not None else "?"
        n = int(getattr(rs, "attempt_number", 1))
        delay = float(getattr(rs, "upcoming_sleep", 0.0) or 0.0)
        logger.warning(
            "[STREAM] transient error %s on attempt %d/%d — sleeping %.2fs then retrying",
            exc_t,
            n,
            max_attempts,
            delay,
        )

    stream_finalized = False
    try:
        async for attempt_ctx in AsyncRetrying(
            stop=stop_after_attempt(max_attempts),
            wait=_WaitStreamRetry(retry),
            retry=retry_if_exception(_retryable_stream_exc),
            before_sleep=_before_stream_sleep,
            sleep=asyncio.sleep,
            reraise=True,
        ):
            with attempt_ctx:
                outcome = await _single_attempt()
                _log_stream_end(thread_id, outcome, stream_started_at)
                warn = outcome.run_warning or ("recursion_limit" if outcome.recursion_limited else "")
                finalize_agent_stream_observability(
                    run_id=effective_run_id,
                    agent_name=agent_name or thread_id,
                    started_at=stream_started_at,
                    ok=not warn or outcome.had_text,
                    input_tokens=outcome.total_in,
                    output_tokens=outcome.total_out,
                    error=warn,
                    agent_index=agent_index,
                    total_agents=total_agents,
                )
                stream_finalized = True
                return outcome
    except BaseException as exc:
        if not stream_finalized:
            finalize_agent_stream_observability(
                run_id=effective_run_id,
                agent_name=agent_name or thread_id,
                started_at=stream_started_at,
                ok=False,
                input_tokens=0,
                output_tokens=0,
                error=type(exc).__name__,
                agent_index=agent_index,
                total_agents=total_agents,
            )
        raise

    raise RuntimeError("stream retry loop exited without outcome")  # pragma: no cover
