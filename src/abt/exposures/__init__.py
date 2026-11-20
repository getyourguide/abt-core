"""Declarative exposures (post-run routing destinations)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from abt.context.io_config_template import ConfigPath
from abt.context.jinja_refs import io_required_var_names_from_config
from abt.exceptions import ManifestError
from abt.infra.yaml.resource_discovery import discover_yaml_resources
from abt.infra.yaml.yaml_helpers import normalize_non_empty_str_list
from abt.io_models import IoFreshness


class ExposureResource(BaseModel):
    """Serialisable exposure definition loaded from ``exposures/*.yaml``."""

    model_config = ConfigDict(frozen=True)

    unique_id: str
    name: str
    #: Dispatcher type (e.g. ``slack``, ``webhook``).
    type: str
    description: str = ""
    credentials_ns: str
    config: dict[str, Any] = Field(default_factory=dict)
    #: Paths in ``config`` that compile kept as templates (they use ``env_var()``); only these render at
    #: run time, so a ``var()`` value that looks like a template stays inert. ``None``: never compiled
    #: (built in code), every template string renders.
    deferred_config: tuple[ConfigPath, ...] | None = None
    io_required_var_names: tuple[str, ...] = Field(default_factory=tuple)
    freshness: IoFreshness = Field(default_factory=IoFreshness)
    source_path: str
    tags: list[str] = Field(default_factory=list)
    #: When true, compile does not require workflow-node linkage (CLI / ad-hoc use).
    adhoc_only: bool = False


def discover_exposures(
    exposures_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, ExposureResource]:
    """Scan ``exposures/*.y(a)ml`` into ``ExposureResource`` entries."""

    def _build(name: str, raw: dict, path: Path) -> ExposureResource:
        typ = str(raw.get("type", "")).strip()
        if not typ:
            raise ManifestError(f"Exposure '{name}' is missing required 'type'", code="E_INVALID_RESOURCE_YAML")
        creds = str(raw.get("credentials", typ)).strip() or typ
        cfg_raw = raw.get("config")
        if cfg_raw is None:
            cfg_raw = {}
        if not isinstance(cfg_raw, dict):
            raise ManifestError(
                f"Exposure '{name}' has invalid config (expected mapping)",
                code="E_INVALID_RESOURCE_YAML",
            )
        cfg = dict(cfg_raw)

        desc = str(raw.get("description", "") or "")
        freshness_raw = raw.get("freshness")
        if freshness_raw is None:
            freshness_raw = {}
        if not isinstance(freshness_raw, dict):
            raise ManifestError(
                f"Exposure '{name}' has invalid freshness (expected mapping)",
                code="E_INVALID_RESOURCE_YAML",
            )
        freshness = IoFreshness.model_validate(freshness_raw)
        tags = normalize_non_empty_str_list(raw.get("tags"), field_name="tags")
        adhoc_raw = raw.get("adhoc_only", False)
        if isinstance(adhoc_raw, bool):
            adhoc_only = adhoc_raw
        elif adhoc_raw is None:
            adhoc_only = False
        else:
            raise ManifestError(
                f"Exposure '{name}' has invalid adhoc_only (expected boolean)",
                code="E_INVALID_RESOURCE_YAML",
            )

        req_names = io_required_var_names_from_config(cfg)
        return ExposureResource(
            unique_id=f"exposure.{project_name}.{name}",
            name=name,
            type=typ,
            description=desc,
            credentials_ns=creds,
            config=cfg,
            io_required_var_names=req_names,
            freshness=freshness,
            source_path=str(path.relative_to(project_root)),
            tags=tags,
            adhoc_only=adhoc_only,
        )

    return discover_yaml_resources(
        exposures_dir,
        project_root=project_root,
        resource_label="exposure",
        build=_build,
    )


__all__ = ["ExposureResource", "discover_exposures"]
