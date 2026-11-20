"""Structured output contract for ``detect`` (the incident switch)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class DetectResult(BaseModel):
    severity: str = Field(description="Either 'high' or 'low'.")
    summary: str = Field(description="One or two plain sentences on what broke.")
