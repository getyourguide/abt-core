"""Serialisable Pydantic models for the handler subsystem (no abt.* imports).

Canonical home for :class:`HandlerUseSiteRef`, :class:`HandlerResource`, and
:class:`ProjectHandlersConfig`.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = [
    "AgentHandlerDefaults",
    "HandlerInitParam",
    "HandlerResource",
    "HandlerUseSiteRef",
    "ProjectHandlersConfig",
    "RunLifecycleHandlers",
]


class HandlerInitParam(BaseModel):
    """One parameter of a handler's ``__init__`` signature (manifest row)."""

    model_config = ConfigDict(frozen=True)

    name: str
    kind: Literal["positional", "keyword", "var_keyword"]
    required: bool
    annotation: str | None = None
    default_repr: str | None = None


class HandlerResource(BaseModel):
    """Serialisable representation of one discovered handler class."""

    model_config = ConfigDict(frozen=True)

    class_name: str
    file_path: str  # relative to project root
    module_path: str
    is_async_run: bool
    init_signature: list[HandlerInitParam] = Field(default_factory=list)
    accepts_var_keyword: bool = False
    #: 16-hex-char sha256 over source bytes; detects drift between compile + runtime.
    source_hash: str = ""
    #: Class docstring (``inspect.getdoc``) captured at discovery for docs display.
    description: str = ""


class HandlerUseSiteRef(BaseModel):
    """One resolved handler reference attached to an agent / workflow / project default.

    ``kwargs_rendered`` is frozen at compile time — Jinja ``var()`` has already been
    resolved, so manifest-only runs fire the same values. An ``env_var()`` call stays verbatim
    (secrets never reach the manifest) and is resolved when the handler is instantiated.
    """

    model_config = ConfigDict(frozen=True)

    class_name: str
    kwargs_rendered: dict[str, Any] = Field(default_factory=dict)
    #: Stable short digest over sorted kwargs; used for merge-time dedup.
    kwargs_hash: str = ""
    #: Names of ``kwargs_rendered`` entries compile kept verbatim because they use ``env_var()``;
    #: only these are rendered when the handler is built, so a ``var()`` value that merely
    #: looks like a template is never expanded.
    deferred_kwargs: tuple[str, ...] = ()
    #: ``frontmatter`` (from agent/workflow file) or ``config`` (from ``abt.yaml``).
    source: Literal["frontmatter", "config"] = "frontmatter"
    #: Optional per-use-site override for :attr:`abt.sdk.Handler.timeout_seconds`.
    timeout_seconds_override: float | None = None


class RunLifecycleHandlers(BaseModel):
    """``config.handlers.run_lifecycle`` — fires once per ``abt run`` invocation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    on_start: list[HandlerUseSiteRef] = Field(default_factory=list)
    on_end: list[HandlerUseSiteRef] = Field(default_factory=list)


class AgentHandlerDefaults(BaseModel):
    """``config.handlers.agent_defaults`` — appended to every agent's chain."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    on_success: list[HandlerUseSiteRef] = Field(default_factory=list)
    on_failure: list[HandlerUseSiteRef] = Field(default_factory=list)


class ProjectHandlersConfig(BaseModel):
    """Full ``config.handlers:`` block from ``abt.yaml`` (manifest-serialisable).

    Merged at compile time with per-site frontmatter; the merged chain is
    snapshotted on each :class:`~abt.artifacts.models.AgentResource` so manifest-only runs
    preserve the behavior without re-reading ``abt.yaml``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_lifecycle: RunLifecycleHandlers = Field(default_factory=RunLifecycleHandlers)
    agent_defaults: AgentHandlerDefaults = Field(default_factory=AgentHandlerDefaults)
    #: Project-wide default for ``--fail-on-handler-error``; CLI flag + env var override.
    fail_fast: bool = False

    @field_validator("fail_fast", mode="before")
    @classmethod
    def _coerce_fail_fast(cls, v: Any) -> bool:
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            s = v.strip().lower()
            if s in ("", "0", "false", "no", "off"):
                return False
            if s in ("1", "true", "yes", "on"):
                return True
        if isinstance(v, (int, float)):
            return v != 0
        return bool(v)

    @model_validator(mode="before")
    @classmethod
    def _coerce_inbound(cls, data: Any) -> Any:
        """Accept pre-parsed raw YAML."""
        return data
