"""Pure I/O: locate ``profiles.yaml`` and select profile + target block."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from abt.exceptions import ProfileError


@dataclass(frozen=True, slots=True)
class RawProfileTarget:
    """One selected ``outputs.<target>`` block from ``profiles.yaml`` (unresolved secrets)."""

    profile_name: str
    target_name: str
    output_block: dict[str, Any]


class ProfilesDirMissingError(FileNotFoundError):
    """An explicit ``--profiles-dir`` holds no ``profiles.yaml``.

    A distinct type so callers that tolerate a missing profile can still fail on this one without
    guessing from the message or relabelling an unrelated ``FileNotFoundError``.
    """


def _profiles_candidates(project_root: Path, profiles_dir: Path | str | None) -> list[Path]:
    seen: set[Path] = set()
    out: list[Path] = []
    for base in (
        Path(profiles_dir).expanduser().resolve() if profiles_dir else None,
        Path(os.environ["ABT_PROFILES_DIR"]).expanduser().resolve() if os.environ.get("ABT_PROFILES_DIR") else None,
        project_root.resolve(),
        Path.home() / ".abt",
    ):
        if base is None:
            continue
        base = base.expanduser().resolve()
        p = (base / "profiles.yaml").resolve()
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def find_profiles_path(project_root: Path, profiles_dir: Path | str | None = None) -> Path:
    if profiles_dir:
        # An explicit directory is a statement of intent: falling through to another
        # profiles.yaml would run against credentials the caller did not choose.
        explicit = Path(profiles_dir).expanduser().resolve() / "profiles.yaml"
        if not explicit.is_file():
            raise ProfilesDirMissingError(f"No profiles.yaml found in --profiles-dir: {explicit}")
        return explicit
    candidates = _profiles_candidates(project_root, profiles_dir)
    for p in candidates:
        if p.is_file():
            return p
    searched = ", ".join(str(p) for p in candidates)
    raise FileNotFoundError(
        f"No profiles.yaml found. Searched: {searched}. "
        "Create one with `abt init` (or copy a profiles.yaml into the project root), "
        "or point to it with --profiles-dir / ABT_PROFILES_DIR."
    )


def _yaml_error_location(exc: yaml.YAMLError) -> str:
    """``invalid YAML at line L, column C: problem`` (PyYAML marks are 0-based and name no file)."""
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc)
    if mark is None:
        return f"invalid YAML: {problem}"
    return f"invalid YAML at line {mark.line + 1}, column {mark.column + 1}: {problem}"


class ProfileLoader:
    """Read ``profiles.yaml`` and return the selected raw target block (no secret resolution)."""

    def load(
        self,
        project_root: Path,
        *,
        profiles_dir: Path | str | None = None,
        target: str | None = None,
        profile_name: str | None = None,
    ) -> RawProfileTarget:
        from abt.project import _load_abt_yaml

        root = project_root.resolve()
        cfg = _load_abt_yaml(root)
        path = find_profiles_path(root, profiles_dir)
        try:
            raw_profiles = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ProfileError(f"{path}: {_yaml_error_location(exc)}", code="E_INVALID_PROFILES_YAML") from exc
        if not isinstance(raw_profiles, dict):
            raise ProfileError(
                f"profiles file top-level must be a mapping, got {type(raw_profiles).__name__}",
                code="E_PROFILES_TOP_LEVEL",
            )

        pname = profile_name or (str(cfg["profile"]).strip() if isinstance(cfg.get("profile"), str) else "")
        if not pname:
            keys = [k for k in raw_profiles if isinstance(k, str) and not k.startswith("_")]
            if not keys:
                raise ProfileError(
                    "profiles file has no profile keys and abt.yaml has no profile: name",
                    code="E_PROFILE_MISSING",
                )
            pname = sorted(keys)[0]

        block = raw_profiles.get(pname)
        if not isinstance(block, dict):
            raise ProfileError(
                f"Profile {pname!r} not found in {path}. Available: {sorted(raw_profiles)}",
                code="E_PROFILE_NOT_FOUND",
            )

        default_target = block.get("target")
        if not isinstance(default_target, str) or not default_target.strip():
            raise ProfileError(
                f"Profile {pname!r} must set target: <name>",
                code="E_PROFILE_NO_TARGET",
            )
        outputs = block.get("outputs")
        if not isinstance(outputs, dict):
            raise ProfileError(
                f"Profile {pname!r} must have outputs: mapping",
                code="E_PROFILE_NO_OUTPUTS",
            )

        sel = (target or default_target).strip()
        out_block = outputs.get(sel)
        if not isinstance(out_block, dict):
            raise ProfileError(
                f"Target {sel!r} not found under profile {pname!r}. Available: {sorted(outputs)}",
                code="E_PROFILE_TARGET_NOT_FOUND",
            )

        providers_block = block.get("providers")
        if isinstance(providers_block, dict):
            out_block = dict(out_block)
            out_block["_providers_raw"] = providers_block

        return RawProfileTarget(
            profile_name=pname,
            target_name=sel,
            output_block=dict(out_block),
        )
