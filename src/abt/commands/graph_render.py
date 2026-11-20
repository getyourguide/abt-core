"""``abt graph`` — read-only renderer for a ``workflows/`` workflow's topology.

The "IR" dataclasses below are this command's own lightweight shape — intentionally close
to, but distinct from, ``abt.workflows.WorkflowResource`` — so it can render without a full
compile (no agent validation, no ``max_iterations``/cycle-budget enforcement: this command
only renders, it never executes). File *discovery* still converges on the same choke point
``abt.workflows`` itself uses (:func:`abt.workflows.raw_workflow_files`), so the filename-stem
default name, ``name:`` override, and ``paths.workflows`` override all behave identically for
``abt graph`` and ``abt compile``.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from abt.exceptions import AbtError

START = "START"
END = "END"

_TEXT_WIDTH = 88
_ALLOWED_COND_OPS = {"gt", "gte", "lt", "lte", "eq", "ne", "in", "not_in"}


class GraphRenderError(AbtError):
    """Raised for any problem loading/rendering a workflow (``E_GRAPH_*``)."""


# --------------------------------------------------------------------------- #
# IR — this shape is intentionally close to the real workflow IR, so swapping the loader
# later is mechanical.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ResponseTerminal:
    """A ``{respond: "..."}`` / ``{response: "..."}`` literal edge terminal.

    Not an agent node — completes that path with a literal string, per design
    doc "Corrections from review": *"response: case targets are an edge
    terminal action, not a pseudo-node"*.
    """

    text: str


Target = str | ResponseTerminal  # str = agent/START/END node name


@dataclass(frozen=True, slots=True)
class PlainEdge:
    from_: str
    to: Target


@dataclass(frozen=True, slots=True)
class ConditionBranch:
    field: str
    op: str
    value: Any
    to: Target


@dataclass(frozen=True, slots=True)
class CaseBranch:
    case: str
    to: Target


@dataclass(frozen=True, slots=True)
class ConditionalEdge:
    """A ``from:`` edge with either ``cases:`` (+ optional ``when:``) or ``conditions:``."""

    from_: str
    kind: Literal["cases", "conditions"]
    when: str | None
    cases: tuple[CaseBranch, ...]
    conditions: tuple[ConditionBranch, ...]
    default: Target


Edge = PlainEdge | ConditionalEdge


@dataclass(frozen=True, slots=True)
class Workflow:
    name: str
    description: str | None
    trigger: str | None
    max_iterations: int | None
    edges: tuple[Edge, ...]
    trigger_vars: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkflowsFile:
    workflows: dict[str, Workflow] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Loader — builds this module's own IR (see module docstring)
# --------------------------------------------------------------------------- #


def _target_from_raw(raw: Any, *, ctx: str) -> Target:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        # Design doc uses `respond:`; the schema handed to this task's brief
        # spelled it `response:`. Accept both spellings — see module docstring
        # / task report for the discrepancy.
        for key in ("respond", "response"):
            if key in raw:
                text = raw[key]
                if not isinstance(text, str):
                    raise GraphRenderError(
                        f"{ctx}: {key!r} terminal value must be a string, got {type(text).__name__}",
                        code="E_GRAPH_SCHEMA",
                    )
                return ResponseTerminal(text)
        raise GraphRenderError(
            f"{ctx}: target dict must have a 'respond' or 'response' key, got keys {sorted(raw)}",
            code="E_GRAPH_SCHEMA",
        )
    raise GraphRenderError(
        f"{ctx}: target must be a string or {{respond: ...}} dict, got {raw!r}", code="E_GRAPH_SCHEMA"
    )


def _parse_edges(raw_edges: Any, *, workflow_name: str) -> tuple[Edge, ...]:
    if not isinstance(raw_edges, list):
        raise GraphRenderError(f"workflows.{workflow_name}.edges must be a list", code="E_GRAPH_SCHEMA")
    edges: list[Edge] = []
    for i, item in enumerate(raw_edges):
        ctx = f"workflows.{workflow_name}.edges[{i}]"
        if isinstance(item, list):
            if len(item) != 2:
                raise GraphRenderError(f"{ctx}: plain edge must be [from, to], got {item!r}", code="E_GRAPH_SCHEMA")
            from_, to = item
            if not isinstance(from_, str):
                raise GraphRenderError(f"{ctx}: edge 'from' must be a string", code="E_GRAPH_SCHEMA")
            edges.append(PlainEdge(from_=from_, to=_target_from_raw(to, ctx=ctx)))
            continue
        if isinstance(item, dict):
            from_ = item.get("from")
            if not isinstance(from_, str):
                raise GraphRenderError(f"{ctx}: conditional edge requires string 'from'", code="E_GRAPH_SCHEMA")
            has_cases = "cases" in item
            has_conditions = "conditions" in item
            if has_cases == has_conditions:
                raise GraphRenderError(
                    f"{ctx}: conditional edge must have exactly one of 'cases'/'conditions'",
                    code="E_GRAPH_SCHEMA",
                )
            if "default" not in item:
                # Rule 10: default is required on every conditional edge.
                raise GraphRenderError(
                    f"{ctx}: conditional edge from {from_!r} is missing required 'default'", code="E_GRAPH_SCHEMA"
                )
            default = _target_from_raw(item["default"], ctx=ctx)
            if has_cases:
                when = item.get("when")
                if when is not None and not isinstance(when, str):
                    raise GraphRenderError(f"{ctx}: 'when' must be a string", code="E_GRAPH_SCHEMA")
                raw_cases = item["cases"]
                if not isinstance(raw_cases, dict):
                    raise GraphRenderError(f"{ctx}: 'cases' must be a mapping", code="E_GRAPH_SCHEMA")
                cases = tuple(
                    CaseBranch(case=str(k), to=_target_from_raw(v, ctx=f"{ctx}.cases[{k}]"))
                    for k, v in raw_cases.items()
                )
                edges.append(
                    ConditionalEdge(from_=from_, kind="cases", when=when, cases=cases, conditions=(), default=default)
                )
            else:
                raw_conditions = item["conditions"]
                if not isinstance(raw_conditions, list):
                    raise GraphRenderError(f"{ctx}: 'conditions' must be a list", code="E_GRAPH_SCHEMA")
                conditions = []
                for j, c in enumerate(raw_conditions):
                    if not isinstance(c, dict):
                        raise GraphRenderError(f"{ctx}.conditions[{j}]: must be a mapping", code="E_GRAPH_SCHEMA")
                    cf, op, val = c.get("field"), c.get("op"), c.get("value")
                    if not isinstance(cf, str) or op not in _ALLOWED_COND_OPS or "to" not in c:
                        raise GraphRenderError(
                            f"{ctx}.conditions[{j}]: requires 'field' (str), 'op' (one of {sorted(_ALLOWED_COND_OPS)}), "
                            "'value', and 'to'",
                            code="E_GRAPH_SCHEMA",
                        )
                    conditions.append(
                        ConditionBranch(
                            field=cf, op=op, value=val, to=_target_from_raw(c["to"], ctx=f"{ctx}.conditions[{j}]")
                        )
                    )
                edges.append(
                    ConditionalEdge(
                        from_=from_,
                        kind="conditions",
                        when=None,
                        cases=(),
                        conditions=tuple(conditions),
                        default=default,
                    )
                )
            continue
        raise GraphRenderError(
            f"{ctx}: edge must be a [from, to] list or a mapping, got {item!r}", code="E_GRAPH_SCHEMA"
        )
    return tuple(edges)


def _desugar_steps(steps: Any, *, workflow_name: str) -> tuple[Edge, ...]:
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise GraphRenderError(
            f"workflows.{workflow_name}.steps must be a list of agent-name strings", code="E_GRAPH_SCHEMA"
        )
    if not steps:
        raise GraphRenderError(f"workflows.{workflow_name}.steps must not be empty", code="E_GRAPH_SCHEMA")
    chain = [START, *steps, END]
    return tuple(PlainEdge(from_=chain[i], to=chain[i + 1]) for i in range(len(chain) - 1))


def _parse_workflow_trigger_name(trigger_field: Any, *, workflow_name: str) -> str | None:
    """Extract the ref *name* out of a workflow's own ``trigger:`` value.

    Accepts a bare ref name (``trigger: on_flow``, no vars) or a single-key mapping
    (``trigger: {on_flow: {...}}`` / ``trigger: {on_flow: {vars: {...}}}``, bound vars). Only
    the ref name is returned — the bound vars are read by :func:`_parse_workflow_trigger_vars`.
    """
    if trigger_field is None:
        return None
    if isinstance(trigger_field, str):
        return trigger_field
    if isinstance(trigger_field, dict) and len(trigger_field) == 1:
        ref_name = next(iter(trigger_field))
        if isinstance(ref_name, str) and ref_name.strip():
            return ref_name
    raise GraphRenderError(
        f"workflows.{workflow_name}.trigger must be a string or a single-key mapping {{ref_name: {{...}}}}",
        code="E_GRAPH_SCHEMA",
    )


def _parse_workflow(name: str, raw: Any) -> Workflow:
    if not isinstance(raw, dict):
        raise GraphRenderError(f"workflows.{name} must be a mapping", code="E_GRAPH_SCHEMA")
    from abt.workflows.schema import RawWorkflowDef

    # The compile schema is the one key list; a copy here drifted (``tags`` compiled but failed ``abt graph``).
    allowed = set(RawWorkflowDef.model_fields)
    extra = set(raw) - allowed
    if extra:
        raise GraphRenderError(
            f"workflows.{name}: unknown key(s) {sorted(extra)} — allowed keys are {sorted(allowed)}",
            code="E_GRAPH_SCHEMA",
        )
    has_steps = "steps" in raw
    has_edges = "edges" in raw
    if has_steps == has_edges:
        raise GraphRenderError(f"workflows.{name} must have exactly one of 'steps:'/'edges:'", code="E_GRAPH_SCHEMA")
    edges = (
        _desugar_steps(raw["steps"], workflow_name=name)
        if has_steps
        else _parse_edges(raw["edges"], workflow_name=name)
    )
    max_iterations = raw.get("max_iterations")
    if max_iterations is not None and not isinstance(max_iterations, int):
        raise GraphRenderError(f"workflows.{name}.max_iterations must be an int", code="E_GRAPH_SCHEMA")
    trigger = _parse_workflow_trigger_name(raw.get("trigger"), workflow_name=name)
    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        raise GraphRenderError(f"workflows.{name}.description must be a string", code="E_GRAPH_SCHEMA")
    return Workflow(
        name=name,
        description=description,
        trigger=trigger,
        max_iterations=max_iterations,
        edges=edges,
        trigger_vars=_parse_workflow_trigger_vars(raw.get("trigger")),
    )


def load_workflows_file(project_root: Path) -> WorkflowsFile:
    """Parse and validate every workflow under the project's ``workflows/`` directory.

    THROWAWAY IR/parsing NOTICE (see module docstring): this still builds this module's own
    ``Workflow``/``Edge`` dataclasses rather than ``abt.workflows.WorkflowResource``. But file
    *discovery* — where a project's workflows physically live, including the filename-stem
    default name and ``paths.workflows`` override — converges on the same choke point
    ``abt.workflows`` itself uses (:func:`abt.workflows.raw_workflow_files`), so ``abt graph``
    and ``abt compile`` never drift into two different scan implementations.
    """
    from abt.project import ProjectContext
    from abt.workflows import raw_workflow_files

    workflows_dir = ProjectContext.from_root(project_root).workflows_dir
    try:
        raw_files = raw_workflow_files(workflows_dir, project_root=project_root)
    except AbtError as exc:
        raise GraphRenderError(str(exc), code="E_GRAPH_SCHEMA") from exc

    workflows: dict[str, Workflow] = {}
    seen_paths: dict[str, Path] = {}
    for name, raw, path in raw_files:
        if name in workflows:
            rel = path.relative_to(project_root)
            other_rel = seen_paths[name].relative_to(project_root)
            raise GraphRenderError(f"Duplicate workflow name {name!r}: {rel} and {other_rel}", code="E_GRAPH_SCHEMA")
        body = {k: v for k, v in raw.items() if k != "name"}
        workflows[name] = _parse_workflow(name, body)
        seen_paths[name] = path

    if not workflows:
        raise GraphRenderError(f"No workflows found under {workflows_dir}", code="E_GRAPH_NOT_FOUND")
    return WorkflowsFile(workflows=workflows)


def load_workflow(project_root: Path, name: str) -> Workflow:
    pf = load_workflows_file(project_root)
    if name not in pf.workflows:
        available = ", ".join(sorted(pf.workflows)) or "(none)"
        raise GraphRenderError(
            f"No workflow named {name!r} found under workflows/. Available: {available}", code="E_GRAPH_NOT_FOUND"
        )
    return pf.workflows[name]


# --------------------------------------------------------------------------- #
# Cycle detection
# --------------------------------------------------------------------------- #


def _successors(edges: tuple[Edge, ...]) -> dict[str, list[Target]]:
    out: dict[str, list[Target]] = {}
    for e in edges:
        if isinstance(e, PlainEdge):
            out.setdefault(e.from_, []).append(e.to)
        else:
            for cb in e.cases:
                out.setdefault(e.from_, []).append(cb.to)
            for cond in e.conditions:
                out.setdefault(e.from_, []).append(cond.to)
            out.setdefault(e.from_, []).append(e.default)
    return out


def find_cycle_edges(workflow: Workflow) -> frozenset[tuple[str, str]]:
    """``(from, to)`` pairs that close a cycle back to a node still being visited from ``START``."""
    succ = _successors(workflow.edges)
    visiting: set[str] = set()
    done: set[str] = set()
    cycle_edges: set[tuple[str, str]] = set()

    def visit(node: str) -> None:
        if node in (START, END) or node in done or node in visiting:
            return
        visiting.add(node)
        for target in succ.get(node, []):
            if isinstance(target, ResponseTerminal) or target == END:
                continue
            if target in visiting:
                cycle_edges.add((node, target))
                continue
            visit(target)
        visiting.discard(node)
        done.add(node)

    for e in workflow.edges:
        if isinstance(e, PlainEdge) and e.from_ == START and isinstance(e.to, str):
            visit(e.to)

    return frozenset(cycle_edges)


def _parse_workflow_trigger_vars(trigger_field: Any) -> dict[str, Any]:
    """The ``vars:`` a workflow's ``trigger:`` binds, or ``{}`` for a bare ref name."""
    if not isinstance(trigger_field, dict) or len(trigger_field) != 1:
        return {}
    body = next(iter(trigger_field.values()))
    if not isinstance(body, dict):
        return {}
    if "vars" in body and isinstance(body["vars"], dict):
        return dict(body["vars"])
    return dict(body)


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #


