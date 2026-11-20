"""Graph state schema for abt agents — cumulative token and call tracking.

Extends :class:`~deepagents.DeepAgentState` (which uses ``DeltaChannel`` on
messages for O(N) checkpoint growth) with infrastructure-level accumulators
that middleware reads/writes natively instead of scanning all messages.

The ``state_schema`` is passed to both ``create_agent`` and
``create_deep_agent`` in :func:`~abt.runtime.agent_factory.create_agent_from_config`.
LangChain's schema-merge logic combines annotations from middleware
``state_schema`` attributes (e.g. :class:`~deepagents.middleware.rubric.RubricState`,
:class:`~deepagents.middleware.skills.SkillsState`) with this graph-level
schema, so all fields coexist without manual composition.
"""

from __future__ import annotations

from typing import Annotated

from deepagents import DeepAgentState
from langchain.agents.middleware.types import OmitFromSchema

__all__ = ["AbtAgentState"]


def _sum_reducer(current: int, update: int) -> int:
    return current + update


def _background_tasks_reducer(current: dict, update: dict) -> dict:
    """Merge per-task-id background subagent status/result entries."""
    merged = dict(current)
    merged.update(update)
    return merged


class AbtAgentState(DeepAgentState):
    """Extended graph state with cumulative token/call tracking.

    Fields use reducers so middleware can emit incremental updates without
    reading back the full accumulated value (eliminating O(n²) scans).

    All fields are internal (OmitFromSchema) — they don't appear in the
    graph's public input/output schema.
    """

    _abt_total_tokens: Annotated[int, OmitFromSchema(input=True, output=True), _sum_reducer]
    _abt_model_calls: Annotated[int, OmitFromSchema(input=True, output=True), _sum_reducer]
    _abt_background_tasks: Annotated[dict, OmitFromSchema(input=True, output=True), _background_tasks_reducer]
