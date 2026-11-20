"""Optional adapter: publish profile ``env:`` map to :data:`os.environ`."""

from __future__ import annotations

import os

from abt.profiles.models import ProfileTarget


def publish_profile_env_vars(env: dict[str, str]) -> None:
    """Merge *env* into :data:`os.environ` (skip empty values)."""
    for k, v in env.items():
        if v:
            os.environ[k] = v


class EnvPublisher:
    """CLI-oriented step: merge profile ``env`` into :data:`os.environ` for subprocesses."""

    def publish(self, profile: ProfileTarget) -> None:
        publish_profile_env_vars(profile.env)
