"""Run doctor rules over a compiled manifest."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from abt.context.namespace import EnvVarError
from abt.contracts import DoctorAgent
from abt.doctor.models import UNSET_ENV_VAR_RULE, DoctorFinding, DoctorReport
from abt.doctor.registry import DoctorRuleContext, RuleRegistry, default_registry, discover_plugin_rules
from abt.doctor.static_rules import ensure_static_rules_registered
from abt.log import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from abt.artifacts import WritableManifest
    from abt.artifacts.models import AgentResource

logger = get_logger(__name__)


def _unset_env_var_message(agent: str, exc: EnvVarError) -> str:
    """One line naming the agent and variable, with the two ways to fix it."""
    if exc.variable is None:
        return f"agent {agent!r}: {exc}"
    var = exc.variable
    return (
        f"agent {agent!r}: environment variable {var!r} is not set. Set it in the environment, "
        f"or give a default in the agent's middleware: {{{{ env_var('{var}', '<default>') }}}}"
    )


class DoctorEngine:
    """Executes static health checks for each selected agent using the rule registry."""

    def __init__(
        self,
        *,
        project_root: Path,
        registry: RuleRegistry | None = None,
        max_delegation_depth: int = 3,
    ) -> None:
        ensure_static_rules_registered()
        self._root = project_root.resolve()
        self._registry = registry or default_registry
        self._max_delegation_depth = max_delegation_depth

    def run(
        self,
        manifest: WritableManifest,
        *,
        agent_names: frozenset[str] | None = None,
    ) -> DoctorReport:
        """Run all registered static rules.

        *agent_names*, when set, limits which agents are checked; *manifest* is always the
        full compiled manifest (graph rules see the complete ``activates`` graph).
        """
        # Not-compiled agents (from a selective `-s` compile) carry no rendered prompt and no
        # resolved middleware, so rules that reconstruct an AgentNode cannot run on them. They
        # were absent from the manifest entirely before manifests became complete, so skipping
        # keeps doctor's behaviour on a partial manifest unchanged.
        agents_dict = {n: ar for n, ar in manifest.agents.items() if ar.is_runnable}
        if agent_names is not None:
            to_check = [agents_dict[n] for n in sorted(agent_names) if n in agents_dict]
        else:
            to_check = sorted(agents_dict.values(), key=lambda a: a.name)

        ctx = DoctorRuleContext(
            project_root=self._root,
            manifest=manifest,
            max_delegation_depth=self._max_delegation_depth,
        )

        findings: list[DoctorFinding] = []
        unchecked: list[str] = []
        for ar in to_check:
            env_messages: set[str] = set()
            for reg_rule in self._registry.rules():
                try:
                    findings.extend(reg_rule.run(ar, ctx))
                except EnvVarError as exc:
                    if exc.variable is None:
                        # Bad type or default, not a missing variable: a config error that must still fail loudly.
                        raise
                    # Rules resolve middleware, so one unset variable fails several rules with the same
                    # message; report it once per agent and keep checking the other agents.
                    if ar.name not in unchecked:
                        unchecked.append(ar.name)
                    if str(exc) in env_messages:
                        continue
                    env_messages.add(str(exc))
                    findings.append(
                        DoctorFinding(
                            agent=ar.name,
                            rule=UNSET_ENV_VAR_RULE,
                            severity="error",
                            message=_unset_env_var_message(ar.name, exc),
                        )
                    )
        findings.extend(self._run_plugin_rules(manifest, to_check))

        names = tuple(a.name for a in to_check)
        return DoctorReport(
            findings=tuple(findings),
            agents_checked=len(to_check),
            agent_names_checked=names,
            unchecked_agents=tuple(unchecked),
        )

    def _run_plugin_rules(self, manifest: WritableManifest, checked: Sequence[AgentResource]) -> list[DoctorFinding]:
        """Run third-party ``abt.doctor_rules`` entry points once per project.

        A rule that defines ``evaluate_selected`` gets only the agents being checked, so ``-s`` and
        ``--tag`` narrow it like they narrow the built-in rules; any other rule keeps ``evaluate``.
        """
        plugin_rules = discover_plugin_rules()
        if not plugin_rules:
            return []

        config = manifest.project_config
        agents = tuple(
            DoctorAgent(name=ar.name, source_path=Path(ar.source_path), body=ar.raw_system_prompt) for ar in checked
        )
        findings: list[DoctorFinding] = []
        for rule_name, rule in plugin_rules.items():
            try:
                # By method, not isinstance: a runtime Protocol also demands `name`/`description`, and a rule
                # missing either would silently fall back to `evaluate` and go inert.
                hook = getattr(rule, "evaluate_selected", None)
                if callable(hook):
                    result = hook(project_root=self._root, config=config, agents=agents)
                else:
                    result = rule.evaluate(project_root=self._root, config=config)
            except Exception:
                logger.exception("Doctor rule plugin %r failed", rule_name)
                continue
            findings.extend(result or ())
        return findings


__all__ = ["DoctorEngine"]
