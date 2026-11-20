"""Marker wrapping a CompiledSubAgent that should be dispatched in the
background (via BackgroundSubagentMiddleware) instead of deepagents' built-in
blocking `task`/`atask` tools."""

from __future__ import annotations

from dataclasses import dataclass

from deepagents.middleware.subagents import CompiledSubAgent


@dataclass(frozen=True)
class BackgroundSubagent:
    compiled: CompiledSubAgent
