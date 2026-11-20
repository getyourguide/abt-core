"""Desugar ``steps:`` and ``when:``+``cases:`` into the canonical ``edges:``/``conditions:`` IR.

One model, two spellings: a workflow authored with sugar must produce the *identical*
:class:`~abt.workflows.schema.PlainEdge`/:class:`~abt.workflows.schema.ConditionalEdge`
dataclasses as the hand-written explicit form (enforced by the desugar golden test in
``tests/unit/test_workflows.py``) — this is what keeps the sugar and explicit forms from
silently diverging into two different models later.
"""

from __future__ import annotations

import re
from typing import Any

from abt.exceptions import ManifestError
from abt.runtime.route_schema import CONDITION_OPERATORS
from abt.workflows.schema import END, START, ConditionalEdge, ConditionCase, Edge, EdgeTarget, PlainEdge

#: Matches the one supported ``when:`` sugar shape: a bare upstream-output field lookup.
_WHEN_FIELD_RE = re.compile(r"^\{\{\s*output\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}$")

_CONDITIONAL_EDGE_KEYS = frozenset({"from", "when", "cases", "conditions", "default"})
_CONDITION_ENTRY_KEYS = frozenset({"field", "op", "value", "to"})


def desugar_steps(steps: list[str], *, workflow_name: str) -> list[PlainEdge]:
    """``steps: [a, b]`` -> ``[START, a] -> [a, b] -> [b, END]``."""
    if not steps:
        raise ManifestError(
            f"Workflow '{workflow_name}': 'steps' must be a non-empty list", code="E_WORKFLOW_INVALID_EDGE"
        )
    from itertools import pairwise

    chain = [START, *steps, END]
    return [PlainEdge(source=a, target=b) for a, b in pairwise(chain)]


def _extract_when_field(when: str, *, ctx: str) -> str:
    match = _WHEN_FIELD_RE.match(when.strip())
    if not match:
        raise ManifestError(
            f"{ctx}: 'when' must be a simple '{{{{ output.<field> }}}}' expression (got {when!r})",
            code="E_WORKFLOW_INVALID_EDGE",
        )
    return match.group(1)


def _parse_target(raw: Any, *, ctx: str) -> EdgeTarget:
    if isinstance(raw, str) and raw:
        return EdgeTarget(agent=raw)
    if isinstance(raw, dict):
        if set(raw) == {"respond"} and isinstance(raw["respond"], str):
            return EdgeTarget(response=raw["respond"])
        raise ManifestError(
            f"{ctx}: mapping target must be exactly '{{respond: <text>}}'", code="E_WORKFLOW_INVALID_EDGE"
        )
    raise ManifestError(f"{ctx}: target must be an agent name or '{{respond: ...}}'", code="E_WORKFLOW_INVALID_EDGE")


