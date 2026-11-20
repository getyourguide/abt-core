"""Dry-run plan dataclasses and builders.

Single choke point for structured preview: build a :class:`DryRunPlan`, then
use :func:`dry_run_plan_to_dict` for SDK consumers, or
:func:`abt.cli._render.dry_run_render.render_dry_run_plan` for terminal output.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path
from typing import Any, Literal

from abt.artifacts import WritableManifest
from abt.selector import SelectedAgent, full_upstream_closure, parent_map_from_manifest

# ---------------------------------------------------------------------------
# Section dataclasses (per command)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AgentDryRow:
    """One agent row in a run preview."""

    name: str
    model_id: str
    tools_count: int
    skills_count: int
    activates: tuple[str, ...]
    system_prompt_chars: int
    output_schema: str | dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class RunAgentDryRunSection:
    kind: Literal["run_agent"] = "run_agent"
    selector_label: str = ""
    execution_order: tuple[str, ...] = ()
    agents: tuple[AgentDryRow, ...] = ()
    prompt_stem_or_raw: str = ""
    resolved_prompt_chars: int = 0


@dataclass(frozen=True, slots=True)
class TestCaseDryRow:
    name: str
    prompt_preview: str
    prompt_chars: int
    assertion_summary: str


@dataclass(frozen=True, slots=True)
class TestSuiteDryRow:
    agent: str
    case_count: int
    cases: tuple[TestCaseDryRow, ...]


@dataclass(frozen=True, slots=True)
class TestDryRunSection:
    kind: Literal["test"] = "test"
    suites: tuple[TestSuiteDryRow, ...] = ()


@dataclass(frozen=True, slots=True)
class DryRunPlan:
    command: str
    project_root: str
    project_name: str
    schema_version: str
    profile_model_hint: str
    section: RunAgentDryRunSection | TestDryRunSection


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _closure_for_run(
    head: str,
    manifest: WritableManifest,
) -> frozenset[str]:
    pm = parent_map_from_manifest(manifest)
    return full_upstream_closure(head, pm)


def _topo_execution_order(closure: frozenset[str], manifest: WritableManifest) -> list[str]:
    """Parents before children (same direction as dependency runs)."""
    from abt.infra.graph import stable_topological_order

    pm = parent_map_from_manifest(manifest)
    predecessors: dict[str, set[str]] = {child: {p for p in pm.get(child, []) if p in closure} for child in closure}
    return stable_topological_order(nodes=set(closure), predecessors=predecessors, on_cycle="sorted")


def _agent_row(name: str, manifest: WritableManifest) -> AgentDryRow:
    ar = manifest.agents[name]
    sp = (ar.runtime_system_prompt or ar.system_prompt or "").strip()
    deps = tuple(d.name for d in ar.activates)
    mid = (ar.model_id or "").strip() or "(profile default)"
    return AgentDryRow(
        name=name,
        model_id=mid,
        tools_count=len(ar.tools or []),
        skills_count=len(ar.skills or []),
        activates=deps,
        system_prompt_chars=len(sp),
        output_schema=ar.output_schema,
    )


def build_run_agent_section(
    manifest: WritableManifest,
    selected: SelectedAgent,
    *,
    resolved_prompt: str,
    prompt_stem_or_raw: str,
    project_root: Path,
) -> RunAgentDryRunSection:
    closure = _closure_for_run(selected.name, manifest)
    order = _topo_execution_order(closure, manifest)
    rows = tuple(_agent_row(n, manifest) for n in order)
    return RunAgentDryRunSection(
        selector_label=selected.name,
        execution_order=tuple(order),
        agents=rows,
        prompt_stem_or_raw=prompt_stem_or_raw,
        resolved_prompt_chars=len(resolved_prompt),
    )


def _assertion_type_counts(case: Any) -> str:
    c = Counter(kind for kind, _ in case.checks.items())
    parts = [f"{n}x {t}" for t, n in sorted(c.items())]
    return ", ".join(parts) if parts else "(none)"


def build_test_section(
    *,
    project_root: Path,
    agent_names: list[str] | None,
    test_name: str | None = None,
) -> TestDryRunSection:
    from abt.project import ProjectContext
    from abt.testing.loader import load_test_suites

    ctx = ProjectContext.from_root(project_root)
    suites = load_test_suites(
        ctx.tests_dir,
        agents_dir=ctx.agents_dir,
        agent_filter=(set(agent_names) if agent_names else None),
        test_name=test_name,
    )
    out_rows: list[TestSuiteDryRow] = []
    for suite in suites:
        case_rows: list[TestCaseDryRow] = []
        for tc in suite.tests:
            prev = tc.prompt.replace("\n", " ").strip()
            if len(prev) > 120:
                prev = prev[:117] + "..."
            case_rows.append(
                TestCaseDryRow(
                    name=tc.name,
                    prompt_preview=prev,
                    prompt_chars=len(tc.prompt),
                    assertion_summary=_assertion_type_counts(tc),
                )
            )
        out_rows.append(
            TestSuiteDryRow(
                agent=suite.agent,
                case_count=len(suite.tests),
                cases=tuple(case_rows),
            )
        )
    return TestDryRunSection(suites=tuple(out_rows))


def _profile_hint_safe() -> str:
    try:
        from abt.runtime_context import get_profile

        p = get_profile()
        mid = (p.model_id or "").strip()
        return mid or "(profile loaded, no model_id)"
    except Exception:
        # A dry run does not activate the profile (it needs no credentials), so this is the normal case there.
        return "(not loaded in dry-run)"


def make_plan_header(
    command: str,
    *,
    manifest: WritableManifest,
    project_root: Path,
) -> tuple[str, str, str, str]:
    meta = manifest.metadata
    return (
        str(project_root.resolve()),
        meta.project_name,
        meta.schema_version,
        _profile_hint_safe(),
    )


def _to_jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: _to_jsonable(v) for k, v in asdict(obj).items()}
    if isinstance(obj, tuple):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, list):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    return obj


def dry_run_plan_to_dict(plan: DryRunPlan) -> dict[str, Any]:
    """Structured plan for :class:`~abt.runner.AbtRunner` (no terminal styling)."""
    return _to_jsonable(plan)
