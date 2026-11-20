"""Resolve ABT project root from ``--project-root`` (re-exports neutral API)."""

from __future__ import annotations

from abt.project_root import resolve_project_root as resolve_cli_project_root

__all__ = ["resolve_cli_project_root"]
