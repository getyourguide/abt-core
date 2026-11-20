"""Runtime :class:`HandlerDispatcher` — executes use-sites with timeouts + failure isolation.

Design rules (per plan + cross-framework review):

* **Serial by default.** Fan-out is opt-in via ``parallel=True`` and clamps to
  :func:`abt.infra.concurrency.cap_by_threads_budget` so handlers share the global
  ``--threads`` budget.
* **Per-handler timeout.** Every invocation is wrapped in :func:`asyncio.wait_for`
  using the class ``timeout_seconds`` (or the use-site override).
* **Failure isolation.** A raising handler never fails the parent run unless
  ``fail_fast=True`` — matches Airflow / Prefect / Dagster semantics. A strict
  mode opt-in (``abt run --fail-on-handler-error`` / ``ABT_HANDLERS_FAIL_FAST=1``)
  escalates the first failed record to :class:`AbtError` after every handler in
  the chain has been given a chance to run.
* Sync ``run`` implementations are dispatched through :func:`asyncio.to_thread`
  so they never block the event loop.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal

from abt.contracts.bench import current_benchmark_active
from abt.core.handlers.records import HandlerExecutionRecord
from abt.exceptions import AbtError
from abt.infra.concurrency import cap_by_threads_budget
from abt.log import get_logger
from abt.sdk import Handler

__all__ = [
    "HandlerDispatchPlan",
    "HandlerDispatcher",
    "PreparedHandlerInvocation",
    "handlers_suppressed",
    "suppress_handlers",
]

logger = get_logger(__name__)

handlers_suppressed: contextvars.ContextVar[bool] = contextvars.ContextVar("abt_handlers_suppressed", default=False)


@contextmanager
def suppress_handlers() -> Iterator[None]:
    """Skip every handler dispatch inside the block.

    ``--skip-exposures`` promises a run with no outbound delivery, but handlers are arbitrary
    Python (Slack / S3 / Jira posts) that exposures don't govern, so they must not fire either.
    The check lives in ``runtime._build_plan`` so a suppressed handler isn't even constructed.
    """
    token = handlers_suppressed.set(True)
    try:
        yield
    finally:
        handlers_suppressed.reset(token)


@dataclass(frozen=True, slots=True)
class PreparedHandlerInvocation:
    """One ready-to-run handler invocation: instantiated class + context kwargs."""

    class_name: str
    handler: Handler
    context: dict[str, Any]
    event: Literal["on_success", "on_failure", "on_start", "on_end"]
    scope: Literal["agent", "run"]
    timeout_seconds: float | None
    fail_silent: bool
    source: Literal["config", "frontmatter"] = "frontmatter"


@dataclass(frozen=True, slots=True)
class HandlerDispatchPlan:
    """Full plan for one seam: ordered invocations + parallelism hint."""

    invocations: tuple[PreparedHandlerInvocation, ...]
    parallel: bool = False
    #: Handlers that could not be built (kwargs failed to resolve); reported and escalated like a failed run.
    unresolved: tuple[HandlerExecutionRecord, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.invocations or self.unresolved)


class HandlerDispatcher:
    """Execute :class:`HandlerDispatchPlan` with failure isolation + optional fan-out.

    Caller passes a resolved *plan* (classes already instantiated — that's the
    cheap step; the dispatcher owns only the execution phase and its
    cross-cutting policies). Returns the per-handler execution records; the first
    failed record drives ``fail_fast`` escalation.
    """

    async def dispatch(
        self,
        plan: HandlerDispatchPlan,
        *,
        fail_fast: bool,
    ) -> tuple[HandlerExecutionRecord, ...]:
        """Run every invocation in *plan*, return records, then maybe escalate.

        With ``fail_fast=True``, after every handler has been attempted, the first
        non-ok record is re-raised as :class:`AbtError` (``E_HANDLER_FAILED``).
        Returned records are always in *invocation order* (matches
        :func:`asyncio.gather`'s contract) so ``fail_fast`` escalation, artifact
        ordering, and user-facing lists are deterministic even in parallel mode.
        """
        if not plan or current_benchmark_active.get():
            return ()

        if plan.parallel and len(plan.invocations) > 1:
            records = await self._dispatch_parallel(plan.invocations)
        else:
            records = await self._dispatch_serial(plan.invocations)
        records = plan.unresolved + records

        _report_failures_to_stderr(records)

        if fail_fast:
            for rec in records:
                if not rec.ok:
                    msg = (
                        f"handler {rec.class_name} ({rec.event}) failed: "
                        f"{rec.error_message or rec.error_code or 'unknown error'}"
                    )
                    raise AbtError(msg, code="E_HANDLER_FAILED", hint=None)
        return records

    async def _dispatch_serial(
        self,
        invocations: tuple[PreparedHandlerInvocation, ...],
    ) -> tuple[HandlerExecutionRecord, ...]:
        out: list[HandlerExecutionRecord] = []
        for inv in invocations:
            out.append(await self._run_one(inv))
        return tuple(out)

    async def _dispatch_parallel(
        self,
        invocations: tuple[PreparedHandlerInvocation, ...],
    ) -> tuple[HandlerExecutionRecord, ...]:
        limit = cap_by_threads_budget(len(invocations))
        semaphore = asyncio.Semaphore(limit)

        async def _guarded(inv: PreparedHandlerInvocation) -> HandlerExecutionRecord:
            async with semaphore:
                return await self._run_one(inv)

        tasks = [asyncio.create_task(_guarded(inv)) for inv in invocations]
        results = await asyncio.gather(*tasks)
        return tuple(results)

    async def _run_one(self, inv: PreparedHandlerInvocation) -> HandlerExecutionRecord:
        started = time.monotonic()
        try:
            coro = self._invoke_run(inv.handler, inv.context)
            if inv.timeout_seconds is not None and inv.timeout_seconds > 0:
                await asyncio.wait_for(coro, timeout=inv.timeout_seconds)
            else:
                await coro
        except TimeoutError:
            elapsed_ms = _elapsed_ms(started)
            logger.warning(
                "handler %s timed out after %.2fs (event=%s, scope=%s)",
                inv.class_name,
                inv.timeout_seconds or 0.0,
                inv.event,
                inv.scope,
            )
            return HandlerExecutionRecord(
                class_name=inv.class_name,
                event=inv.event,
                scope=inv.scope,
                ok=False,
                elapsed_ms=elapsed_ms,
                error_code="E_HANDLER_FAILED",
                error_message=f"timeout after {inv.timeout_seconds}s",
                source=inv.source,
                fail_silent=inv.fail_silent,
            )
        except Exception as exc:
            elapsed_ms = _elapsed_ms(started)
            logger.warning(
                "handler %s raised %s (event=%s, scope=%s): %s",
                inv.class_name,
                type(exc).__name__,
                inv.event,
                inv.scope,
                exc,
            )
            return HandlerExecutionRecord(
                class_name=inv.class_name,
                event=inv.event,
                scope=inv.scope,
                ok=False,
                elapsed_ms=elapsed_ms,
                error_code="E_HANDLER_FAILED",
                error_message=str(exc).strip() or type(exc).__name__,
                source=inv.source,
                fail_silent=inv.fail_silent,
            )
        elapsed_ms = _elapsed_ms(started)
        # Debug-level so CLI stderr stays clean on the happy path, but the
        # per-run ``logs/abt.log`` (DEBUG handler) still captures a full trail
        # alongside the failure WARNINGs above.
        logger.debug(
            "handler %s ok in %.3fms (event=%s, scope=%s, source=%s)",
            inv.class_name,
            elapsed_ms,
            inv.event,
            inv.scope,
            inv.source,
        )
        return HandlerExecutionRecord(
            class_name=inv.class_name,
            event=inv.event,
            scope=inv.scope,
            ok=True,
            elapsed_ms=elapsed_ms,
            source=inv.source,
            fail_silent=inv.fail_silent,
        )

    @staticmethod
    async def _invoke_run(handler: Handler, context: dict[str, Any]) -> None:
        """Route to ``async def run`` directly, sync ``def run`` via ``to_thread``."""
        run = handler.run
        if inspect.iscoroutinefunction(run):
            await run(**context)
            return
        await asyncio.to_thread(run, **context)


def _elapsed_ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000.0, 3)


def _report_failures_to_stderr(records: tuple[HandlerExecutionRecord, ...]) -> None:
    """Print handler failures to stderr — always visible regardless of log level.

    Bypasses the logging system so failures surface even when console log
    level is ERROR (the default without ``--debug``).
    """
    failures = [r for r in records if not r.ok]
    if not failures:
        return
    for rec in failures:
        msg = rec.error_message or rec.error_code or "unknown error"
        sys.stderr.write(f"  HANDLER FAILED: {rec.class_name} ({rec.event}, {rec.scope}): {msg}\n")
