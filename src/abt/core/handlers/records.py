"""Dataclasses describing handler execution outcomes (for ``run_results.json``)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = ["HandlerExecutionRecord"]


@dataclass(frozen=True, slots=True)
class HandlerExecutionRecord:
    """One handler execution outcome, captured in ``run_results.json``.

    Runtime-only (never serialized as part of the compile manifest). The
    dispatcher produces one record per handler invocation; records are attached to
    :class:`abt.contracts.types.RunResult.handlers` and redacted through C9's
    :func:`abt.infra.redaction.redact_payload` when written to disk.
    """

    class_name: str
    #: ``on_success`` / ``on_failure`` / ``on_start`` / ``on_end``.
    event: Literal["on_success", "on_failure", "on_start", "on_end"]
    #: ``agent`` / ``run``.
    scope: Literal["agent", "run"]
    ok: bool
    elapsed_ms: float
    #: Non-empty only when ``ok`` is ``False``; stable ``E_HANDLER_*`` code.
    error_code: str = ""
    #: Human-readable error message (redacted by the JSON writer).
    error_message: str = ""
    #: ``config`` / ``frontmatter`` — for audit trails and the docs Handlers tab.
    source: Literal["config", "frontmatter"] = "frontmatter"
    #: Mirror of the class-level :attr:`abt.sdk.Handler.fail_silent`. The artifact
    #: writer strips this field; it only exists so the caller (orchestrator /
    #: workflow runner) can honor per-handler "always-escalate" intent without
    #: having to re-introspect the runtime registry.
    fail_silent: bool = True
