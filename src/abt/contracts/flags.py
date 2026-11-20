"""Project and invocation flag types (no ``abt.*`` imports)."""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import Any, Literal

FlagValueType = Literal["bool", "optional_bool", "int", "float", "str", "path"]

_invocation_flags_var: contextvars.ContextVar[InvocationFlags | None] = contextvars.ContextVar(
    "abt_invocation_flags",
    default=None,
)


@dataclass(frozen=True, slots=True)
class FlagSpec:
    """Metadata for one registered project/invocation flag."""

    name: str
    type: FlagValueType
    default: Any
    env_var: str | None = None
    cli_flag: str | None = None
    cli_kwarg: str | None = None
    commands: frozenset[str] = frozenset()
    project_only: bool = False


@dataclass(frozen=True, slots=True)
class ProjectFlags:
    """Raw ``flags:`` values from ``abt.yaml`` (``None`` = unset / inherit)."""

    stateless: bool | None = None
    artifact_dir: str | None = None
    lazy_context: bool | None = None
    partial_parse: bool | None = None
    fail_fast: bool | None = None
    strict_tools: bool | None = None
    sanitize_mcp_schemas: bool | None = None
    offload_binary_content: bool | None = None
    live_compile: bool | None = None
    debug: bool | None = None


@dataclass(frozen=True, slots=True)
class InvocationFlags:
    """Fully resolved flags for one command invocation."""

    command: str
    stateless: bool = False
    artifact_dir: str | None = None
    lazy_context: bool = False
    partial_parse: bool = True
    fail_fast: bool = False
    strict_tools: bool = False
    sanitize_mcp_schemas: bool = True
    offload_binary_content: bool = False
    live_compile: bool = False
    debug: bool = False
    #: Explicit CLI overrides preserved for tri-state lazy (``None`` = inherit at use site).
    lazy_context_cli: bool | None = field(default=None, repr=False)


def get_invocation_flags() -> InvocationFlags | None:
    """Return active invocation flags for the current context, if any."""
    return _invocation_flags_var.get()


def activate_invocation_flags(flags: InvocationFlags) -> contextvars.Token[InvocationFlags | None]:
    return _invocation_flags_var.set(flags)


def reset_invocation_flags(token: contextvars.Token[InvocationFlags | None]) -> None:
    _invocation_flags_var.reset(token)


__all__ = [
    "FlagSpec",
    "FlagValueType",
    "InvocationFlags",
    "ProjectFlags",
    "activate_invocation_flags",
    "get_invocation_flags",
    "reset_invocation_flags",
]
