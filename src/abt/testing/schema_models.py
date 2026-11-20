"""Schema YAML models discovered under ``paths.agents``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from abt.testing.models import TestCase, TestSuite

SCHEMA_AGENT_OVERRIDABLE_FIELDS: frozenset[str] = frozenset(
    {
        "description",
        "model_id",
        "temperature",
        "tools",
        "skills",
        "tags",
        "recursion_limit",
        "graceful_timeout_seconds",
        "hard_timeout_seconds",
        "max_model_calls",
        "max_total_tokens",
        "output_schema",
        # activates is intentionally excluded here — it requires union-merge
        # logic (see manifest.py merge_schema_properties) rather than a
        # simple payload.update() replacement.
    }
)


class AgentSchemaEntry(BaseModel):
    """One ``agents:`` row in ``agents/*.yaml`` schema files.

    ``subagents:`` accepts the same formats as agent frontmatter: a plain
    string list (``["leaf"]``) or a list of single-key dicts with overrides
    (``[{"leaf": {"model_id": "fast"}}]``).  Entries declared here are
    **union-merged** into the agent's existing dependency list; entries
    already present in the ``.md`` file take precedence on name conflicts.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    model_id: str | None = None
    temperature: float | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None
    tags: list[str] | None = None
    recursion_limit: int | None = None
    graceful_timeout_seconds: float | None = None
    hard_timeout_seconds: float | None = None
    max_model_calls: int | None = None
    max_total_tokens: int | None = None
    output_schema: str | dict[str, Any] | None = None
    activates: list[Any] | None = Field(default=None, validation_alias="subagents")
    tests: list[TestCase] | None = None

    @field_validator("name")
    @classmethod
    def _non_empty_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("name must be non-empty")
        return stripped

    def property_overrides(self) -> dict[str, Any]:
        """Return non-null AgentSpecCore-compatible override fields."""
        raw = self.model_dump()
        overrides: dict[str, Any] = {}
        for key in SCHEMA_AGENT_OVERRIDABLE_FIELDS:
            if raw.get(key) is not None:
                overrides[key] = raw[key]
        return overrides

    def to_test_suite(self) -> TestSuite | None:
        """Convert inline tests into a regular test suite."""
        if not self.tests:
            return None
        return TestSuite(agent=self.name, tests=self.tests)


class AgentSchemaFile(BaseModel):
    """Top-level ``agents/*.yaml`` file payload."""

    model_config = ConfigDict(extra="forbid")

    agents: list[AgentSchemaEntry] = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class AgentSchemaLoadResult:
    """Output of ``load_agent_schemas``.

    ``activates_additions`` maps agent name → raw ``activates`` list
    (same formats as agent frontmatter).  These are merged into the agent's
    existing dep list by ``manifest.AgentDiscovery.merge_schema_properties``
    using union-merge semantics (existing entries take precedence).
    """

    property_overrides: dict[str, dict[str, Any]]
    suites: list[TestSuite]
    activates_additions: dict[str, list[Any]] = field(default_factory=dict)


__all__ = [
    "SCHEMA_AGENT_OVERRIDABLE_FIELDS",
    "AgentSchemaEntry",
    "AgentSchemaFile",
    "AgentSchemaLoadResult",
]