def _parse_conditional_edge(item: dict[str, Any], *, workflow_name: str, index: int) -> ConditionalEdge:
    ctx = f"workflow '{workflow_name}' edges[{index}]"
    unknown = set(item) - _CONDITIONAL_EDGE_KEYS
    if unknown:
        raise ManifestError(f"{ctx}: unknown key(s) {sorted(unknown)}", code="E_WORKFLOW_INVALID_EDGE")

    source = item.get("from")
    if not isinstance(source, str) or not source:
        raise ManifestError(f"{ctx}: conditional edge is missing required 'from'", code="E_WORKFLOW_INVALID_EDGE")

    default_raw = item.get("default")
    if default_raw is None:
        raise ManifestError(
            f"workflow '{workflow_name}': conditional edge from '{source}' is missing required 'default' "
            "(every conditional edge needs one)",
            code="E_WORKFLOW_CONDITION_NO_DEFAULT",
        )
    default_target = _parse_target(default_raw, ctx=ctx)

    when = item.get("when")
    cases = item.get("cases")
    conditions_raw = item.get("conditions")

    if when is not None or cases is not None:
        if conditions_raw is not None:
            raise ManifestError(f"{ctx}: cannot mix 'when'/'cases' with 'conditions'", code="E_WORKFLOW_DUAL_FORM")
        if when is None or cases is None:
            raise ManifestError(f"{ctx}: 'when' and 'cases' must be used together", code="E_WORKFLOW_INVALID_EDGE")
        if not isinstance(when, str):
            raise ManifestError(f"{ctx}: 'when' must be a string", code="E_WORKFLOW_INVALID_EDGE")
        if not isinstance(cases, dict) or not cases:
            raise ManifestError(f"{ctx}: 'cases' must be a non-empty mapping", code="E_WORKFLOW_INVALID_EDGE")
        field = _extract_when_field(when, ctx=ctx)
        condition_cases = tuple(
            ConditionCase(field=field, op="eq", value=key, target=_parse_target(val, ctx=ctx))
            for key, val in cases.items()
        )
        return ConditionalEdge(source=source, conditions=condition_cases, default=default_target)

    if conditions_raw is not None:
        if not isinstance(conditions_raw, list) or not conditions_raw:
            raise ManifestError(f"{ctx}: 'conditions' must be a non-empty list", code="E_WORKFLOW_INVALID_EDGE")
        parsed_cases: list[ConditionCase] = []
        for j, entry in enumerate(conditions_raw):
            entry_ctx = f"{ctx} conditions[{j}]"
            if not isinstance(entry, dict):
                raise ManifestError(f"{entry_ctx}: must be a mapping", code="E_WORKFLOW_INVALID_EDGE")
            unknown_entry = set(entry) - _CONDITION_ENTRY_KEYS
            if unknown_entry:
                raise ManifestError(
                    f"{entry_ctx}: unknown key(s) {sorted(unknown_entry)}", code="E_WORKFLOW_INVALID_EDGE"
                )
            entry_field = entry.get("field")
            op = entry.get("op")
            if not isinstance(entry_field, str) or not entry_field:
                raise ManifestError(f"{entry_ctx}: missing required 'field'", code="E_WORKFLOW_INVALID_EDGE")
            if op not in CONDITION_OPERATORS:
                raise ManifestError(
                    f"{entry_ctx}: 'op' must be one of {sorted(CONDITION_OPERATORS)} (got {op!r})",
                    code="E_WORKFLOW_INVALID_EDGE",
                )
            to_raw = entry.get("to")
            if to_raw is None:
                raise ManifestError(f"{entry_ctx}: missing required 'to'", code="E_WORKFLOW_INVALID_EDGE")
            parsed_cases.append(
                ConditionCase(
                    field=entry_field, op=op, value=entry.get("value"), target=_parse_target(to_raw, ctx=entry_ctx)
                )
            )
        return ConditionalEdge(source=source, conditions=tuple(parsed_cases), default=default_target)

    raise ManifestError(
        f"{ctx}: conditional edge needs either 'when'+'cases' or 'conditions'", code="E_WORKFLOW_INVALID_EDGE"
    )


def parse_edges(raw_edges: list[Any], *, workflow_name: str) -> list[Edge]:
    """Parse the explicit ``edges:`` list into canonical :data:`Edge` dataclasses."""
    edges: list[Edge] = []
    for i, item in enumerate(raw_edges):
        ctx = f"workflow '{workflow_name}' edges[{i}]"
        if isinstance(item, list):
            if len(item) != 2 or not all(isinstance(x, str) and x for x in item):
                raise ManifestError(f"{ctx}: plain edge must be '[from, to]'", code="E_WORKFLOW_INVALID_EDGE")
            edges.append(PlainEdge(source=item[0], target=item[1]))
            continue
        if isinstance(item, dict):
            edges.append(_parse_conditional_edge(item, workflow_name=workflow_name, index=i))
            continue
        raise ManifestError(
            f"{ctx}: edge must be a '[from, to]' list or a conditional mapping", code="E_WORKFLOW_INVALID_EDGE"
        )
    return edges


__all__ = ["desugar_steps", "parse_edges"]
