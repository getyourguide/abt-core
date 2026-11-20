"""Minimal Pydantic contract for ``contract-smoke-leaf`` (sdk / integration smoke)."""

from __future__ import annotations

from pydantic import BaseModel


class SmokeAnswer(BaseModel):
    message: str
    score: float
