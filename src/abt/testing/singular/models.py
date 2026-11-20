"""Pydantic models for singular test files."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from abt.evaluation.models import Checks, check_name


class ComparisonArm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str
    label: str | None = None
    #: Overrides profile default for this arm only (passed to ``AgentBuildTool.run_by_name``).
    model_id: str | None = None
    temperature: float | None = None

    @field_validator("agent")
    @classmethod
    def _non_empty_agent(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("agent must be non-empty")
        return stripped

    def display_label(self) -> str:
        return self.label or self.agent


class ComparisonTest(Checks):
    """One prompt run on every arm; each arm must pass the same checks (``says``, ``called``, …)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    prompt: str
    agents: list[ComparisonArm] = Field(min_length=2)

    @model_validator(mode="after")
    def _has_checks(self) -> Self:
        self.require_any()
        return self

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return check_name(value)

    @field_validator("prompt")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped


class ComparisonFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comparison: ComparisonTest


class ConversationTurn(Checks):
    model_config = ConfigDict(extra="forbid")

    prompt: str

    @model_validator(mode="after")
    def _has_checks(self) -> Self:
        self.require_any()
        return self

    @field_validator("prompt")
    @classmethod
    def _non_empty_prompt(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("prompt must be non-empty")
        return stripped


class ConversationTest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    agent: str
    turns: list[ConversationTurn] = Field(min_length=1)
    context: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return check_name(value)

    @field_validator("agent")
    @classmethod
    def _non_empty_str(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped


class ConversationFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation: ConversationTest


__all__ = [
    "ComparisonArm",
    "ComparisonFile",
    "ComparisonTest",
    "ConversationFile",
    "ConversationTest",
    "ConversationTurn",
]
