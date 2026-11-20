"""Unified run identity — one correlation id per CLI/SDK invocation."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import structlog

from abt.infra.io.path_sanitize import safe_path_segment

_run_id_var: ContextVar[str | None] = ContextVar("abt_run_id", default=None)

# Distinct from `_run_id_var`: a per-agent run (e.g. a subagent's own turn)
# rebinds `_run_id_var` via `run_id_context_scope` for artifact/log naming,
# but background-task scoping needs a stable id for the *whole* invocation
# that survives those inner rebinds — this var is set once at the top and
# never touched again until the invocation ends.
_invocation_id_var: ContextVar[str | None] = ContextVar("abt_invocation_id", default=None)


def format_run_id(*, kind: str, subject: str) -> str:
    """Build a meaningful, filesystem-safe run id: ``{kind}_{subject}_{8hex}``.

    Examples::

        run_model-leaf_a1b2c3d4
        dispatch_wire_smoke_inline_no_src_7f3a9c2e
    """
    kind_part = safe_path_segment(kind.strip() or "run")
    subject_part = safe_path_segment(subject.strip() or "unknown")
    short = uuid.uuid4().hex[:8]
    return f"{kind_part}_{subject_part}_{short}"


def agent_workspace_run_id(*, invocation_run_id: str, agent_name: str, turn_index: int = 0) -> str:
    """Derive a per-agent workspace id from the invocation run id.

    Single-turn runs reuse the invocation id. Multi-turn workflows append
    ``_t{N}_{agent}`` so artifact directories stay unique while sharing a
    grep-friendly prefix.
    """
    if turn_index <= 0:
        return invocation_run_id
    agent_part = safe_path_segment(agent_name.strip() or "agent")
    return f"{invocation_run_id}_t{turn_index}_{agent_part}"


def get_run_id() -> str | None:
    """Return the active invocation run id for this context, if bound."""
    return _run_id_var.get()


def correlation_run_id(*, workspace_run_id: str = "", fallback: str = "") -> str:
    """Resolve the telemetry run id: invocation context beats workspace path ids."""
    return get_run_id() or workspace_run_id or fallback


@contextmanager
def run_id_context_scope(run_id: str) -> Iterator[str]:
    """Bind *run_id* to structlog contextvars and a :class:`ContextVar`."""
    token = _run_id_var.set(run_id)
    try:
        with structlog.contextvars.bound_contextvars(run_id=run_id):
            yield run_id
    finally:
        _run_id_var.reset(token)


def get_invocation_id() -> str | None:
    """Return the id of the enclosing top-level invocation, if bound.

    Stays whatever :func:`bind_invocation_id_scope` set at the top, through
    any nested `run_id_context_scope` calls made after it.
    """
    return _invocation_id_var.get()


@contextmanager
def bind_invocation_id_scope(invocation_id: str) -> Iterator[str]:
    """Bind *invocation_id* for the lifetime of one top-level invocation.

    Call once per `AbtRunner.ainvoke()` (or equivalent entry point); nested
    `run_id_context_scope` calls made while this is active do not affect it.
    """
    token = _invocation_id_var.set(invocation_id)
    try:
        yield invocation_id
    finally:
        _invocation_id_var.reset(token)


__all__ = [
    "agent_workspace_run_id",
    "bind_invocation_id_scope",
    "correlation_run_id",
    "format_run_id",
    "get_invocation_id",
    "get_run_id",
    "run_id_context_scope",
]
