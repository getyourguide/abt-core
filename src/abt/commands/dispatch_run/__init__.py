"""Execute a compiled workflow (``abt dispatch``).

Approval HITL flow:
1. Resume phase runs first: polls pending approvals for the checkpoint thread_id and
   resumes the LangGraph graph via ``Command(resume=ConfirmationDecision(...))``.
2. If the resume phase produced a PAUSED outcome (new interrupts emitted), the
   run exits 0 with ``WorkflowOutcome.PAUSED``.
3. Otherwise, the normal new-work path runs.
"""

from __future__ import annotations

from abt.commands.dispatch_run.coordinator import run_manifest_workflow
from abt.commands.dispatch_run.types import WorkflowOutcome

__all__ = [
    "WorkflowOutcome",
    "run_manifest_workflow",
]
