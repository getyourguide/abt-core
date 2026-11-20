"""Schema for abt_loom.yaml — cross-project agent registry."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ManifestSource(BaseModel):
    """Remote manifest source (S3, HTTP, etc.)."""

    model_config = ConfigDict(extra="forbid")

    type: str
    config: dict[str, Any] = Field(default_factory=dict)


class RemoteAuth(BaseModel):
    """Auth config for calling a remote (``mode: remote``) upstream's invoke API."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["bearer"] = "bearer"
    #: Name of the env var holding the bearer token. Resolved at RUNTIME (never
    #: interpolated into the manifest) so no secret is written to the build artifact.
    token_env: str | None = None


class ProjectEntry(BaseModel):
    """One project in the loom registry."""

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str | None = None
    manifest: str | ManifestSource
    include: list[str] | None = None
    exclude: list[str] | None = None
    optional: bool = False
    staleness_threshold_days: int = 7
    #: ``import`` (default) injects the upstream agent into the local DAG and runs it here.
    #: ``remote`` synthesises an HTTP tool that calls the producer's ``abt watch consume --serve-api``.
    mode: Literal["import", "remote"] = "import"
    #: Base URL of the producer's invoke API. Required when ``mode: remote``.
    endpoint: str | None = None
    #: Bearer auth for the producer. See :class:`RemoteAuth` — ``token_env`` names an env
    #: var read directly at call time, not templated here.
    auth: RemoteAuth | None = None
    #: Max seconds the consumer waits for a remote call (submit + poll) before giving
    #: up. ``None`` uses the built-in default (600s). Only meaningful for ``mode: remote``.
    timeout_seconds: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _remote_requires_endpoint(self) -> ProjectEntry:
        if self.mode == "remote" and not self.endpoint:
            raise ValueError(f"Project '{self.name}': mode='remote' requires an 'endpoint'.")
        return self


class LoomConfig(BaseModel):
    """Parsed abt_loom.yaml."""

    model_config = ConfigDict(extra="forbid")

    projects: list[ProjectEntry] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> LoomConfig:
        names = [p.name for p in self.projects]
        dupes = [n for n in names if names.count(n) > 1]
        if dupes:
            raise ValueError(f"Duplicate project names in abt_loom.yaml: {sorted(set(dupes))}")
        return self


def find_loom_config(start: Path) -> Path | None:
    """Walk up from start to find abt_loom.yaml."""
    current = start.resolve()
    for _ in range(20):
        candidate = current / "abt_loom.yaml"
        if candidate.is_file():
            return candidate
        parent = current.parent
        if parent == current:
            break
        current = parent
    return None


def load_loom_config(path: Path) -> LoomConfig:
    """Parse abt_loom.yaml from disk. Supports ``{{ env_var(...) }}`` calls."""
    from abt.secrets import deep_resolve

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"abt_loom.yaml must be a YAML mapping, got {type(data).__name__}")
    data = deep_resolve(data)
    return LoomConfig.model_validate(data)
