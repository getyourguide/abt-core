"""Data models for ``abt doctor`` health checks."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace

#: ``DoctorFinding.agent`` for findings about the project rather than one agent.
PROJECT_SCOPE = "(project)"
#: Rule ids reported outside the per-agent registry; ``doctor.disable`` may name them.
ABT_PACKAGES_RULE = "abt_packages_yml"
UNKNOWN_RESOURCE_TYPE_RULE = "unknown_resource_type"
PROMPT_REVIEW_RULE = "llm_prompt_review"
JUDGE_SAME_MODEL_RULE = "llm_judge_same_model"
#: Finding for an agent whose ``env_var()`` names an unset variable; that agent was not fully checked.
UNSET_ENV_VAR_RULE = "unset_env_var"

_SEVERITY_RANK: dict[str, int] = {"info": 1, "warning": 2, "error": 3}


@dataclass(frozen=True, slots=True)
class DoctorFinding:
    """One issue reported by a doctor rule."""

    agent: str
    rule: str
    severity: str  # "error" | "warning" | "info"
    message: str
    tip: str = ""
    #: When True, render with the DEEP (LLM) styling in the reporter.
    from_llm: bool = False
    #: The one thing a project-scoped finding is about (a resource name), so a baseline records it alone.
    subject: str = ""

    @property
    def baseline_key(self) -> tuple[str, str]:
        return (f"{self.agent}:{self.subject}" if self.subject else self.agent, self.rule)


@dataclass(frozen=True, slots=True)
class DoctorReport:
    """Aggregated output of all doctor rules."""

    findings: tuple[DoctorFinding, ...]
    agents_checked: int
    #: Sorted agent names that were included in this run (for OK-line collapse).
    agent_names_checked: tuple[str, ...] = ()
    #: Findings dropped through ``doctor.disable``; kept so a muted check leaves a trace.
    muted: tuple[DoctorFinding, ...] = ()
    #: Agents whose rules could not run (an ``env_var()`` they need is unset); they were not fully checked.
    unchecked_agents: tuple[str, ...] = ()

    @property
    def suppressed(self) -> int:
        return len(self.muted)

    @property
    def incomplete(self) -> bool:
        """Whether the run could not check the project: an agent could not be checked, or no agent was checked."""
        return bool(self.unchecked_agents) or self.agents_checked == 0

    def count_at_or_above(self, threshold: str, *, baselined: frozenset[tuple[str, str]] = frozenset()) -> int:
        """Findings at *threshold* severity or worse (``error`` > ``warning`` > ``info``), minus *baselined*."""
        reached = _SEVERITY_RANK[threshold]
        return sum(
            1 for f in self.findings if _SEVERITY_RANK.get(f.severity, 0) >= reached and f.baseline_key not in baselined
        )

    def without_disabled(
        self,
        disabled_by_agent: Mapping[str, Collection[str]],
        *,
        everywhere: Collection[str] = (),
    ) -> DoctorReport:
        """Drop findings whose rule is in *everywhere*, or in the per-agent list of the agent they belong to."""

        def is_muted(f: DoctorFinding) -> bool:
            return f.rule in everywhere or f.rule in disabled_by_agent.get(f.agent, ())

        kept = tuple(f for f in self.findings if not is_muted(f))
        muted = tuple(f for f in self.findings if is_muted(f))
        return replace(self, findings=kept, muted=self.muted + muted)

    def with_extra_findings(self, extra: tuple[DoctorFinding, ...]) -> DoctorReport:
        if not extra:
            return self
        return replace(self, findings=self.findings + extra)


__all__ = [
    "ABT_PACKAGES_RULE",
    "JUDGE_SAME_MODEL_RULE",
    "PROJECT_SCOPE",
    "PROMPT_REVIEW_RULE",
    "UNKNOWN_RESOURCE_TYPE_RULE",
    "DoctorFinding",
    "DoctorReport",
]
