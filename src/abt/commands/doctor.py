"""Shared logic for ``abt doctor`` (CLI + SDK)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from abt.doctor.engine import DoctorEngine
from abt.doctor.filters import resolve_doctor_agent_names
from abt.doctor.llm_rules import collect_deep_findings
from abt.doctor.models import ABT_PACKAGES_RULE, PROJECT_SCOPE, DoctorFinding, DoctorReport
from abt.doctor.resource_types import unknown_type_findings
from abt.doctor.suppression import apply_suppressions
from abt.packages.spec import load_abt_packages_spec

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest


async def doctor_project(
    project_root: str | Path,
    manifest: WritableManifest,
    *,
    deep: bool = False,
    max_delegation_depth: int = 3,
    filter_tag: str | None = None,
) -> DoctorReport:
    """Compile must already have run; *manifest* is the writable manifest to inspect.

    *filter_tag* narrows which agents are checked (post-compile); the full
    *manifest* is still passed to the engine for graph-aware rules.

    When *deep* is True, the active profile must be available (credentials) and
    ``ProjectConfig.judge_model_id`` (or profile default) is used for review.
    """
    root = Path(project_root).resolve()
    extra_pkg: tuple[DoctorFinding, ...] = ()
    if (root / "abt_packages.yml").is_file():
        try:
            load_abt_packages_spec(root)
        except ValueError as exc:
            extra_pkg = (
                DoctorFinding(
                    agent=PROJECT_SCOPE,
                    rule=ABT_PACKAGES_RULE,
                    severity="warning",
                    message=str(exc),
                    tip="Fix abt_packages.yml syntax or remove the file.",
                ),
            )
    agent_names = resolve_doctor_agent_names(
        manifest,
        filter_tag=filter_tag,
    )
    engine = DoctorEngine(project_root=root, max_delegation_depth=max_delegation_depth)
    report = engine.run(manifest, agent_names=agent_names)
    report = report.with_extra_findings(extra_pkg + unknown_type_findings(manifest, root))

    if not deep:
        return apply_suppressions(report, manifest)

    pc = manifest.project_config
    # Same scope as the static rules: agents a selective compile left unrendered have no prompt to review.
    runnable = {n: ar for n, ar in manifest.agents.items() if ar.is_runnable}
    if agent_names is not None:
        agents_list = [runnable[n] for n in sorted(agent_names) if n in runnable]
    else:
        agents_list = sorted(runnable.values(), key=lambda a: a.name)
    extra = await collect_deep_findings(agents_list, project_config=pc)
    return apply_suppressions(report.with_extra_findings(extra), manifest)


__all__ = ["doctor_project"]
