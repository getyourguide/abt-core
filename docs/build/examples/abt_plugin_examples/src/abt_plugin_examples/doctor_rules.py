"""``abt.doctor_rules`` example: a genuinely useful project-level security check.

Runs once per project (not once per agent — plugin doctor rules get
``project_root`` + the resolved ``ProjectConfig``, not the compiled manifest).
Flags a ``profiles.yaml`` that exists but isn't excluded by ``.gitignore`` —
a real credential-leak risk, since ``profiles.yaml`` holds live API keys.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.doctor.models import DoctorFinding


class ProfilesGitignoredRule:
    name = "profiles_yaml_gitignored"
    description = "Warns if profiles.yaml exists but isn't excluded by .gitignore (credential leak risk)."

    def evaluate(self, *, project_root: Path, config: Any) -> list[DoctorFinding]:
        profiles = project_root / "profiles.yaml"
        if not profiles.is_file():
            return []
        gitignore = project_root / ".gitignore"
        patterns = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.is_file() else []
        if any(p.strip() == "profiles.yaml" for p in patterns):
            return []
        return [
            DoctorFinding(
                agent="(project)",
                rule=self.name,
                severity="error",
                message="profiles.yaml exists but is not excluded by .gitignore.",
                tip="Add 'profiles.yaml' as its own line in .gitignore — it holds live credentials.",
            )
        ]


profiles_yaml_gitignored_rule = ProfilesGitignoredRule()

__all__ = ["ProfilesGitignoredRule", "profiles_yaml_gitignored_rule"]
