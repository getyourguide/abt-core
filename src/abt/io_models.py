"""Shared models for I/O plugins (inputs, outputs)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

FreshnessAction = Literal["error", "warn", "skip"]


class IoFreshness(BaseModel):
    """Freshness behavior for runtime I/O resolution (inputs and outputs)."""

    model_config = ConfigDict(frozen=True)

    on_missing_vars: FreshnessAction = "error"
    on_missing_credentials: FreshnessAction = "error"


__all__ = ["FreshnessAction", "IoFreshness"]
