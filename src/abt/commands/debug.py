"""Shared logic for ``abt debug`` (CLI + SDK).

Preflight connectivity check — "can I actually run right now?" — modelled on
``dbt debug``. Distinct from ``abt doctor`` (which reviews *agent design* after a
full compile): ``debug`` validates the environment, project config, profile and
**live LLM connection** without compiling the manifest or spending real tokens.

Methodology copied from dbt's ``DebugTask`` (``core/dbt/task/debug.py``):

* every check returns the same value object, :class:`CheckStatus`
  (``label`` / ``state`` / ``detail`` / ``remediation``);
* :class:`CheckState` is a real enum, so the pass/fail verdict is
  ``filter(state == ERROR)`` — never string matching;
* checks are plain functions that produce a status; rendering and the exit-code
  verdict are computed *afterwards* purely from the collected statuses;
* the backend-specific probe lives on the provider layer
  (:func:`abt.llm_providers.debug_ping`, the ``select 1`` equivalent) so this
  module stays provider-agnostic.
"""

from __future__ import annotations

import platform
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from abt.profiles.models import ProfileTarget


class CheckState(StrEnum):
    """Outcome of a single preflight check (mirrors dbt's ``RunStatus`` subset)."""

    INFO = "info"  # environment banner line; never a pass/fail
    OK = "ok"
    ERROR = "error"
    SKIP = "skip"


@dataclass(frozen=True, slots=True)
class CheckStatus:
    """One check result. ``remediation`` is the fix shown in the failure summary."""

    label: str
    state: CheckState
    detail: str = ""
    remediation: str = ""


@dataclass(slots=True)
class DebugReport:
    """Collected statuses plus the derived verdict."""

    statuses: list[CheckStatus] = field(default_factory=list)

    @property
    def failures(self) -> list[CheckStatus]:
        return [s for s in self.statuses if s.state is CheckState.ERROR]

    @property
    def ok(self) -> bool:
        return not self.failures


# --- individual checks -------------------------------------------------------
# Each returns a CheckStatus (or list). No printing here — the verdict is data.


def _check_environment() -> list[CheckStatus]:
    try:
        abt_version = version("abt-core")
    except PackageNotFoundError:  # editable/source checkout without metadata
        abt_version = "unknown (source checkout)"
    py = f"{platform.python_version()} ({sys.executable})"
    return [
        CheckStatus("abt version", CheckState.INFO, abt_version),
        CheckStatus("python", CheckState.INFO, py),
        CheckStatus("platform", CheckState.INFO, platform.platform()),
    ]


def _check_project(root: Path) -> CheckStatus:
    from abt.project import ProjectConfig

    abt_yaml = root / "abt.yaml"
    if not abt_yaml.is_file():
        return CheckStatus(
            "project (abt.yaml)",
            CheckState.ERROR,
            "not found",
            f"No abt.yaml at {abt_yaml}. Run `abt init` or pass --project-root.",
        )
    try:
        ProjectConfig.from_abt_yaml(root)
    except Exception as exc:
        return CheckStatus(
            "project (abt.yaml)",
            CheckState.ERROR,
            "invalid",
            f"abt.yaml failed to load: {exc}",
        )
    return CheckStatus("project (abt.yaml)", CheckState.OK, str(abt_yaml))


def _check_profile(
    root: Path,
    *,
    profiles_dir: str | None,
    target: str | None,
) -> tuple[CheckStatus, ProfileTarget | None]:
    """Locate + resolve the profile. Returns (status, ProfileTarget | None).

    Publishes the profile ``env:`` block so the connection probe sees the same
    credentials a real run would (e.g. ``AWS_PROFILE`` for Bedrock).

    ``load_profile`` is the single choke point for file-vs-env precedence (a
    ``profiles.yaml`` target always wins over ``ABT_TARGET__<target>__*`` env
    vars); ``find_profiles_path`` is only consulted here for a friendlier
    "where did this come from" label, never to gate success or failure.

    ``load_profile`` only *logs* a warning when env vars are shadowed by the
    file — this command wires no log capture and has no ``--debug`` flag, so
    that warning would otherwise never reach the user. Re-check the same
    condition here and fold it into the printed detail instead.
    """
    from abt.profiles import load_profile
    from abt.profiles.env_loader import env_target_matches
    from abt.profiles.loader import find_profiles_path

    try:
        path: Path | None = find_profiles_path(root, profiles_dir)
    except FileNotFoundError:
        path = None

    try:
        profile = load_profile(root, profiles_dir=profiles_dir, target=target, publish_env=True)
    except FileNotFoundError as exc:
        return (
            CheckStatus(
                "profiles.yaml",
                CheckState.ERROR,
                "not found",
                str(exc),
            ),
            None,
        )
    except Exception as exc:
        where = str(path) if path else f"ABT_TARGET__{(target or '').upper()}__*"
        detail = str(exc) if str(exc).startswith(where) else f"{where}: {exc}"
        return (
            CheckStatus(
                "profile / target",
                CheckState.ERROR,
                "unresolved",
                detail,
            ),
            None,
        )
    tgt = profile.target_name or target or "(default target)"
    where = str(path) if path else "environment variables"
    detail = f"{where} → target {tgt}, model {profile.model_id}"
    if path and target and env_target_matches(target):
        detail += f" (ABT_TARGET__{target.upper()}__* env vars also set but ignored — profiles.yaml wins)"
    return CheckStatus("profile / target", CheckState.OK, detail), profile


def _check_connection(profile: ProfileTarget | None) -> CheckStatus:
    if profile is None:
        return CheckStatus("LLM connection", CheckState.SKIP, "skipped (no profile)")
    from abt.llm_providers import debug_ping

    err = debug_ping(profile)
    if err is None:
        return CheckStatus("LLM connection", CheckState.OK, f"reached {profile.model_id}")
    return CheckStatus(
        "LLM connection",
        CheckState.ERROR,
        "unreachable",
        f"Could not reach {profile.model_id}: {err}",
    )


# --- orchestration -----------------------------------------------------------


def run_debug(
    project_root: str | Path,
    *,
    profiles_dir: str | None = None,
    target: str | None = None,
    connection_only: bool = False,
) -> DebugReport:
    """Run preflight checks and return a :class:`DebugReport`.

    *connection_only* mirrors ``dbt debug --connection``: resolve the profile and
    test the live LLM connection, skipping the environment/project checks.
    """
    root = Path(project_root).resolve()
    report = DebugReport()

    if not connection_only:
        report.statuses.extend(_check_environment())
        report.statuses.append(_check_project(root))

    profile_status, profile = _check_profile(root, profiles_dir=profiles_dir, target=target)
    report.statuses.append(profile_status)
    report.statuses.append(_check_connection(profile))
    return report


__all__ = ["CheckState", "CheckStatus", "DebugReport", "run_debug"]
