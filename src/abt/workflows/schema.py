"""Raw ``workflows/*.yaml`` schema — locked at five keys.

``description``, ``trigger``, ``max_iterations``, ``tags``, and exactly one of
``steps:``/``edges:``. ``extra="forbid"`` so this file can never accrete content fields the
way the old ``workflows/*.yaml`` did.
``trigger:`` accepts either a bare string (no binding vars) or the single-key mapping
``{ref_name: {vars: {...}}}`` — the same :class:`~abt.runtime.agent_spec.ResourceRef`
binding syntax used tool-wide for ``sources:``/``exposures:``/``retrievers:``/
``transformers:``.

The canonical in-memory IR (:class:`PlainEdge` / :class:`ConditionalEdge`) is produced by
:mod:`abt.workflows.desugar` from either the ``edges:`` form directly, or from ``steps:``/
``when:``+``cases:`` sugar — both paths must yield byte-identical dataclasses (see the
desugar golden test in ``tests/unit/test_workflows.py``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from abt.runtime.agent_spec import ResourceRef, _normalize_optional_resource_ref, normalize_tags

#: Sentinel node names with fixed meaning in every workflow graph. Never a real agent name.
START = "START"
END = "END"
RESERVED_NODE_NAMES = frozenset({START, END})


@dataclass(frozen=True, slots=True)
class EdgeTarget:
    """A conditional case's / default's destination: a real agent, or a terminal literal.

    ``response:`` case targets are an edge terminal action, not a pseudo-node (design
    reference, "Corrections from review"): they emit the literal text and complete that
    path — never scheduled as a node, never validated against known agent names.
    """

    agent: str | None = None
    response: str | None = None


@dataclass(frozen=True, slots=True)
class ConditionCase:
    """One matched case in a conditional edge group: ``field op value -> target``."""

    field: str
    op: str
    value: Any
    target: EdgeTarget


@dataclass(frozen=True, slots=True)
class PlainEdge:
    """An unconditional ``[from, to]`` edge."""

    source: str
    target: str


@dataclass(frozen=True, slots=True)
class ConditionalEdge:
    """A conditional edge group: first-match-wins over ``conditions`` else ``default``.

    Desugared uniformly whether authored as ``conditions:`` (operator form) or as
    ``when:`` + ``cases:`` (template-equality sugar) — see :mod:`abt.workflows.desugar`.
    """

    source: str
    conditions: tuple[ConditionCase, ...]
    default: EdgeTarget


Edge = PlainEdge | ConditionalEdge


class RawWorkflowDef(BaseModel):
    """Pydantic view of one entry under ``workflows:`` — enforces the locked key set."""

    model_config = ConfigDict(extra="forbid")

    description: str = ""
    trigger: ResourceRef | None = None
    max_iterations: int | None = None
    #: Default ``token_budget`` scope for this workflow's agent nodes; see ``abt.runtime.agent_build``.
    token_budget_scope: Literal["run", "thread"] | None = None
    steps: list[str] | None = None
    edges: list[Any] | None = None
    tags: list[str] = Field(default_factory=list)

    @field_validator("trigger", mode="before")
    @classmethod
    def _trigger_ref(cls, value: Any) -> ResourceRef | None:
        return _normalize_optional_resource_ref(value, field_name="trigger")

    @field_validator("tags")
    @classmethod
    def _tags_valid(cls, value: list[str]) -> list[str]:
        return normalize_tags(value)


__all__ = [
    "END",
    "RESERVED_NODE_NAMES",
    "START",
    "ConditionCase",
    "ConditionalEdge",
    "Edge",
    "EdgeTarget",
    "PlainEdge",
    "RawWorkflowDef",
]
