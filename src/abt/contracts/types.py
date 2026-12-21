"""Core runtime value types (no abt.* imports)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

LoopDetectionLevel = Literal["warn", "critical"]


@dataclass(frozen=True, slots=True)
class DoctorAgent:
    """One agent under ``abt doctor``, as handed to a selection-aware plugin rule.

    Deliberately excludes the rendered prompt: it can embed fetched context, which a
    third-party rule has no business reading.
    """

    name: str
    #: Relative to the project root.
    source_path: Path
    #: Authored Markdown body before template expansion; empty for ``.py`` agents.
    body: str = ""


@dataclass(frozen=True, slots=True)
class LoopDetectionEvent:
    """One loop-detection detector firing recorded for run telemetry."""

    detector: str
    level: LoopDetectionLevel
    tool: str = ""


@dataclass(frozen=True, slots=True)
class FrozenRunGuardrailSummary:
    """Immutable guardrail snapshot attached to :class:`RunResult`."""

    model_calls: int = 0
    thread_chars_peak: int = 0
    middleware_warning: str = ""
    loop_events: tuple[LoopDetectionEvent, ...] = ()
    tools_used_count: int = 0


@dataclass
class RunGuardrailSummary:
    """Mutable guardrail telemetry accumulated during a run.

    Populated by middleware and the stream layer; frozen via :meth:`freeze` into
    :class:`FrozenRunGuardrailSummary` for :class:`RunResult` and ``run_results.json``
    at run end.
    """

    model_calls: int = 0
    thread_chars_peak: int = 0
    middleware_warning: str = ""
    loop_events: list[LoopDetectionEvent] = field(default_factory=list)
    tools_used_count: int = 0

    def record_loop_event(self, *, detector: str, level: LoopDetectionLevel, tool: str = "") -> None:
        self.loop_events.append(LoopDetectionEvent(detector=detector, level=level, tool=tool))

    def is_empty(self) -> bool:
        """True when no guardrail telemetry was collected.

        ``tools_used_count`` is a derived metric set at finalization and is
        intentionally excluded — it should not cause a guardrails block to be
        emitted when no middleware actually fired.
        """
        return (
            self.model_calls == 0
            and self.thread_chars_peak == 0
            and not self.middleware_warning
            and not self.loop_events
        )

    def freeze(self) -> FrozenRunGuardrailSummary:
        """Return an immutable snapshot suitable for attaching to :class:`RunResult`."""
        return FrozenRunGuardrailSummary(
            model_calls=self.model_calls,
            thread_chars_peak=self.thread_chars_peak,
            middleware_warning=self.middleware_warning,
            loop_events=tuple(self.loop_events),
            tools_used_count=self.tools_used_count,
        )


@dataclass(frozen=True, slots=True)
class RunStop:
    """Why a runtime guard ended a run early.

    Lives beside ``RunResult.text`` instead of inside it: ``text`` only ever holds what the
    model wrote, so a guard's own diagnostics can never be mistaken for a finding downstream.
    """

    #: Same vocabulary as ``RunResult.warning`` (``loop_detected``, ``budget_exhausted``, ...).
    kind: str
    #: The detector or limit that fired (e.g. ``same_tool_repeat``); empty when the kind says it all.
    detector: str = ""
    #: Operator-facing diagnostic. Never shown to the model or relayed to other agents.
    reason: str = ""


@dataclass(frozen=True, slots=True)
class RunResult:
    """Core runtime value type for orchestration outputs."""

    ok: bool
    text: str = ""
    footnote: str = ""
    error: str = ""
    warning: str = ""
    tools_used: tuple[str, ...] = ()
    skills_used: tuple[str, ...] = ()
    #: Deep Agents ``task`` delegations (subagent names) this run itself made — distinct
    #: from ``tools_used``. See :attr:`total_agents_used` for the dep-chain rollup.
    agents_used: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    #: Populated when ``output_schema`` validated successfully (parsed JSON value).
    structured: Any | None = None
    #: Successful sequential upstream runs for this agent (recursive tree).
    dep_results: tuple[RunResult, ...] = ()
    #: Agent that produced this node (set by orchestration; empty for hand-built results).
    agent_name: str = ""
    #: Stable identity of THIS execution (set by orchestration from the same value used to
    #: build ``workspace_run_id``). Distinct field from ``workspace_run_id`` on purpose: this is
    #: the dedup key for on-node-success exposure firing (never ``id(self)`` — this dataclass is
    #: routinely rebuilt via ``dataclasses.replace()``, which would mint a new object identity for
    #: the same logical execution). See ``abt.exposures.firing``.
    run_id: str = ""
    #: Per-run subdirectory under ``target/run_results/`` (set by orchestration).
    workspace_run_id: str = ""
    #: Wall time for this agent's run only (seconds, ``time.monotonic()`` delta), not including
    #: calendar latency across parallel upstream layers.
    elapsed_seconds: float = 0.0
    #: Lifecycle handler execution records (typed as Any to avoid abt.core dependency;
    #: actual type is ``tuple[HandlerExecutionRecord, ...]`` from ``abt.core.handlers.records``).
    handler_records: tuple[Any, ...] = field(default_factory=tuple)
    #: Immutable guardrail telemetry snapshot. ``None`` when not collected.
    guardrails: FrozenRunGuardrailSummary | None = None
    #: This node's own tools/subagents, kept when ``tools_used``/``agents_used`` get the upstream
    #: chain rolled in (:func:`abt.core.components.workspace_phase.attach_dep_chain_context`).
    own_tools_used: tuple[str, ...] = ()
    own_agents_used: tuple[str, ...] = ()
    #: Set when a runtime guard ended the run early; ``text`` is then the model's partial answer
    #: (possibly empty), never the guard's own message. Last so positional construction keeps working.
    stop: RunStop | None = None
    #: Why this node's exposures must not fire (a transformer skipped on its output).
    #: Leaves ``ok`` untouched: the run itself succeeded; only what it would post is withheld.
    exposures_withheld: str = ""

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + sum(d.total_input_tokens for d in self.dep_results)

    @property
    def total_output_tokens(self) -> int:
        return self.output_tokens + sum(d.total_output_tokens for d in self.dep_results)

    @property
    def total_tools_used(self) -> tuple[str, ...]:
        """Every dep's (recursive) plus own ``tools_used``, deduped, chronological order.

        Deps run before this node, so they come first — matches the order a reader
        of the footnote would expect to see things happen in.
        """
        seen: dict[str, None] = {}
        for d in self.dep_results:
            seen.update(dict.fromkeys(d.total_tools_used))
        seen.update(dict.fromkeys(self.tools_used))
        return tuple(seen)

    @property
    def total_skills_used(self) -> tuple[str, ...]:
        """Every dep's (recursive) plus own ``skills_used``, deduped, chronological order."""
        seen: dict[str, None] = {}
        for d in self.dep_results:
            seen.update(dict.fromkeys(d.total_skills_used))
        seen.update(dict.fromkeys(self.skills_used))
        return tuple(seen)

    @property
    def total_agents_used(self) -> tuple[str, ...]:
        """Every dep's (recursive) plus own ``agents_used``, deduped, chronological order."""
        seen: dict[str, None] = {}
        for d in self.dep_results:
            seen.update(dict.fromkeys(d.total_agents_used))
        seen.update(dict.fromkeys(self.agents_used))
        return tuple(seen)


__all__ = [
    "FrozenRunGuardrailSummary",
    "LoopDetectionEvent",
    "LoopDetectionLevel",
    "RunGuardrailSummary",
    "RunResult",
]
