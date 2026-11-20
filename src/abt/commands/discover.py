"""LLM-assisted discovery across agents (manifest descriptions only)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field

from abt.artifacts import WritableManifest
from abt.infra.llm.llm_helpers import (
    ainvoke_structured,
    truncate_text,
)
from abt.llm_providers import create_model
from abt.log import get_logger
from abt.runtime_context import get_profile

logger = get_logger(__name__)

_MAX_CATALOG_DESC_CHARS = 400
# Shorter cap for terminal / JSON discover output (human rows and --json previews).
_MAX_DISCOVER_OUTPUT_DESC_CHARS = 200


class DiscoverKind(StrEnum):
    """Entity family in the manifest."""

    AGENTS = "agents"


# Model may return singular or plural; normalize here.
_KIND_ALIASES: dict[str, DiscoverKind] = {
    "agent": DiscoverKind.AGENTS,
    "agents": DiscoverKind.AGENTS,
}


class DiscoverItemLLM(BaseModel):
    """One row from the discovery LLM (extra keys e.g. tags are ignored)."""

    model_config = ConfigDict(extra="ignore")

    kind: str
    name: str
    score: float
    reason: str = ""


class UnifiedDiscoverLLMResponse(BaseModel):
    """Root object for ``with_structured_output`` (replaces a bare JSON array)."""

    matches: list[DiscoverItemLLM] = Field(default_factory=list)


UNIFIED_DISCOVER_SYSTEM_PROMPT = """You are a routing assistant for an AI agent platform.
The user describes a task. Below is the **Agents** section (runnable agents).

Return a JSON object with a single key "matches": an array of the best matches
(at most {top_k} items total). Each element must be an object with keys:
- "kind": exactly "agent"
- "name": the exact name string from the catalog line
- "score": number 1-10
- "reason": one short sentence

Only include items with score >= 5. Prefer the most helpful matches for the user's task.
If nothing fits, return {{"matches": []}}."""


UNIFIED_DISCOVER_USER_TEMPLATE = """## User task
{query}

{catalog}"""


@dataclass(frozen=True, slots=True)
class DiscoverMatch:
    """One ranked item from unified discovery."""

    name: str
    kind: DiscoverKind
    score: float
    reason: str


def _truncate_desc(desc: str) -> str:
    return truncate_text(desc, _MAX_CATALOG_DESC_CHARS)


def build_agent_catalog(manifest: WritableManifest) -> str:
    """Numbered ``name -- description`` lines (sorted by name)."""
    lines: list[str] = []
    for i, name in enumerate(sorted(manifest.agents), start=1):
        ar = manifest.agents[name]
        lines.append(f"{i}. {name} -- {_truncate_desc(ar.description)}")
    return "\n".join(lines)


def build_unified_catalog(manifest: WritableManifest) -> str:
    """Agent catalog for one LLM prompt (omit empty section)."""
    if not manifest.agents:
        return ""
    return (
        "## Agents\n"
        'Each line is one agent. In JSON use kind "agent" and the exact agent name.\n' + build_agent_catalog(manifest)
    )


def _parse_kind_token(raw: object) -> DiscoverKind | None:
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    return _KIND_ALIASES.get(key)


def normalize_unified_discover_matches(
    items: list[Any],
    manifest: WritableManifest,
    *,
    top_k: int,
    min_score: float = 5.0,
) -> list[DiscoverMatch]:
    """Validate kind+name against manifest; sort by score; cap at *top_k*."""
    out: list[DiscoverMatch] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = _parse_kind_token(item.get("kind"))
        if kind is None:
            logger.warning("[DISCOVER] Skipping row with missing/invalid kind: %s", item)
            continue
        name_raw = item.get("name")
        if not isinstance(name_raw, str) or not name_raw.strip():
            continue
        name = name_raw.strip()
        if kind is DiscoverKind.AGENTS and name not in manifest.agents:
            logger.warning("[DISCOVER] Unknown agent name %r; skipping", name)
            continue
        score_val = item.get("score")
        try:
            score = float(score_val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(score):
            continue
        if score < min_score:
            continue
        reason_raw = item.get("reason", "")
        reason = reason_raw.strip() if isinstance(reason_raw, str) else ""
        out.append(
            DiscoverMatch(
                name=name,
                kind=kind,
                score=score,
                reason=reason or "(no reason given)",
            )
        )

    out.sort(key=lambda m: m.score, reverse=True)
    return out[:top_k]


async def discover_unified(
    query: str,
    manifest: WritableManifest,
    *,
    top_k: int = 5,
) -> list[DiscoverMatch]:
    """One LLM call: rank agents against the user's task."""
    task = (query or "").strip()
    if not task:
        return []
    catalog = build_unified_catalog(manifest)
    if not catalog.strip():
        return []

    profile = get_profile()
    model = create_model(profile)
    user_content = UNIFIED_DISCOVER_USER_TEMPLATE.format(query=task, catalog=catalog)
    messages = [
        SystemMessage(content=UNIFIED_DISCOVER_SYSTEM_PROMPT.format(top_k=top_k)),
        HumanMessage(content=user_content),
    ]
    logger.info("[DISCOVER] unified catalog chars=%d top_k=%d", len(catalog), top_k)
    structured = await ainvoke_structured(
        model, messages, UnifiedDiscoverLLMResponse, timeout_seconds=manifest.project_config.routing_timeout_seconds
    )
    items = [m.model_dump() for m in structured.matches]
    return normalize_unified_discover_matches(items, manifest, top_k=top_k)


def description_for_match(m: DiscoverMatch, manifest: WritableManifest) -> str:
    ar = manifest.agents.get(m.name)
    return (ar.description or "").strip() if ar is not None else ""


def discover_output_description(m: DiscoverMatch, manifest: WritableManifest) -> str:
    """Manifest description capped for CLI human output and ``--json`` rows."""
    return truncate_text(
        description_for_match(m, manifest),
        _MAX_DISCOVER_OUTPUT_DESC_CHARS,
    )


def discover_matches_for_json(
    matches: list[DiscoverMatch],
    manifest: WritableManifest,
) -> list[dict[str, Any]]:
    """Rows for ``--json`` output."""
    rows: list[dict[str, Any]] = []
    for m in matches:
        rows.append(
            {
                "kind": m.kind.value,
                "name": m.name,
                "score": m.score,
                "reason": m.reason,
                "description": discover_output_description(m, manifest),
            }
        )
    return rows


def dry_run_catalog_json_all(manifest: WritableManifest) -> dict[str, Any]:
    """Full catalog for ``--dry-run --json`` (descriptions capped like other discover output)."""

    def _out_desc(raw: str) -> str:
        return truncate_text((raw or "").strip(), _MAX_DISCOVER_OUTPUT_DESC_CHARS)

    return {
        "agents": [
            {"name": n, "description": _out_desc(manifest.agents[n].description)} for n in sorted(manifest.agents)
        ],
        "prompts": [],
    }


__all__ = [
    "UNIFIED_DISCOVER_SYSTEM_PROMPT",
    "DiscoverKind",
    "DiscoverMatch",
    "build_agent_catalog",
    "build_unified_catalog",
    "discover_matches_for_json",
    "discover_output_description",
    "discover_unified",
    "dry_run_catalog_json_all",
    "normalize_unified_discover_matches",
]
