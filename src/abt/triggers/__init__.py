"""Standalone trigger resources for ``abt watch`` event-driven dispatch.

Promoted from the inline workflow ``trigger:`` block to a standalone, referenced-by-name
directory — symmetric with ``sources/`` and ``exposures/`` (see the workflows-removal
execution plan). ``enabled: bool = False`` by default:
a trigger is a net-new artifact, so defaulting off costs nothing and is safe-by-default.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from abt.exceptions import ManifestError
from abt.infra.yaml.resource_discovery import discover_yaml_resources
from abt.infra.yaml.yaml_helpers import normalize_non_empty_str_list


class TriggerResource(BaseModel):
    """Serialisable trigger definition loaded from ``triggers/*.yaml``.

    Holds the reusable connection skeleton only — ``{{ event.* }}`` -> run-var binding lives
    at the workflow's ``trigger:`` ref site (``trigger: {name: {vars: {...}}}``), never here.
    """

    model_config = ConfigDict(frozen=True)

    unique_id: str  # "trigger.<project>.<name>"
    name: str
    type: str
    description: str = ""
    credentials_ns: str
    config: dict[str, Any] = Field(default_factory=dict)
    filter: dict[str, Any] = Field(default_factory=dict)
    #: Dormant by default — ``watch produce``/``watch run --all`` skip disabled triggers;
    #: ``watch list`` shows the state. Hand-armed per project.
    enabled: bool = False
    source_path: str
    tags: list[str] = Field(default_factory=list)


def discover_triggers(
    triggers_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, TriggerResource]:
    """Scan ``triggers/*.y(a)ml`` into ``TriggerResource`` entries."""

    def _build(name: str, raw: dict, path: Path) -> TriggerResource:
        typ = str(raw.get("type", "")).strip()
        if not typ:
            raise ManifestError(f"Trigger '{name}' is missing required 'type'", code="E_INVALID_RESOURCE_YAML")
        creds = str(raw.get("credentials", typ)).strip() or typ
        desc = str(raw.get("description", "") or "")
        cfg = raw.get("config")
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ManifestError(
                f"Trigger '{name}' has invalid config (expected mapping)", code="E_INVALID_RESOURCE_YAML"
            )
        filt = raw.get("filter")
        if filt is None:
            filt = {}
        if not isinstance(filt, dict):
            raise ManifestError(
                f"Trigger '{name}' has invalid filter (expected mapping)", code="E_INVALID_RESOURCE_YAML"
            )
        if typ == "slack":
            # Credential-free, type-specific filter checks (e.g. ignore_bots/ignore_humans
            # conflicting, malformed ignore_users entries) run here so a bad config fails
            # `abt compile` itself, rather than only at `abt watch run/produce` start.
            # Imports from `abt.infra` (not `abt.watch`, which already imports
            # `abt.triggers` at runtime) to avoid a package-level import cycle.
            from abt.infra.slack_filter_validation import validate_slack_filter

            try:
                validate_slack_filter(filt, events=cfg.get("events"))
            except ValueError as e:
                raise ManifestError(f"Trigger '{name}' has invalid filter: {e}", code="E_INVALID_RESOURCE_YAML") from e
        enabled_raw = raw.get("enabled", False)
        if not isinstance(enabled_raw, bool):
            raise ManifestError(
                f"Trigger '{name}' has invalid enabled (expected boolean)", code="E_INVALID_RESOURCE_YAML"
            )
        tags = normalize_non_empty_str_list(raw.get("tags"), field_name="tags")
        return TriggerResource(
            unique_id=f"trigger.{project_name}.{name}",
            name=name,
            type=typ,
            description=desc,
            credentials_ns=creds,
            config=cfg,
            filter=filt,
            enabled=enabled_raw,
            source_path=str(path.relative_to(project_root)),
            tags=tags,
        )

    return discover_yaml_resources(
        triggers_dir,
        project_root=project_root,
        resource_label="trigger",
        build=_build,
    )


__all__ = ["TriggerResource", "discover_triggers"]
