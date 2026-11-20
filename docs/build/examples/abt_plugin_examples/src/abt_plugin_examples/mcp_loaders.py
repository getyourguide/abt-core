"""``abt.mcp_loaders`` example: register an MCP source straight from an env var.

Real MCP sources are checked-in JSON files under ``mcps/``; this loader
contributes an extra source dynamically at compile/run time when
``EXAMPLE_MCP_URL`` is set — useful for ephemeral or per-developer MCP
servers you don't want committed to the repo at all.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from abt.mcps.registry import MCPSourceConfig


class EnvMcpLoader:
    def load(self, *, config: dict[str, Any], project_root: Path) -> MCPSourceConfig | None:
        url = os.environ.get("EXAMPLE_MCP_URL", "").strip()
        if not url:
            return None
        return MCPSourceConfig(name="env_mcp", transport="http", client_config={"url": url})


env_mcp_loader = EnvMcpLoader()

__all__ = ["EnvMcpLoader", "env_mcp_loader"]
