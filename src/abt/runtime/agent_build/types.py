"""Shared types for agent config building."""

from __future__ import annotations

from typing import Literal

AgentRole = Literal["supervisor", "leaf_subagent", "delegation_subagent"]
