"""Models for the watch subsystem."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from abt.sources.registry import format_thread_key

_VAR_PATTERN = re.compile(r"\{\{\s*event\.([\w.]+)\s*\}\}")

#: Default ``--cooldown`` for `abt watch run`/`abt watch produce` — shared with
#: ``abt doctor``'s dispatch-timeout check so the two never drift apart.
DEFAULT_COOLDOWN_SECONDS: float = 30.0

#: ``DispatchRequest.kind`` values. ``dispatch`` runs ``selector`` as ``abt dispatch`` does; ``agent`` runs one
#: ``access: public`` agent for the invoke API and reports to the run store.
KIND_DISPATCH = "dispatch"
KIND_AGENT = "agent"
#: Wire kind of an agent request that carries vars. Not ``KIND_AGENT``: a worker that predates vars would accept
#: that, drop the vars and answer on the agent's defaults; an unknown kind is rejected as malformed instead.
KIND_AGENT_VARS = "agent_vars"
#: Every wire ``kind`` that is an invoke-API run (the in-memory request is always ``KIND_AGENT``).
AGENT_WIRE_KINDS = frozenset({KIND_AGENT, KIND_AGENT_VARS})


def _resolve_dotted(obj: dict[str, Any], path: str) -> str:
    """Resolve a dotted path like ``raw.payload.key`` against a nested dict."""
    parts = path.split(".")
    cur: Any = obj
    for part in parts:
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return ""
        if cur is None:
            return ""
    return str(cur) if cur is not None else ""


@dataclass(frozen=True)
class TriggerEvent:
    """Unified event emitted by any EventSource.

    ``scope_id``/``thread_id`` are source-agnostic on purpose: every source
    maps its own vocabulary onto them (Slack: channel / thread_ts; GitHub:
    repo / PR-or-issue number) so the dispatcher's dedup key and the
    ``{{ event.* }}`` vars template stay identical across source types.

    ``event_id`` is the per-occurrence identity — distinct from ``thread_id``,
    which is the thread's identity and deliberately repeats across every
    message in it. The dedup key needs both: ``thread_id`` alone collapses
    every reply in a thread into one key (the bug this field exists to fix —
    see the "Slack trigger dedup key" issue), while ``event_id`` alone would
    lose the "cooldown across redelivery of the very same event" behavior the
    cooldown was designed for. ``None`` is the default: a source that does not set it
    dedups on ``thread_id`` alone, so every reply in a thread shares one key. Each built-in source
    sets it to its most precise, redelivery-stable identity: the message's own
    ``ts`` (Slack), the reaction's ``event_ts`` (Slack), the GitHub event's own
    ``id``, ``f"{watch_index}:{matched_at}"`` (Jira), or the fire time (Cron).
    """

    source_type: str
    event_type: str
    scope_id: str | None = None
    thread_id: str | None = None
    user_id: str | None = None
    text: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0
    event_id: str | None = None

    def resolve_vars(self, vars_template: dict[str, str]) -> dict[str, str]:
        """Resolve ``{{ event.field }}`` references in the trigger vars mapping.

        Supports dotted paths for nested raw fields, e.g. ``{{ event.raw.issue.key }}``.
        """
        flat: dict[str, str] = {
            "scope_id": self.scope_id or "",
            "thread_id": self.thread_id or "",
            "user_id": self.user_id or "",
            "text": self.text or "",
            "source_type": self.source_type,
            "event_type": self.event_type,
            "timestamp": str(self.timestamp),
            "event_id": self.event_id or "",
        }
        full = {"raw": self.raw, **flat}

        def _sub(m: re.Match[str]) -> str:
            path = m.group(1)
            if path in flat:
                return flat[path]
            return _resolve_dotted(full, path)

        resolved: dict[str, str] = {}
        for var_name, template in vars_template.items():
            resolved[var_name] = _VAR_PATTERN.sub(_sub, template)
        return resolved


def event_thread_key(event: dict[str, Any]) -> str | None:
    """Return the checkpoint thread-id for a trigger event, or ``None`` if it has no thread.

    Third consumer of the source-agnostic ``scope_id``/``thread_id`` contract
    above, after the dedup key and ``{{ event.* }}`` vars. Deliberately excludes
    ``event_id``, which the dedup key needs and this must not have: every event
    in one conversation has to resolve to the *same* checkpoint thread. For Slack
    the result is byte-identical to what ``slack_thread_key`` derives on the
    source plane (``slack:{channel}:{thread_ts}``).

    ``None`` when the event names no conversation to resume — a cron tick has a
    scope but no thread — which is the caller's signal to stay ephemeral rather
    than let a persistent backend raise ``CheckpointConfigError``.
    """
    source_type = str(event.get("source_type") or "").strip()
    scope_id = str(event.get("scope_id") or "").strip()
    thread_id = str(event.get("thread_id") or "").strip()
    if not source_type or not scope_id or not thread_id:
        return None
    return format_thread_key(source_type, scope_id, thread_id)


@dataclass(frozen=True)
class TriggerConfig:
    """Parsed ``triggers/*.yaml`` resource, bound to one entrypoint workflow for the watch loop."""

    name: str = ""
    type: str = ""
    credentials: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    filter: dict[str, Any] = field(default_factory=dict)
    vars: dict[str, str] = field(default_factory=dict)
    #: Dormant by default — standalone ``triggers/*.yaml`` are net-new artifacts,
    #: so ``watch produce``/``watch run --all`` skip ``enabled: false`` until hand-armed.
    enabled: bool = False


@dataclass(frozen=True)
class DispatchRequest:
    """Self-contained, normalized job: everything ``abt dispatch`` needs, nothing more.

    Built once at the trigger plane (vars already resolved, dedup key already
    computed) so the execution plane — the in-process ``LocalExecutor`` for
    standalone/worker, or a queue for distributed mode — never needs trigger
    config, credentials, or a compiled manifest. This is the choke point
    between "a trigger fired" and "an agent runs": everything upstream
    (sources, filters, credentials, vars templates) is trigger-plane concern;
    everything downstream only ever sees this.
    """

    #: The entrypoint agent name (``abt dispatch -s <selector>`` —: a name
    #: runs its full closure). Never a workflow name.
    selector: str
    vars: dict[str, str] = field(default_factory=dict)
    dedup_key: str = ""
    event: dict[str, Any] = field(default_factory=dict)
    # Receipt-side metadata (queue ack-mode bookkeeping) — never part of the wire
    # format, so `to_wire()`/`from_wire()` round-tripping through the queue never
    # touches these; only WorkerRunner sets them, from the queue read itself.
    entry_id: str | None = None
    delivery_count: int = 1
    #: Local-only completion hook (e.g. clears a Slack progress indicator once the
    #: workflow finishes, success or failure). Same "never part of the wire format"
    #: reasoning as entry_id/delivery_count above — a callback can't survive a trip
    #: through the queue. A request that crossed it carries ``progress`` instead, and
    #: ``WorkerRunner`` rebuilds this hook from that data.
    on_complete: Callable[[], Awaitable[None]] | None = field(default=None, compare=False)
    #: Plain-data description of a progress indicator the trigger plane started, so the
    #: process that runs the workflow can clear it (see ``SlackBoltEventSource.progress_wire``).
    #: Never a secret: credentials travel as a namespace name only.
    progress: dict[str, Any] | None = None
    #: ``KIND_AGENT`` requests carry the invoke API's run: ``selector`` is the agent name, ``run_id`` keys the
    #: run store, ``input_text`` is the caller's prompt and ``vars`` are its template variables.
    kind: str = KIND_DISPATCH
    run_id: str | None = None
    input_text: str | None = None

    def to_wire(self) -> dict[str, Any]:
        """JSON-safe representation for a queue. ``v`` allows the wire shape to evolve."""
        if self.kind == KIND_AGENT:
            # No ``selector`` on purpose: a worker predating this kind rejects the request as malformed
            # instead of running the agent name as a workflow.
            agent_wire: dict[str, Any] = {
                "v": 1,
                "kind": KIND_AGENT_VARS if self.vars else KIND_AGENT,
                "agent": self.selector,
                "run_id": self.run_id,
                "input": self.input_text,
            }
            if self.vars:
                agent_wire["vars"] = self.vars
            return agent_wire
        wire: dict[str, Any] = {
            "v": 1,
            "selector": self.selector,
            "vars": self.vars,
            "dedup_key": self.dedup_key,
            "event": self.event,
        }
        if self.progress:
            wire["progress"] = self.progress
        return wire

    @classmethod
    def from_wire(
        cls, data: dict[str, Any], *, entry_id: str | None = None, delivery_count: int = 1
    ) -> DispatchRequest:
        """Inverse of :meth:`to_wire`. Unknown keys are ignored.

        A missing/empty/non-string ``selector`` raises a typed, loud
        ``E_DISPATCH_REQUEST_INVALID`` rather than silently building a request
        that would mis-dispatch (or dispatch nothing) downstream.
        """
        from abt.exceptions import AbtError

        kind = data.get("kind", KIND_DISPATCH)
        if kind in AGENT_WIRE_KINDS:
            return cls._agent_from_wire(data, entry_id=entry_id, delivery_count=delivery_count)
        if kind != KIND_DISPATCH:
            raise AbtError(
                f"Malformed DispatchRequest: unknown kind {kind!r}",
                code="E_DISPATCH_REQUEST_INVALID",
            )
        selector = data.get("selector")
        if not isinstance(selector, str) or not selector.strip():
            raise AbtError(
                f"Malformed DispatchRequest: 'selector' is missing/empty (got {selector!r})",
                code="E_DISPATCH_REQUEST_INVALID",
            )
        progress = data.get("progress")
        return cls(
            selector=selector,
            vars=dict(data.get("vars") or {}),
            dedup_key=str(data.get("dedup_key", "")),
            event=dict(data.get("event") or {}),
            entry_id=entry_id,
            delivery_count=delivery_count,
            # A cosmetic field must never make a real job undeliverable, so a malformed
            # value is dropped rather than raised on.
            progress=progress if isinstance(progress, dict) else None,
        )

    @classmethod
    def _agent_from_wire(cls, data: dict[str, Any], *, entry_id: str | None, delivery_count: int) -> DispatchRequest:
        from abt.exceptions import AbtError

        agent, run_id, input_text = data.get("agent"), data.get("run_id"), data.get("input")
        if not (isinstance(agent, str) and agent and isinstance(run_id, str) and run_id):
            raise AbtError(
                f"Malformed DispatchRequest: agent request needs 'agent' and 'run_id' (got {agent!r}, {run_id!r})",
                code="E_DISPATCH_REQUEST_INVALID",
            )
        agent_vars = data.get("vars", {})
        # Not dropped like a cosmetic field: running the agent without the caller's vars answers a different question.
        if not isinstance(agent_vars, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in agent_vars.items()
        ):
            raise AbtError(
                "Malformed DispatchRequest: agent request 'vars' must map strings to strings",
                code="E_DISPATCH_REQUEST_INVALID",
            )
        return cls(
            selector=agent,
            # The run id doubles as the dedup key so ``acks_late`` redelivery reuses the completed-marker skip.
            dedup_key=run_id,
            entry_id=entry_id,
            delivery_count=delivery_count,
            kind=KIND_AGENT,
            run_id=run_id,
            input_text=input_text if isinstance(input_text, str) else "",
            vars=dict(agent_vars),
        )
