"""Wire agent-grain I/O refs.

Validates an agent's ``retrievers:``/``transformers:`` refs against discovered resources,
and each workflow's ``trigger:`` ref, enforcing the ``{{ event.* }}`` scope rule along the way.
Neither ``prompts:`` nor ``exposures:`` is agent-grain — prompts and exposures are workflow
nodes, wired via workflow edges instead (see :mod:`abt.artifacts.compile_workflow.phase_wire`).
"""

from __future__ import annotations

import difflib
import re
from typing import TYPE_CHECKING

from abt.exceptions import CompilationError

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource
    from abt.retrievers.discovery import RetrieverResource
    from abt.runtime.agent_spec import ResourceRef
    from abt.transformers.discovery import TransformerResource
    from abt.triggers import TriggerResource
    from abt.workflows import WorkflowResource

#: Matches a ``{{ event.<anything> }}`` (or ``event .foo`` with stray whitespace) reference —
#: the only place this is legal is a workflow trigger binding's own ``vars:``.
_EVENT_TOKEN_RE = re.compile(r"\bevent\s*\.")


def _closest_match(name: str, known: set[str] | frozenset[str]) -> str | None:
    matches = difflib.get_close_matches(name, sorted(known), n=1)
    return matches[0] if matches else None


def _validate_resource_refs(
    agent_name: str,
    refs: list[ResourceRef],
    *,
    field_name: str,
    known: dict[str, object],
) -> None:
    for ref in refs:
        if ref.ref in known:
            continue
        hint = _closest_match(ref.ref, set(known))
        hint_str = f" Did you mean {hint!r}?" if hint else ""
        known_names = ", ".join(sorted(known)) or "(none)"
        raise CompilationError(
            f"Agent '{agent_name}' {field_name}: {ref.ref!r} not found.{hint_str} Known {field_name}: {known_names}",
            code="E_UNKNOWN_RESOURCE_REF",
        )


def _validate_event_scope(agent_name: str, field_name: str, refs: list[ResourceRef]) -> None:
    """Reject ``{{ event.* }}`` anywhere except a trigger binding's ``vars:``."""
    for ref in refs:
        for var_name, value in ref.vars.items():
            if isinstance(value, str) and _EVENT_TOKEN_RE.search(value):
                raise CompilationError(
                    f"Agent '{agent_name}' {field_name} {ref.ref!r}: binding var {var_name!r} "
                    "uses '{{ event... }}', which is only legal inside a trigger binding's "
                    "vars:. Map the event to a run-var on the trigger binding, then read "
                    "{{ var('...') }} here.",
                    code="E_EVENT_SCOPE",
                )


def _validate_trigger_ref(owner: str, ref: ResourceRef, *, trigger_resources: dict[str, TriggerResource]) -> None:
    if ref.ref in trigger_resources:
        return
    hint = _closest_match(ref.ref, set(trigger_resources))
    hint_str = f" Did you mean {hint!r}?" if hint else ""
    known_names = ", ".join(sorted(trigger_resources)) or "(none)"
    raise CompilationError(
        f"{owner} trigger: {ref.ref!r} not found.{hint_str} Known triggers: {known_names}",
        code="E_TRIGGER_REF_MISSING",
    )


def wire_workflow_triggers(
    workflow_resources: dict[str, WorkflowResource],
    *,
    trigger_resources: dict[str, TriggerResource],
) -> None:
    """Validate each workflow's ``trigger:`` ref, the same way agents' refs are checked."""
    for name, workflow in workflow_resources.items():
        if workflow.trigger is not None:
            _validate_trigger_ref(f"Workflow '{name}'", workflow.trigger, trigger_resources=trigger_resources)


def wire_agent_io(
    agent_resources: dict[str, AgentResource],
    *,
    retriever_resources: dict[str, RetrieverResource],
    transformer_resources: dict[str, TransformerResource],
) -> dict[str, AgentResource]:
    """Validate agent-grain refs (retrievers/transformers)."""
    for name, agent in agent_resources.items():
        _validate_resource_refs(name, agent.retrievers, field_name="retrievers", known=retriever_resources)
        _validate_resource_refs(name, agent.transformers, field_name="transformers", known=transformer_resources)
        _validate_event_scope(name, "retrievers", agent.retrievers)
        _validate_event_scope(name, "transformers", agent.transformers)

    return agent_resources


__all__ = ["wire_agent_io", "wire_workflow_triggers"]
