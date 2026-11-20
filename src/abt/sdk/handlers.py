"""Public SDK: :class:`Handler` base class and :class:`HandlerContext` typed payload.

Handlers are Airflow-operator-inspired Python classes that fire on agent /
workflow success or failure. Users place modules under ``paths.handlers``
(default ``handlers/``) and reference the class by name in agent / workflow
frontmatter::

    # agents/reviewer.md
    ---
    name: reviewer
    description: reviews outputs
    on_success:
      - AuditLogHandler
      - DatadogHandler:
          metric: abt.run.duration_ms
          tags: ["env:prod"]
    on_failure:
      - PagerDutyHandler: {severity: "page"}
    ---

The class signature mirrors Airflow operators: declare configuration in
``__init__``, implement ``run`` (sync or async). The dispatcher calls
``run(**context)`` with a :class:`HandlerContext`-shaped dict.

Design choices — see
``docs/build/handlers.md`` for the full rationale and the comparison with
Airflow / Prefect / Dagster / dbt lifecycle primitives.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar, Literal, NotRequired, TypedDict

if TYPE_CHECKING:
    from abt.core.handlers.api import HandlerApi


__all__ = [
    "Handler",
    "HandlerContext",
]


class HandlerContext(TypedDict):
    """Typed payload passed to :meth:`Handler.run` as ``**context``.

    Handler authors may type-annotate their ``run`` signature with this
    ``TypedDict`` for IDE autocomplete / mypy coverage::

        from abt.sdk import Handler, HandlerContext

        class AuditHandler(Handler):
            def run(self, **context: HandlerContext) -> None:
                name = context["agent_name"]
                context["abt"].log.info("audit for %s", name)

    New fields land as :data:`typing.NotRequired` (additive, never breaking).
    """

    # --- always present -----------------------------------------------------
    event: Literal["on_success", "on_failure", "on_start", "on_end"]
    scope: Literal["agent", "workflow", "run"]
    run_id: str
    status: Literal["ok", "failed", "timeout", "paused"]
    #: Typed side-surface for handlers (logging, redaction, manifest read-only).
    abt: HandlerApi

    # --- scope-dependent ----------------------------------------------------
    agent_name: NotRequired[str]
    workflow_name: NotRequired[str]
    project_name: NotRequired[str]
    #: Path to the ``target/run_results/<run_id>/`` directory for this invocation.
    #: Handlers can read artifacts (``run_results.json``, ``dag_summary.json``) or
    #: write side-effect files here.
    run_results_dir: NotRequired[str]
    #: Source thread keys resolved from the workflow's sources (e.g.
    #: ``["slack:C0MOCK00002:1234567890.123456"]``).
    source_thread_keys: NotRequired[list[str]]
    #: Final text the agent / workflow produced (on success only).
    text: NotRequired[str]
    #: Pre-validated structured payload from ``output_schema`` (verbatim from
    #: :class:`abt.contracts.types.RunResult.structured`; locked down so the same
    #: handler call is reproducible under ``abt run --manifest``).
    structured: NotRequired[dict[str, Any] | None]
    #: Input + output token counts (aggregated across dependencies for
    #: ``scope=agent``; aggregated across every agent turn for
    #: ``scope=workflow``/``scope=run``).
    token_usage: NotRequired[dict[str, int]]
    #: ``{"code": "E_*", "message": str}`` — populated only on ``on_failure``.
    error: NotRequired[dict[str, str]]
    elapsed_seconds: NotRequired[float]
    #: Present only for ``scope="run"`` handlers — original CLI ``argv`` that
    #: triggered the invocation. Already redacted by
    #: :func:`abt.infra.redaction.redact_sensitive_text`.
    cli_args: NotRequired[list[str]]
    #: Present only for ``scope="run"`` handlers — the active target profile name
    #: (``"dev"`` / ``"prod"`` / …), or an empty string when none is active.
    target_profile: NotRequired[str]


class Handler:
    """Base class for user-defined handlers under ``paths.handlers``.

    Subclass, declare configuration in ``__init__``, and implement
    :meth:`run` (sync or async — the dispatcher auto-detects via
    :func:`inspect.iscoroutinefunction`)::

        from abt.sdk import Handler

        class DatadogHandler(Handler):
            timeout_seconds = 5.0

            def __init__(self, *, metric: str, tags: list[str] | None = None) -> None:
                self.metric = metric
                self.tags = tags or []

            def run(self, **context) -> None:
                # ship metric ...
                context["abt"].log.info("shipped %s", self.metric)

    Failure isolation: by default a raising handler never fails the parent run —
    it records :data:`E_HANDLER_FAILED` in ``run_results.json`` and keeps going.
    Opt-in strict mode with ``abt run --fail-on-handler-error`` (or
    ``ABT_HANDLERS_FAIL_FAST=1``).

    :class:`ClassVar` knobs:

    - :attr:`timeout_seconds` (default ``30.0``) — per-handler timeout enforced
      via :func:`asyncio.wait_for`. Override at class or use-site level.
    - :attr:`fail_silent` (default ``True``) — when ``False``, a raising handler
      always maps to :data:`E_HANDLER_FAILED` regardless of the CLI fail-fast
      switch. Use for handlers whose failure is always a project-level error.
    """

    #: Per-handler timeout in seconds. ``None`` disables the timeout.
    timeout_seconds: ClassVar[float | None] = 30.0
    #: When ``False`` a raising handler always fails the parent run.
    fail_silent: ClassVar[bool] = True

    def run(self, **context: Any) -> None:
        """Execute the handler side effect. Override in subclasses.

        Implementations may be ``def run`` (sync — dispatched via
        :func:`asyncio.to_thread`) or ``async def run`` (awaited directly).
        The ``context`` dict conforms to :class:`HandlerContext`; type-annotate
        ``**context: HandlerContext`` for IDE support.
        """
        raise NotImplementedError("Handler subclasses must implement run(**context).")
