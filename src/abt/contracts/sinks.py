"""RunOutputSink protocol — abstract contract for live agent output during streaming.

Concrete implementations (NullRunOutputSink, ConsoleOutputSink, RichProgressSink,
FileOutputSink, TeeOutputSink) and the factory live in :mod:`abt.output.sink`.
"""

from __future__ import annotations

import contextvars
from typing import Any, Protocol, runtime_checkable

from abt.contracts.confirmation import ConfirmationRequest
from abt.contracts.types import RunResult


@runtime_checkable
class RunOutputSink(Protocol):
    """Receives supervisor markdown during ``astream``."""

    def append_supervisor_token(self, text: str) -> None:
        """Supervisor model text."""
        ...

    def append_progress_markdown(self, text: str) -> None:
        """Subagent / progress lines."""
        ...

    def append_markdown(self, text: str, **kwargs: Any) -> None:
        """Low-level forward (e.g. forced chunks=[] flush)."""
        ...

    def tick(self) -> None:
        """Called on every ``astream`` chunk."""
        ...

    def stop_stream(self, markdown_text: str | None = None) -> None:
        """End the live stream."""
        ...

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        """Mark *index* / *total* agent in the run chain as active (dependencies + head)."""
        ...

    def end_agent_span(
        self,
        name: str,
        *,
        elapsed_s: float | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        """Finish the span for *name* (timing + token totals from RunResult)."""
        ...

    def on_confirmation_request(self, req: ConfirmationRequest) -> None:
        """A tool call is awaiting human approval."""
        ...

    def on_confirmation_resolved(self, request_id: str, approved: bool) -> None:
        """A pending confirmation was resolved."""
        ...


@runtime_checkable
class NodeSuccessSink(Protocol):
    """The on-node-success choke point.

    Called once for every node execution that completes with ``ok=True`` — the head agent,
    every dependency, and every conditional branch — regardless of whether a
    *later* node in the same run subsequently fails (that is the whole point: firing must not
    depend on the final outcome of the run). Implementations dedup on ``RunResult.run_id``,
    never ``id(result)`` (see :attr:`RunResult.run_id`).

    Bound on :data:`current_node_success_sink` by the dispatch coordinator (``abt.commands``,
    which has the ``manifest``/profile/exposure-dispatch context this contract-layer module
    intentionally knows nothing about) before the run starts; read ambiently by
    :func:`abt.core.orchestrator.agent_run.run_agent_in_workspace` after every node completes.
    ``abt run`` never binds a sink (zero side effects by design); ``abt dispatch`` binds the
    real implementation in :mod:`abt.exposures.firing`.

    Returns the post-transformer ``RunResult`` when a transformer modified the text, withheld
    the exposures (``exposures_withheld``) or failed the result (``ok=False``), or ``None``
    when nothing changed. The caller
    (:func:`~abt.core.orchestrator.agent_run.run_agent_in_workspace`) propagates the
    transformed result into the workflow state so downstream exposure nodes see the
    post-transformer text — not the raw structured-output JSON that ``output_schema``
    agents produce.
    """

    async def __call__(self, result: RunResult) -> RunResult | None: ...


#: Ambient node-success sink for the current run. ``None`` = no-op (e.g. every ``abt run``,
#: which performs zero side effects by design). Bound once per dispatch invocation, never
#: re-bound per-node — unlike :data:`~abt.contracts.confirmation.current_confirmation_gate`,
#: which legitimately varies with the active tool call.
current_node_success_sink: contextvars.ContextVar[NodeSuccessSink | None] = contextvars.ContextVar(
    "abt_current_node_success_sink", default=None
)


@runtime_checkable
class AgentOwnTurnResolver(Protocol):
    """The per-agent input side.

    Given an agent name and its *inherited* text (the upstream/predecessor prompt the
    workflow executor would otherwise use as-is), returns that agent's OWN enriched turn —
    *inherited* with its own ``retrievers:`` enrichment appended — or ``None`` when the agent
    declares no ``retrievers:`` of its own (the caller then falls back to *inherited*
    unchanged). Prompts and sources are workflow nodes now, not an agent-own concern, so this
    resolver's only remaining job is retriever enrichment.

    Resolution is I/O (retriever calls) — implementations should memoize per (agent name,
    inherited text) for the lifetime of one dispatch, since the same dependency can appear
    more than once in a diamond. Bound on :data:`current_agent_own_turn` by the dispatch
    coordinator; ``abt run``'s dev-loop and any call site that never binds a resolver simply
    keeps today's inherited-prompt behavior.

    *upstream_outputs* maps each already-completed earlier-layer ``needs:`` dependency name
    to its output text (``structured`` serialized to JSON if present, else raw ``.text``) — passed
    through so the resolved agent's own ``retrievers: query_template:`` can reference
    ``{{ upstream('agent_name') }}``. Defaults to ``None``/``{}`` for every existing caller that
    doesn't pass it, so an unresolvable name is left as literal text, unchanged from before.
    """

    async def __call__(
        self, agent_name: str, inherited: str, upstream_outputs: dict[str, str] | None = None
    ) -> str | None: ...


#: Ambient own-turn resolver for the current run. ``None`` = no resolver bound — every
#: dependency falls back to the inherited head prompt (the default
#: behavior; also what a plain ``abt run`` gets when no coordinator wires one up).
current_agent_own_turn: contextvars.ContextVar[AgentOwnTurnResolver | None] = contextvars.ContextVar(
    "abt_current_agent_own_turn", default=None
)


__all__ = [
    "AgentOwnTurnResolver",
    "NodeSuccessSink",
    "RunOutputSink",
    "current_agent_own_turn",
    "current_node_success_sink",
]
