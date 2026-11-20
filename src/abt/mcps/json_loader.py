"""Load MCP source definitions from JSON files with placeholder interpolation.

Each ``.json`` file in the sources directory defines one MCP source; the
filename stem is used as the source name (for example, ``github.json`` ->
``github``).
String values may contain ``{{ env_var('NAME') }}`` / ``{{ env_var('NAME', 'default') }}``
calls resolved from the environment; see :mod:`abt.secrets`. A call with no
default and an unset variable raises immediately unless the caller passes ``missing=``
to collect the names instead (a compile that is not live, which never connects); there is no "connect anyway
with credentials missing" state.

Two transport types are supported:

- **http** — remote MCP server (requires ``url``; optional ``headers``)
- **stdio** — local subprocess (requires ``command``; optional ``args``, ``env``)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import msgspec
import msgspec.json

from abt.infra.config.config_models import McpSourceJson
from abt.log import get_logger
from abt.secrets import deep_resolve

if TYPE_CHECKING:
    from abt.mcps.registry import MCPRegistry, MCPSourceConfig

logger = get_logger(__name__)
_VALID_TRANSPORTS = {"http", "stdio"}
# Extracts the NAME from env_var('NAME'...) calls in raw (unresolved) JSON text —
# used only to record which env vars a source declares, not to resolve them.
_ENV_VAR_NAME_RE = re.compile(r"""env_var\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]""")


def _msgspec_decode_error_as_json(path: Path, raw: bytes, exc: msgspec.DecodeError) -> json.JSONDecodeError:
    inner = str(exc)
    doc = raw.decode("utf-8", errors="replace")
    pos = 0
    _marker = "(byte "
    start = inner.find(_marker)
    if start >= 0:
        end = inner.find(")", start + len(_marker))
        if end > start:
            try:
                byte_off = int(inner[start + len(_marker) : end])
                pos = min(byte_off, max(len(doc) - 1, 0))
            except ValueError:
                pass
    return json.JSONDecodeError(f"{path.name}: {inner}", doc, pos)


def resolve_vars(obj: Any, *, missing: list[str] | None = None) -> Any:
    """Recursively resolve ``env_var(...)`` calls in all string values (*missing*: see :func:`abt.secrets.resolve_value`)."""
    return deep_resolve(obj, missing=missing)


def declared_env_var_names(path: Path) -> frozenset[str]:
    """Env var names referenced via ``env_var(...)`` in *path*'s raw text.

    Does not parse/validate the source or resolve anything — safe to call for a
    source whose env vars aren't set yet, to find out which ones it would need.
    """
    return frozenset(_ENV_VAR_NAME_RE.findall(path.read_text(encoding="utf-8")))


def _build_http_config(data: dict, path: Path) -> dict:
    cfg: dict[str, Any] = {
        "transport": "http",
        "url": data["url"],
        "terminate_on_close": False,
    }
    if "headers" in data:
        if not isinstance(data["headers"], dict):
            raise ValueError(f"{path.name}: 'headers' must be a JSON object, got {type(data['headers']).__name__}")
        cfg["headers"] = dict(data["headers"])
    return cfg


def _build_stdio_config(data: dict, path: Path) -> dict:
    cfg: dict[str, Any] = {
        "transport": "stdio",
        "command": data["command"],
    }
    if "args" in data:
        if not isinstance(data["args"], list):
            raise ValueError(f"{path.name}: 'args' must be a JSON array, got {type(data['args']).__name__}")
        cfg["args"] = list(data["args"])
    if "env" in data:
        if not isinstance(data["env"], dict):
            raise ValueError(f"{path.name}: 'env' must be a JSON object, got {type(data['env']).__name__}")
        cfg["env"] = dict(data["env"])
    return cfg


def load_mcp_json(path: Path, *, missing: list[str] | None = None) -> MCPSourceConfig:
    """Parse one JSON file into an :class:`MCPSourceConfig`.

    Raises :class:`ValueError` for missing or invalid fields. With *missing*, an unset ``env_var()`` is
    collected there instead of raising; the returned config then holds empty strings in its place and must
    only be used for validation or static metadata, never to connect.
    """
    from abt.mcps.registry import MCPSourceConfig

    raw_bytes = path.read_bytes()
    try:
        raw = msgspec.json.decode(raw_bytes)
    except msgspec.DecodeError as exc:
        # Callers/tests expect stdlib JSON errors from lazy MCP resolution.
        raise _msgspec_decode_error_as_json(path, raw_bytes, exc) from exc
    if not isinstance(raw, dict):
        raise ValueError(f"{path.name}: top-level value must be a JSON object")
    typed = McpSourceJson.model_validate(raw).model_dump(exclude_none=True)
    raw_typed = msgspec.json.encode(typed, enc_hook=lambda o: str(o)).decode()
    env_var_names: frozenset[str] = frozenset(_ENV_VAR_NAME_RE.findall(raw_typed))
    resolved = resolve_vars(typed, missing=missing)

    name = path.stem.strip()
    if not name:
        raise ValueError(f"{path.name}: filename stem must be non-empty")

    declared_type = resolved.get("type")
    if declared_type is not None and declared_type not in _VALID_TRANSPORTS:
        raise ValueError(f"{path.name}: 'type' must be one of {sorted(_VALID_TRANSPORTS)}, got {declared_type!r}")

    # Prefer explicit type; otherwise infer from canonical MCP keys.
    transport = declared_type
    if transport is None:
        if "command" in resolved:
            transport = "stdio"
        elif "url" in resolved:
            transport = "http"
        else:
            raise ValueError(f"{path.name}: unable to infer transport; provide 'type' or one of 'url'/'command'")

    if transport == "http":
        if "url" not in resolved:
            raise ValueError(f"{path.name}: 'url' is required for http transport")
        client_config = _build_http_config(resolved, path)
    else:
        if "command" not in resolved:
            raise ValueError(f"{path.name}: 'command' is required for stdio transport")
        client_config = _build_stdio_config(resolved, path)

    return MCPSourceConfig(
        name=name,
        transport=transport,
        client_config=client_config,
        env_var_names=env_var_names,
        url_template=typed.get("url") or "",
    )


def _is_mcp_loader_like(obj: Any) -> bool:
    # Must be an instance, not a bare class (mirrors abt.checkpoint.registry._is_backend_like):
    # an undecorated class registered as the entry point target structurally passes this
    # check too (unbound methods are still callable) but fails at call time missing `self`.
    return not isinstance(obj, type) and hasattr(obj, "load") and callable(obj.load)


def _load_plugin_sources(project_root: Path) -> dict[str, MCPSourceConfig]:
    """Load extra sources contributed by third-party ``abt.mcp_loaders`` entry points
    (must point to an instance, not a class)."""
    from abt.contracts.registry import discover_entrypoint_plugins
    from abt.mcps.registry import MCPSourceConfig

    loaders = discover_entrypoint_plugins("abt.mcp_loaders", accept=_is_mcp_loader_like)
    sources: dict[str, MCPSourceConfig] = {}
    for loader_name, loader in loaders.items():
        try:
            result = loader.load(config={}, project_root=project_root)
        except Exception:
            logger.exception("MCP loader entry point %r failed", loader_name)
            continue
        items = result if isinstance(result, (list, tuple)) else [result]
        for item in items:
            if item is None:
                continue
            if isinstance(item, MCPSourceConfig):
                sources[item.name] = item
            elif isinstance(item, dict):
                try:
                    sources[item["name"]] = MCPSourceConfig(**item)
                except (KeyError, TypeError) as exc:
                    logger.warning("MCP loader %r returned an invalid source descriptor: %s", loader_name, exc)
            else:
                logger.warning(
                    "MCP loader %r returned unsupported descriptor type %s", loader_name, type(item).__name__
                )
    return sources


def discover_and_register(directory: Path, registry: MCPRegistry, *, project_root: Path | None = None) -> None:
    """Glob ``*.json`` from *directory* and register each path for lazy loading.

    Also registers any sources contributed by ``abt.mcp_loaders`` entry points
    (third-party MCP source discovery). *project_root* is passed to those
    loaders; when omitted, falls back to *directory*'s parent, which is wrong
    whenever ``paths.mcps`` points somewhere other than a direct child of the
    project root (e.g. ``config/mcps``) — pass it explicitly when the real
    project root is known.
    """
    if directory.is_dir():
        for json_path in sorted(directory.glob("*.json")):
            name = json_path.stem.strip()
            if not name:
                logger.warning("Skipping MCP source with empty filename stem: %s", json_path)
                continue
            registry.register_path(name, json_path)
            logger.debug("Registered MCP source path: %s -> %s", name, json_path)
    else:
        logger.debug("MCP sources directory does not exist: %s", directory)

    root = project_root if project_root is not None else directory.parent
    for name, source in _load_plugin_sources(root).items():
        registry.register(source)
        logger.debug("Registered MCP source from plugin loader: %s", name)
