"""Core orchestration runtime — coordinates standalone orchestration components."""

from __future__ import annotations

from abt.checkpoint import get_backend
from abt.contracts.types import RunResult
from abt.core.handlers.runtime import dispatch_agent_lifecycle_handlers, resolve_fail_fast
from abt.core.orchestrator.agent_run import run_agent_in_workspace
from abt.core.orchestrator.coordinator import run_agent
from abt.core.orchestrator.handler_dispatch import dispatch_agent_handlers_if_configured
from abt.core.orchestrator.resume_builder import build_agent_for_resume
from abt.runtime import create_agent_from_config

__all__ = [
    "RunResult",
    "build_agent_for_resume",
    "create_agent_from_config",
    "dispatch_agent_handlers_if_configured",
    "dispatch_agent_lifecycle_handlers",
    "get_backend",
    "resolve_fail_fast",
    "run_agent",
    "run_agent_in_workspace",
]
