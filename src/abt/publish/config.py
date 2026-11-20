"""Pydantic models for the ``publish:`` section of abt.yaml."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PublishTarget(BaseModel):
    """One publish destination (S3, local filesystem, HTTP endpoint)."""

    model_config = ConfigDict(extra="forbid")

    type: str
    config: dict[str, Any] = Field(default_factory=dict)


class PublishConfig(BaseModel):
    """Top-level ``publish:`` block in abt.yaml."""

    model_config = ConfigDict(extra="forbid")

    version: str | None = None
    strip_prompts: bool = False
    targets: list[PublishTarget] = Field(default_factory=list)