_Out = tuple[str | None, Target]  # (branch label or None, target)


def _merge_same_target(outs: list[_Out]) -> list[_Out]:
    """Fold branches that lead to the same place into one, e.g. ``case escalate, default``."""
    merged: list[_Out] = []
    for label, target in outs:
        twin = next((i for i, (_, t) in enumerate(merged) if t == target), None)
        if twin is None:
            merged.append((label, target))
        elif label is not None and merged[twin][0] is not None:
            merged[twin] = (f"{merged[twin][0]}, {label}", target)
    return merged


def _labelled_successors(workflow: Workflow) -> tuple[dict[str, list[_Out]], dict[str, str]]:
    """Outgoing edges per node in declaration order, plus each switch node's ``when:`` expression."""
    succ: dict[str, list[_Out]] = {}
    switches: dict[str, str] = {}
    for e in workflow.edges:
        outs = succ.setdefault(e.from_, [])
        if isinstance(e, PlainEdge):
            outs.append((None, e.to))
            continue
        if e.kind == "cases":
            if e.when:
                switches[e.from_] = e.when
            outs.extend((f"case {cb.case}", cb.to) for cb in e.cases)
        else:
            outs.extend((f"if {c.field} {c.op} {c.value!r}", c.to) for c in e.conditions)
        outs.append(("default", e.default))
    for node, outs in succ.items():
        succ[node] = _merge_same_target(outs)
    return succ, switches


