"""Workflow dispatch outcome types."""

from __future__ import annotations

import enum


class WorkflowOutcome(enum.StrEnum):
    """High-level dispatch outcome (mirrors RunResult.ok but adds PAUSED for approvals)."""

    PAUSED = "paused"  # waiting for external approval; dispatched with exit 0
