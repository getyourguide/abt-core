"""Standalone transformer resources (post-agent output shaping before exposures fire).

One ``transformers/*.yaml`` file per transformer, referenced by name from an agent's ``transformers:`` list —
symmetric with ``sources/`` and ``exposures/``.

Kept as its own submodule (not re-exported from ``abt.transformers.__init__``) — that
package already owns the *provider registry* (``resolve_transformer_provider`` et al.);
this is the sibling *resource discovery* concern, deliberately not merged into the same
namespace to avoid overloading one ``__init__.py`` with two unrelated exports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from abt.exceptions import ManifestError
from abt.infra.yaml.resource_discovery import discover_yaml_resources
from abt.infra.yaml.yaml_helpers import normalize_non_empty_str_list


class TransformerResource(BaseModel):
    """Serialisable transformer definition loaded from ``transformers/*.yaml``."""

    model_config = ConfigDict(frozen=True)

    unique_id: str  # "transformer.<project>.<name>"
    name: str
    type: str
    description: str = ""
    credentials_ns: str
    config: dict[str, Any] = Field(default_factory=dict)
    #: Raw ``llm_rewrite`` prompt stem (must match a discovered file under ``prompts/``);
    #: resolved to a compiled instruction at compile time. Mutually exclusive with
    #: ``system_prompt``.
    prompt_ref: str | None = None
    #: Inline ``llm_rewrite`` instruction text, used as-is with no ``prompts/`` lookup and,
    #: unlike an agent's own ``system_prompt``, no ``{{ var(...) }}``/``{{ source(...) }}``
    #: templating — the literal YAML string reaches the model verbatim. Mutually exclusive
    #: with ``prompt_ref``.
    system_prompt: str | None = None
    model_id: str | None = None
    temperature: float | None = None
    source_path: str
    tags: list[str] = Field(default_factory=list)


def discover_transformers(
    transformers_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, TransformerResource]:
    """Scan ``transformers/*.y(a)ml`` into ``TransformerResource`` entries."""

    def _build(name: str, raw: dict, path: Path) -> TransformerResource:
        typ = str(raw.get("type", "")).strip()
        if not typ:
            raise ManifestError(f"Transformer '{name}' is missing required 'type'", code="E_INVALID_RESOURCE_YAML")
        creds = str(raw.get("credentials", typ)).strip() or typ
        desc = str(raw.get("description", "") or "")
        cfg = raw.get("config")
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ManifestError(
                f"Transformer '{name}' has invalid config (expected mapping)", code="E_INVALID_RESOURCE_YAML"
            )
        prompt_ref = raw.get("prompt")
        prompt_ref = str(prompt_ref).strip() or None if prompt_ref else None
        system_prompt = raw.get("system_prompt")
        system_prompt = str(system_prompt).strip() or None if system_prompt else None
        if prompt_ref and system_prompt:
            raise ManifestError(
                f"Transformer '{name}' sets both 'prompt' and 'system_prompt' — use one",
                code="E_INVALID_RESOURCE_YAML",
            )
        model_id = raw.get("model_id")
        model_id = str(model_id).strip() or None if model_id else None
        temperature = raw.get("temperature")
        temperature = float(temperature) if temperature is not None else None
        tags = normalize_non_empty_str_list(raw.get("tags"), field_name="tags")
        return TransformerResource(
            unique_id=f"transformer.{project_name}.{name}",
            name=name,
            type=typ,
            description=desc,
            credentials_ns=creds,
            config=cfg,
            prompt_ref=prompt_ref,
            system_prompt=system_prompt,
            model_id=model_id,
            temperature=temperature,
            source_path=str(path.relative_to(project_root)),
            tags=tags,
        )

    return discover_yaml_resources(
        transformers_dir,
        project_root=project_root,
        resource_label="transformer",
        build=_build,
    )


__all__ = ["TransformerResource", "discover_transformers"]