def _render_flow(workflow: Workflow, cycle_edges: frozenset[tuple[str, str]]) -> list[str]:
    """The flow as a tree: straight runs collapse onto one line, branches fan out with box-drawing guides."""
    succ, switches = _labelled_successors(workflow)
    # A node with several parents would otherwise nest under whichever parent is walked first and look
    # like that parent's private child, so it gets its own block and every parent points to it.
    parents: dict[str, set[str]] = {}
    for src, outs in succ.items():
        for _, tgt in outs:
            if isinstance(tgt, str) and tgt != END and (src, tgt) not in cycle_edges:
                parents.setdefault(tgt, set()).add(src)
    joins = {node for node, srcs in parents.items() if len(srcs) > 1}
    pending: list[str] = []
    seen: set[str] = set()
    lines: list[str] = []

    def ref(cur: str, target: Target) -> tuple[bool, str]:
        """``(is_node, text)``; anything that is not a fresh node ends the line it appears on."""
        if isinstance(target, ResponseTerminal):
            return False, f'respond "{target.text}"'
        if target == END:
            return False, END
        if (cur, target) in cycle_edges:
            return False, f"↺ {target}"
        if target in seen:
            return False, target
        if target in joins:
            if target not in pending:
                pending.append(target)
            return False, f"↓ {target}"
        return True, target

    def emit(node: str, lead: str, cont: str, label: str) -> None:
        seen.add(node)
        names = [node]
        cur: str | None = node
        while cur is not None:
            out = succ.get(cur, [])
            if len(out) != 1 or out[0][0] is not None:
                break
            is_node, text = ref(cur, out[0][1])
            names.append(text)
            if not is_node:
                cur = None
                break
            seen.add(text)
            cur = text
        if cur is not None and cur in switches:
            names[-1] += f"  [switch {switches[cur]}]"
        lines.append(f"{lead}{label + ' ' if label else ''}{' → '.join(names)}")
        if cur is None:
            return
        out = succ.get(cur, [])
        for i, (branch, target) in enumerate(out):
            last = i == len(out) - 1
            child_lead = cont + ("└─ " if last else "├─ ")
            child_cont = cont + ("   " if last else "│  ")
            tag = f"[{branch}]" if branch else ""
            is_node, text = ref(cur, target)
            if is_node:
                emit(text, child_lead, child_cont, tag)
            else:
                lines.append(f"{child_lead}{tag + ' ' if tag else ''}{text}")

    def drain_pending() -> None:
        while pending:
            node = pending.pop(0)
            if node not in seen:
                lines.append("")
                emit(node, "", "", "")

    if not succ.get(START):
        lines.append("(START has no outbound edge)")
    for _, root in succ.get(START, []):
        if isinstance(root, ResponseTerminal):
            lines.append(f'respond "{root.text}"')
        elif root == END:
            lines.append(END)
        elif root in joins:
            pending.append(root)
        elif root not in seen:
            emit(root, "", "", "")
    drain_pending()

    # The loader does not validate reachability; drawing these keeps every declared edge visible.
    orphans = [node for node in succ if node != START and node not in seen]
    if orphans:
        lines.extend(["", "Not reachable from START"] if lines else ["Not reachable from START"])
        for node in orphans:
            if node not in seen:
                emit(node, "", "", "")
        drain_pending()
    return lines


