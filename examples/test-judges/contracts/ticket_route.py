"""Structured output of the ``ticket-router`` agent."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class TicketRoute(BaseModel):
    route: Literal["refund", "escalate", "answer"]
    reply: str
