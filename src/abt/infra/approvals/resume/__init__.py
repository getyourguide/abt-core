"""Resume phase — the pull-on-dispatch choreography for pending approvals.

This package contains the *only* place in ``abt-core`` that invokes
``Command(resume=...)``.  It is called at the top of
:mod:`abt.commands.dispatch_run` on every dispatch and executes a strict
seven-step contract:

1. Acquire thread lease — a second concurrent dispatch gets
   :class:`ResumeOutcome.SKIPPED_LEASE_BUSY`.
2. List pending approvals for ``thread_id``.
3. For each pending row (see
   :mod:`abt.infra.approvals.resume.orchestrator`):
   a. Re-resolve config and verify ``config_hash`` — drift expires the row
      (:mod:`abt.infra.approvals.resume.drift`).
   b. Check timeout — materialise a denial if the row is too old
      (:mod:`abt.infra.approvals.resume.drift`).
   c. Call ``adapter.poll()`` for a human decision.
   d. ``aget_state`` to verify a *live* interrupt before CAS (orphan path,
      :mod:`abt.infra.approvals.resume.finalize`).
   e. Atomic CAS ``pending → resolved`` (:mod:`abt.infra.approvals.resume.finalize`).
   f. ``Command(resume=ConfirmationDecision(...))`` resumes the LangGraph graph.
4. Release the lease in ``finally``.

The split is intentionally *agnostic* — nothing in the resume phase knows
about specific adapters, checkpoint backends, or agent frameworks.  The
three submodules are choke points with clear responsibilities:

* :mod:`~abt.infra.approvals.resume.orchestrator` — lease, pending-row loop,
  result aggregation, public surface.
* :mod:`~abt.infra.approvals.resume.drift` — config-hash drift and
  per-tool timeout lookup.
* :mod:`~abt.infra.approvals.resume.finalize` — live-interrupt verification,
  CAS, hooks, ``mark_resolved``, ``Command(resume=...)`` replay.
"""

from __future__ import annotations

from abt.infra.approvals.resume.orchestrator import (
    ResumeOutcome,
    ResumePhaseResult,
    run_resume_phase,
)

__all__ = [
    "ResumeOutcome",
    "ResumePhaseResult",
    "run_resume_phase",
]
