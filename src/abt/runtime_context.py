"""Process-wide active profile and project config (set by AgentBuildTool or CLI)."""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.exceptions import ProfileError, ProjectConfigError
from abt.log import get_logger
from abt.profiles._context import _active_profile, get_profile
from abt.profiles.loader import ProfilesDirMissingError
from abt.profiles.models import ProfileTarget

if TYPE_CHECKING:
    from abt.project import ProjectConfig

logger = get_logger(__name__)

_active_project_config: contextvars.ContextVar[ProjectConfig | None] = contextvars.ContextVar(
    "abt_active_project_config",
    default=None,
)


def set_runtime(profile: ProfileTarget, project_config: ProjectConfig) -> None:
    _active_profile.set(profile)
    _active_project_config.set(project_config)


def bind_project_config(project_config: ProjectConfig) -> None:
    """Rebind the active project config (bootstrap: swap the pre-compile parse for the manifest's)."""
    _active_project_config.set(project_config)


@contextmanager
def project_config_scope(project_config: ProjectConfig) -> Iterator[None]:
    """Bind *project_config* as the active project config for the block, then restore the previous one."""
    token = _active_project_config.set(project_config)
    try:
        yield
    finally:
        _active_project_config.reset(token)


def reset_runtime() -> None:
    _active_profile.set(None)
    _active_project_config.set(None)


# Re-export so existing callers of ``from abt.runtime_context import get_profile`` keep working.
__all__ = [
    "activate_project",
    "active_project_config_or_none",
    "bind_project_config",
    "get_profile",
    "get_project_config",
    "project_config_scope",
    "reset_runtime",
    "safe_activate_project",
    "set_runtime",
]


def active_project_config_or_none() -> ProjectConfig | None:
    """The bound project config, or ``None`` outside an activated project."""
    return _active_project_config.get()


def get_project_config() -> ProjectConfig:
    cfg = _active_project_config.get()
    if cfg is None:
        raise ProjectConfigError(
            "No active project config. Call activate_project(...) or initialize AgentBuildTool(project_root=...), "
            "or set_runtime() with the manifest's project_config.",
            code="E_NO_PROJECT_CONFIG",
        )
    return cfg


def activate_project(
    project_root: str | Path,
    *,
    profiles_dir: Path | str | None = None,
    target: str | None = None,
    publish_profile_env: bool = True,
    profile: dict[str, Any] | ProfileTarget | None = None,
    required_namespaces: frozenset[str] | None = None,
    required_env_vars: frozenset[str] | None = None,
    project_config: ProjectConfig | None = None,
    cli_vars: dict[str, Any] | None = None,
) -> ProfileTarget:
    """Load ``profiles.yaml``, set the active profile and project config, and return the profile.

    *project_config* should be the compiled ``manifest.project_config`` whenever a manifest
    exists (runtime); ``None`` parses ``abt.yaml`` (pre-compile bootstrap only).

    When *profile* is a dict, it is treated like a single ``outputs.<target>`` block from
    ``profiles.yaml`` and resolved via :func:`~abt.profiles.load_profile_from_dict`.
    When *profile* is a :class:`~abt.profiles.models.ProfileTarget`, it is used as-is.
    When *profile* is ``None`` (default), the profile is loaded from disk.

    When *publish_profile_env* is ``True`` (default), profile ``env:`` entries are written to
    :data:`os.environ`. Pass ``False`` for programmatic / SDK use to avoid cross-project
    leakage (credentials remain on the active :class:`~abt.profiles.ProfileTarget` from
    :func:`get_profile`).

    *required_namespaces*/*required_env_vars* scope ``credentials:``/``env:`` resolution
    to a specific compile selector's needs (see
    :func:`~abt.artifacts.compile_workflow.required_scope.compute_required_scope_for_selector`);
    ``None`` (default) resolves everything, same as before these params existed. Ignored
    when *profile* is already a :class:`~abt.profiles.models.ProfileTarget` (nothing left
    to resolve).
    """
    import os

    from abt.profiles import load_profile, load_profile_from_dict
    from abt.project import ProjectConfig

    # Use ``.absolute()`` (not ``.resolve()``) so a symlinked project root stays logical.
    # git-sync (GITSYNC_LINK) exposes a stable symlink that it atomically repoints on each
    # new commit; resolving it here would pin every cached path to the worktree present at
    # startup and ENOENT after the first rotation. Keeping the logical path lets each
    # filesystem access follow the live symlink.
    root = Path(project_root).absolute()
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    if project_config is None:
        project_config = ProjectConfig.from_abt_yaml(root, cli_vars=cli_vars)
    if profile is None:
        loaded = load_profile(
            root,
            profiles_dir=profiles_dir,
            target=target,
            publish_env=publish_profile_env,
            required_namespaces=required_namespaces,
            required_env_vars=required_env_vars,
        )
    elif isinstance(profile, ProfileTarget):
        loaded = profile
        if publish_profile_env:
            from abt.profiles import _publish_env

            _publish_env(loaded.env)
    else:
        loaded = load_profile_from_dict(
            profile,
            publish_env=publish_profile_env,
            required_namespaces=required_namespaces,
            required_env_vars=required_env_vars,
        )
    set_runtime(loaded, project_config)
    return loaded


def safe_activate_project(
    project_root: str | Path,
    *,
    profiles_dir: Path | str | None = None,
    target: str | None = None,
    publish_profile_env: bool = True,
    profile: dict[str, Any] | ProfileTarget | None = None,
    required_namespaces: frozenset[str] | None = None,
    required_env_vars: frozenset[str] | None = None,
    project_config: ProjectConfig | None = None,
    cli_vars: dict[str, Any] | None = None,
) -> ProfileTarget | None:
    """Like :func:`activate_project` but log at debug and continue if profiles are missing.

    Used by compile/list/bootstrap paths where profiles are optional. When *profile* is set,
    disk discovery is skipped and failures are not swallowed (callers pass a known-good block).

    Also skips when a fallback ``profiles.yaml`` (for example under ``~/.abt``) exists but does
    not match this project's ``abt.yaml`` ``profile:`` key — that raises
    :class:`~abt.exceptions.ProfileError`, which must not break compile on CI or shared runners.
    """
    if profile is not None:
        return activate_project(
            project_root,
            profiles_dir=profiles_dir,
            target=target,
            publish_profile_env=publish_profile_env,
            profile=profile,
            required_namespaces=required_namespaces,
            required_env_vars=required_env_vars,
            project_config=project_config,
            cli_vars=cli_vars,
        )
    try:
        return activate_project(
            project_root,
            profiles_dir=profiles_dir,
            target=target,
            publish_profile_env=publish_profile_env,
            required_namespaces=required_namespaces,
            required_env_vars=required_env_vars,
            project_config=project_config,
            cli_vars=cli_vars,
        )
    except (FileNotFoundError, ValueError, ProfileError) as exc:
        # Profiles are optional by default, but an explicit --profiles-dir with no profiles.yaml is a typo.
        if isinstance(exc, ProfilesDirMissingError):
            raise ProfileError(str(exc), code="E_PROFILES_DIR_MISSING") from exc
        # A profiles.yaml that exists but cannot be parsed is a typo to fix, not an absent optional file.
        if isinstance(exc, ProfileError) and exc.code == "E_INVALID_PROFILES_YAML":
            raise
        logger.debug(
            "activate_project skipped or failed (profiles optional for some commands): %s",
            exc,
        )
