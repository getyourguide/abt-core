"""``doctor.disable``: drop muted findings and flag rule ids that match nothing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from abt.doctor.llm_rules import DEEP_RULE_IDS
from abt.doctor.models import (
    ABT_PACKAGES_RULE,
    PROJECT_SCOPE,
    UNKNOWN_RESOURCE_TYPE_RULE,
    UNSET_ENV_VAR_RULE,
    DoctorFinding,
    DoctorReport,
)
from abt.doctor.registry import default_registry, discover_plugin_rules
from abt.doctor.static_rules import ensure_static_rules_registered

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest

UNKNOWN_RULE_ID = "unknown_disabled_rule"


def _known_rule_ids() -> set[str]:
    ensure_static_rules_registered()
    known = {r.rule_id for r in default_registry.rules()}
    # A plugin's id is ``rule.name`` (the DoctorRule contract); the entry-point key only locates the object.
    known.update(
        DEEP_RULE_IDS,
        (ABT_PACKAGES_RULE, UNKNOWN_RESOURCE_TYPE_RULE, UNSET_ENV_VAR_RULE),
        (rule.name for rule in discover_plugin_rules().values()),
    )
    return known


def _unknown_ids_finding(agent: str, ids: list[str]) -> DoctorFinding:
    return DoctorFinding(
        agent=agent,
        rule=UNKNOWN_RULE_ID,
        severity="warning",
        message=f"doctor.disable lists rule id(s) that match no rule: {', '.join(ids)}.",
        tip="Use an id from the rules table in the abt doctor docs; a typo mutes nothing.",
    )


def apply_suppressions(report: DoctorReport, manifest: WritableManifest) -> DoctorReport:
    """Remove findings muted by ``config.doctor.disable`` or an agent's ``doctor.disable``.

    A listed id that matches no rule becomes a warning, which is itself never suppressible: a typo
    in a project-wide list would otherwise silence nothing and say nothing.
    """
    project_ids = manifest.project_config.doctor_disable
    per_agent = {n: ar.doctor.disable for n, ar in manifest.agents.items() if ar.doctor and ar.doctor.disable}
    if not project_ids and not per_agent:
        return report

    known = _known_rule_ids()
    scopes = [(PROJECT_SCOPE, project_ids)]
    scopes += [(name, per_agent[name]) for name in report.agent_names_checked if name in per_agent]
    unknown = tuple(
        _unknown_ids_finding(scope, bad) for scope, ids in scopes if (bad := [i for i in ids if i not in known])
    )
    return report.without_disabled(per_agent, everywhere=project_ids).with_extra_findings(unknown)


__all__ = ["UNKNOWN_RULE_ID", "apply_suppressions"]
