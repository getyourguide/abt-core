"""Typed config models for non-agent configuration payloads."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator


class McpSourceJson(BaseModel):
    """Typed contract for one file in the MCP sources directory (default ``mcps/*.json``)."""

    model_config = ConfigDict(extra="forbid")

    type: str | None = None
    url: str | None = None
    headers: dict[str, Any] | None = None
    command: str | None = None
    args: list[Any] | None = None
    env: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _validate_transport_shape(self) -> McpSourceJson:
        # explicit type wins; otherwise infer from canonical keys
        transport = self.type
        if transport is None:
            if self.command is not None:
                transport = "stdio"
            elif self.url is not None:
                transport = "http"
            else:
                raise ValueError("unable to infer transport; provide 'type' or one of 'url'/'command'")
        if transport not in {"http", "stdio"}:
            raise ValueError("type must be one of ['http', 'stdio']")
        if transport == "http" and not self.url:
            raise ValueError("url is required for http transport")
        if transport == "stdio" and not self.command:
            raise ValueError("command is required for stdio transport")
        return self
