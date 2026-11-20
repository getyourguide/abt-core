"""Shared utilities for optional middleware bridge modules.

Each bridge module (compaction, rubric, …) follows the same pattern:
  1. Soft-import the optional package (try/except ImportError).
  2. Define a :class:`MiddlewareSettings` model for its config — the middleware is registered
     with ``config_model=`` so ``abt compile`` and the runtime both validate it through
     :func:`abt.middleware.registry.parse_middleware_config` (unknown keys and bad values fail).
  3. Build the middleware list, emitting a warning when the package is absent.

This module owns the generic pieces so bridge modules stay DRY. Feature
enablement is declared exclusively via the ``middleware:`` list in abt.yaml /
agent frontmatter — there is no env-var enable path.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict


class MiddlewareSettings(BaseModel):
    """Base for a builtin middleware's declared config: unknown keys are errors, values immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


def _blank_to_none(value: Any) -> Any:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


#: Optional free-text setting: stripped, and blank means unset.
OptionalText = Annotated[str | None, BeforeValidator(_blank_to_none)]


def coerce_bool(value: Any) -> bool:
    """Coerce a YAML scalar to ``bool``.

    Understands string representations (``"true"``, ``"false"``, ``"yes"``, …)
    and numeric values in addition to real Python booleans.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("false", "0", "no", "off", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


def normalize_tool_key(name: str) -> str:
    """Lowercase alphanumerics only, so camelCase, snake_case and kebab-case spellings of a tool name align."""
    return "".join(c for c in name.lower() if c.isalnum())


def resolve_bound_tool_name(spec: str, bound: frozenset[str]) -> str | None:
    """Return the name *spec* is bound under, or ``None`` when no bound tool matches.

    Tool specs (``<server>__getAlerts``) are resolved by ``MCPRegistry`` against what the server
    exposes (``get_alerts``), but tool calls carry the bound name. Mirrors that resolution so a
    middleware key written like a ``tools:`` entry matches: exact name first, then the
    ``<server>__``-stripped name, each falling back to a unique normalized match.
    """
    spec = spec.strip()
    candidates = [spec]
    if "__" in spec:
        candidates.append(spec.split("__", 1)[1].strip())
    for candidate in candidates:
        if candidate in bound:
            return candidate
    for candidate in candidates:
        matches = [name for name in bound if normalize_tool_key(name) == normalize_tool_key(candidate)]
        if len(matches) == 1:
            return matches[0]
    return None


def bare_tool_names(specs: list[str], *, label: str, bound: frozenset[str] | None = None) -> frozenset[str] | None:
    """Map tool specs onto the names tool calls carry.

    With *bound* (the agent's bound tool names), a spec resolves through
    :func:`resolve_bound_tool_name`; a spec no bound tool matches falls back to stripping abt's
    ``<server>__`` selection prefix, and warns when it had one (the entry would never apply).

    Warns when two specs collapse onto one name — middleware matching by name cannot tell
    which MCP server a call came from. Returns ``None`` for an empty selection.
    """
    from abt.log import get_logger

    bare_to_specs: dict[str, list[str]] = {}
    for spec in specs:
        original = str(spec).strip()
        bare = original.split("__", 1)[1].strip() if "__" in original else original
        resolved = resolve_bound_tool_name(original, bound) if bound else None
        if resolved is not None:
            bare = resolved
        elif bound and "__" in original:
            get_logger(__name__).warning(
                "%s: %r matches no tool bound to this agent; it will not apply.", label, original
            )
        if bare:
            bare_to_specs.setdefault(bare, []).append(original)
    for bare, originals in bare_to_specs.items():
        if len(originals) > 1:
            get_logger(__name__).warning(
                "%s: %d entries all map to bare tool name %r (%s); tool calls cannot be told apart "
                "by MCP server, so they are treated as one.",
                label,
                len(originals),
                bare,
                ", ".join(sorted(originals)),
            )
    return frozenset(bare_to_specs) or None
