"""Load ``profiles.yaml``: staged workflow (load → resolve credentials → optional env publish)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from abt.exceptions import ProfileError
from abt.profiles.env_loader import env_target_matches, load_target_from_env
from abt.profiles.loader import ProfileLoader, RawProfileTarget, find_profiles_path
from abt.profiles.models import ProfileTarget
from abt.profiles.publisher import EnvPublisher, publish_profile_env_vars
from abt.profiles.resolver import CredentialResolver

logger = logging.getLogger(__name__)

# Tests patch ``abt.profiles._publish_env``; keep this name bound to the same implementation.
_publish_env = publish_profile_env_vars

__all__ = [
    "CredentialResolver",
    "EnvPublisher",
    "ProfileLoader",
    "ProfileTarget",
    "RawProfileTarget",
    "find_profiles_path",
    "load_profile",
    "load_profile_from_dict",
]


def load_profile_from_dict(
    output_block: dict[str, Any],
    *,
    publish_env: bool = True,
    required_namespaces: frozenset[str] | None = None,
    required_env_vars: frozenset[str] | None = None,
) -> ProfileTarget:
    """Resolve an in-memory output block (same shape as ``profiles.yaml`` ``outputs.<name>``).

    Runs through :class:`CredentialResolver` so ``{{ env_var(...) }}`` calls behave like
    file-backed profiles. *required_namespaces*/*required_env_vars* scope credential
    resolution the same way as :func:`load_profile` — see there for details.
    """
    raw = RawProfileTarget(
        profile_name="<inline>",
        target_name="",
        output_block=dict(output_block),
    )
    profile = CredentialResolver().resolve(
        raw,
        required_namespaces=required_namespaces,
        required_env_vars=required_env_vars,
    )
    if publish_env:
        _publish_env(profile.env)
    return profile


def load_profile(
    project_root: str | Path,
    *,
    profiles_dir: Path | str | None = None,
    target: str | None = None,
    profile_name: str | None = None,
    publish_env: bool = True,
    required_namespaces: frozenset[str] | None = None,
    required_env_vars: frozenset[str] | None = None,
) -> ProfileTarget:
    """Load the active target from ``profiles.yaml`` into a :class:`ProfileTarget`.

    Workflow: :class:`ProfileLoader` → :class:`CredentialResolver` → optional
    :class:`EnvPublisher` / :func:`_publish_env`.

    When *publish_env* is ``True`` (default), keys from the profile's ``env:`` block are
    written to :data:`os.environ` so the CLI and child processes see the same credentials as a
    shell would. SDK callers that want process isolation should pass ``publish_env=False`` and
    read credentials only from the returned :class:`ProfileTarget`.

    *required_namespaces*/*required_env_vars* restrict ``credentials:``/``env:``
    resolution to what a specific compile selector needs (see
    :func:`~abt.artifacts.compile_workflow.required_scope.compute_required_scope_for_selector`).
    ``None`` (default) resolves everything, exactly as before these params existed.
    """
    root = Path(project_root).resolve()
    try:
        raw = ProfileLoader().load(
            root,
            profiles_dir=profiles_dir,
            target=target,
            profile_name=profile_name,
        )
    except (FileNotFoundError, ProfileError) as exc:
        if isinstance(exc, ProfileError) and exc.code != "E_PROFILE_TARGET_NOT_FOUND":
            raise
        env_raw = load_target_from_env(target) if target else None
        if env_raw is None:
            raise
        raw = env_raw
    else:
        if target and env_target_matches(target):
            logger.warning(
                "Target %r resolved from profiles.yaml; ABT_TARGET__%s__* env vars are "
                "set but ignored (profiles.yaml takes precedence).",
                target,
                target.upper(),
            )
    profile = CredentialResolver().resolve(
        raw,
        required_namespaces=required_namespaces,
        required_env_vars=required_env_vars,
    )
    if publish_env:
        _publish_env(profile.env)
    return profile
