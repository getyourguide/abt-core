"""Rule registry — single choke point for registering and listing doctor static rules."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.contracts.registry import discover_entrypoint_plugins

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.artifacts.models import AgentResource
    from abt.contracts.protocols import DoctorRule

    from .models import DoctorFinding

_PLUGIN_ENTRYPOINT_GROUP = "abt.doctor_rules"


@dataclass(frozen=True, slots=True)
class DoctorRuleContext:
    """Context passed to every static rule (full manifest for graph rules; subset controls who runs)."""

    project_root: Path
    manifest: WritableManifest
    max_delegation_depth: int = 3


DoctorStaticRule = Callable[["AgentResource", DoctorRuleContext], list["DoctorFinding"]]


@dataclass
class RegisteredStaticRule:
    """One static rule with a stable id for ordering and docs."""

    rule_id: str
    run: DoctorStaticRule


class RuleRegistry:
    """Ordered list of static rules. Add rules via :meth:`register` at import time."""

    __slots__ = ("_rules",)

    def __init__(self) -> None:
        self._rules: list[RegisteredStaticRule] = []

    def register(self, rule_id: str, fn: DoctorStaticRule) -> None:
        if any(r.rule_id == rule_id for r in self._rules):
            raise ValueError(f"Duplicate doctor rule id: {rule_id!r}")
        self._rules.append(RegisteredStaticRule(rule_id=rule_id, run=fn))

    def rules(self) -> Sequence[RegisteredStaticRule]:
        return tuple(self._rules)


default_registry = RuleRegistry()


def _is_doctor_rule_like(obj: Any) -> bool:
    # Must be an instance, not a bare class (mirrors abt.checkpoint.registry._is_backend_like):
    # an undecorated class registered as the entry point target structurally passes this
    # check too (unbound methods are still callable) but fails at call time missing `self`.
    return not isinstance(obj, type) and hasattr(obj, "evaluate") and callable(obj.evaluate)


def discover_plugin_rules() -> dict[str, DoctorRule]:
    """Load third-party ``abt.doctor_rules`` entry points (must point to an instance, not a class).

    Distinct from :data:`default_registry`: plugin rules run once per project
    (``evaluate(project_root, config)``), not once per agent — they get the
    resolved :class:`~abt.project.ProjectConfig`, not the compiled manifest.
    """
    return discover_entrypoint_plugins(_PLUGIN_ENTRYPOINT_GROUP, accept=_is_doctor_rule_like)


__all__ = [
    "DoctorRuleContext",
    "DoctorStaticRule",
    "RegisteredStaticRule",
    "RuleRegistry",
    "default_registry",
    "discover_plugin_rules",
]
