"""Structured-output route contract for the ``triage`` agent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class TriageRoute(BaseModel):
    """``triage``'s classification, read by ``support_ticket``'s conditional edge."""

    route: Literal["refund", "escalate"] = Field(
        description="'refund' for billing/refund asks, 'escalate' for anything needing on-call."
    )
    summary: str = Field(
        description="The ticket in one sentence, keeping every amount, order number and error it mentions."
    )
