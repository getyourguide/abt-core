"""Standalone retriever resources (dynamic RAG enrichment before an agent's model call).

One ``retrievers/*.yaml`` file per retriever, referenced by name from an agent's ``retrievers:`` list —
symmetric with ``sources/`` and ``exposures/``.

Kept as its own submodule (not re-exported from ``abt.retrievers.__init__``) — that
package already owns the *provider registry* (``resolve_retriever_provider`` et al.);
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
from abt.retrievers.prompt_transform import resolve_prompt_transform, validate_prompt_transform_chain


class RetrieverResource(BaseModel):
    """Serialisable retriever definition loaded from ``retrievers/*.yaml``.

    Holds the reusable connection skeleton only — binding (e.g. a per-run ``query``
    override) lives at the agent ref site, not here.
    """

    model_config = ConfigDict(frozen=True)

    unique_id: str  # "retriever.<project>.<name>"
    name: str
    type: str
    description: str = ""
    credentials_ns: str
    config: dict[str, Any] = Field(default_factory=dict)
    #: Optional query template; default at runtime is the composed user message.
    query: str | None = None
    #: Optional LLM prompt-transform chain (e.g. ``llm_rewrite`` or ``[step_back, multi_query]``).
    prompt_transform: tuple[str, ...] = ()
    prompt_transform_config: dict[str, Any] = Field(default_factory=dict)
    source_path: str
    tags: list[str] = Field(default_factory=list)


def discover_retrievers(
    retrievers_dir: Path,
    *,
    project_name: str,
    project_root: Path,
) -> dict[str, RetrieverResource]:
    """Scan ``retrievers/*.y(a)ml`` into ``RetrieverResource`` entries."""

    def _build(name: str, raw: dict, path: Path) -> RetrieverResource:
        typ = str(raw.get("type", "")).strip()
        if not typ:
            raise ManifestError(f"Retriever '{name}' is missing required 'type'", code="E_INVALID_RESOURCE_YAML")
        creds = str(raw.get("credentials", typ)).strip() or typ
        desc = str(raw.get("description", "") or "")
        cfg = raw.get("config")
        if cfg is None:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ManifestError(
                f"Retriever '{name}' has invalid config (expected mapping)", code="E_INVALID_RESOURCE_YAML"
            )
        query = raw.get("query")
        query = str(query).strip() if query else None
        prompt_transform_raw = raw.get("prompt_transform")
        if prompt_transform_raw is None:
            prompt_transform: tuple[str, ...] = ()
        elif isinstance(prompt_transform_raw, str):
            prompt_transform = (prompt_transform_raw,)
        else:
            prompt_transform = tuple(
                normalize_non_empty_str_list(prompt_transform_raw, field_name=f"retriever '{name}' prompt_transform")
            )
        for strategy_name in prompt_transform:
            if resolve_prompt_transform(strategy_name) is None:
                raise ManifestError(
                    f"Retriever '{name}': unknown prompt_transform strategy {strategy_name!r}",
                    code="E_INVALID_RESOURCE_YAML",
                )
        try:
            validate_prompt_transform_chain(list(prompt_transform))
        except ValueError as exc:
            raise ManifestError(f"Retriever '{name}': {exc}", code="E_INVALID_RESOURCE_YAML") from exc
        prompt_transform_config = raw.get("prompt_transform_config")
        if prompt_transform_config is None:
            prompt_transform_config = {}
        if not isinstance(prompt_transform_config, dict):
            raise ManifestError(
                f"Retriever '{name}' has invalid prompt_transform_config (expected mapping)",
                code="E_INVALID_RESOURCE_YAML",
            )
        tags = normalize_non_empty_str_list(raw.get("tags"), field_name="tags")
        return RetrieverResource(
            unique_id=f"retriever.{project_name}.{name}",
            name=name,
            type=typ,
            description=desc,
            credentials_ns=creds,
            config=cfg,
            query=query,
            prompt_transform=prompt_transform,
            prompt_transform_config=prompt_transform_config,
            source_path=str(path.relative_to(project_root)),
            tags=tags,
        )

    return discover_yaml_resources(
        retrievers_dir,
        project_root=project_root,
        resource_label="retriever",
        build=_build,
    )


__all__ = ["RetrieverResource", "discover_retrievers"]
