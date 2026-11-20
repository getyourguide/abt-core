"""Stateless orchestration primitives — reusable building blocks for any run context.

This package is a *library*, not an application driver.  Each component is
independent and can be composed by any caller (single-agent run, workflow
dispatch, resume, webhook callback):

- :class:`StreamProcessor`     — executes the LangGraph agent stream, handles
                                 interrupts, retries, and deadline enforcement.
- :class:`ArtifactWriter`      — consolidates message history and conversation artifacts.
- :func:`prepare_workspace`     — prepares per-run workspace I/O and scratch dirs.
- ``policies``                 — timeout, retry, and token-budget guards.

For the stateful application drivers that *assemble* these primitives, see the
sibling ``abt.core.orchestrator`` package (coordinator, head_execution, workflow_executor, etc.).
"""

from __future__ import annotations

from abt.core.components.artifact_writer import ArtifactWriter
from abt.core.components.policies import (
    LlmStreamRetryPolicy,
    StreamExecutionPolicies,
    TokenBudgetPolicy,
    default_retryable_llm_stream_exception,
)
from abt.core.components.run_logger import RunLogger
from abt.core.components.stream_processor import StreamProcessor, StreamRunOutcome, run_agent_stream
from abt.core.components.types import RunResult
from abt.core.components.workspace_manager import PreparedWorkspace, prepare_workspace

__all__ = [
    "ArtifactWriter",
    "LlmStreamRetryPolicy",
    "PreparedWorkspace",
    "RunLogger",
    "RunResult",
    "StreamExecutionPolicies",
    "StreamProcessor",
    "StreamRunOutcome",
    "TokenBudgetPolicy",
    "default_retryable_llm_stream_exception",
    "prepare_workspace",
    "run_agent_stream",
]