def render_text(workflow: Workflow) -> str:
    lines: list[str] = [workflow.name]
    if workflow.description:
        first_sentence = re.split(r"(?<=[.!?])\s", " ".join(workflow.description.split()), maxsplit=1)[0]
        lines.extend(textwrap.wrap(first_sentence, width=_TEXT_WIDTH))
    meta = []
    if workflow.trigger:
        meta.append(f"trigger: {workflow.trigger}")
    if workflow.max_iterations is not None:
        meta.append(f"max iterations per node: {workflow.max_iterations}")
    if meta:
        lines.append(" · ".join(meta))
    lines.append("")
    lines.extend(_render_flow(workflow, find_cycle_edges(workflow)))

    if workflow.trigger is not None and workflow.trigger_vars:
        lines.append("")
        lines.append("Trigger vars")
        for var_name, expr in workflow.trigger_vars.items():
            lines.append("  " + "  ".join([var_name, expr] if isinstance(expr, str) and expr else [var_name]))

    return "\n".join(lines) + "\n"


def _all_targets(e: Edge) -> list[Target]:
    if isinstance(e, PlainEdge):
        return [e.to]
    targets = [cb.to for cb in e.cases] + [c.to for c in e.conditions]
    targets.append(e.default)
    return targets


def render_mermaid(workflow: Workflow) -> str:
    cycle_edges = find_cycle_edges(workflow)
    lines = ["flowchart TD"]
    resp_counter = 0
    resp_ids: dict[int, str] = {}

    def node_id(t: Target) -> str:
        nonlocal resp_counter
        if isinstance(t, ResponseTerminal):
            key = id(t)
            if key not in resp_ids:
                resp_counter += 1
                resp_ids[key] = f"R{resp_counter}"
            return resp_ids[key]
        # TODO: no collision guard here -- e.g. agent names "page-oncall" and
        # "page_oncall" would sanitize to the same mermaid node id "page_oncall"
        # and silently merge in the diagram. Fine for now (agent names in this
        # codebase don't collide that way), but worth a real disambiguation
        # (e.g. suffix a hash) if the IR ever admits colliding names.
        return t.replace("-", "_")

    def node_decl(t: Target) -> str:
        if isinstance(t, ResponseTerminal):
            escaped = t.text.replace('"', "'")
            return f'{node_id(t)}(["respond: {escaped}"])'
        nid = node_id(t)
        if t in (START, END):
            return f"{nid}(({t}))"
        return f'{nid}["{t}"]'

    declared: set[str] = set()

    def ensure_declared(t: Target) -> None:
        nid = node_id(t)
        if nid not in declared:
            lines.append(f"    {node_decl(t)}")
            declared.add(nid)

    # Declare all "from" nodes and targets, then edges.
    for e in workflow.edges:
        if node_id(e.from_) not in declared:
            lines.append(f"    {node_decl(e.from_)}")
            declared.add(node_id(e.from_))
        for t in _all_targets(e):
            ensure_declared(t)

    for e in workflow.edges:
        if isinstance(e, PlainEdge):
            cyc = " -.->|cycle| " if isinstance(e.to, str) and (e.from_, e.to) in cycle_edges else " --> "
            lines.append(f"    {node_id(e.from_)}{cyc}{node_id(e.to)}")
        else:
            if e.kind == "cases":
                for cb in e.cases:
                    is_cyc = isinstance(cb.to, str) and (e.from_, cb.to) in cycle_edges
                    arrow = " -.->|" if is_cyc else " -->|"
                    label = f"{cb.case} [cycle]|" if is_cyc else f"{cb.case}|"
                    lines.append(f"    {node_id(e.from_)}{arrow}{label} {node_id(cb.to)}")
            else:
                for cond in e.conditions:
                    is_cyc = isinstance(cond.to, str) and (e.from_, cond.to) in cycle_edges
                    arrow = " -.->|" if is_cyc else " -->|"
                    label = (
                        f"{cond.field} {cond.op} {cond.value!r} [cycle]|"
                        if is_cyc
                        else f"{cond.field} {cond.op} {cond.value!r}|"
                    )
                    lines.append(f"    {node_id(e.from_)}{arrow}{label} {node_id(cond.to)}")
            is_cyc = isinstance(e.default, str) and (e.from_, e.default) in cycle_edges
            arrow = " -.->|default [cycle]| " if is_cyc else " -->|default| "
            lines.append(f"    {node_id(e.from_)}{arrow}{node_id(e.default)}")

    return "\n".join(lines) + "\n"


def render_workflow(workflow: Workflow, *, fmt: str) -> str:
    if fmt == "mermaid":
        return render_mermaid(workflow)
    if fmt == "text":
        return render_text(workflow)
    raise GraphRenderError(f"Unknown --format {fmt!r}; expected 'text' or 'mermaid'", code="E_GRAPH_SCHEMA")
