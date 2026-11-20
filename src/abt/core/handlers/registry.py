"""In-memory :class:`HandlerRegistry` — class_name → Handler subclass + init signature.

Populated by :mod:`abt.core.handlers.discovery` at compile time and frozen into
the :class:`~abt.artifacts.compile_workflow.types.DiscoveryPhaseResult` so
downstream phases (kwarg validation, manifest capture) see the same view.
"""

from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from abt.sdk import Handler

__all__ = [
    "DiscoveredHandler",
    "HandlerInitParamInfo",
    "HandlerRegistry",
    "describe_init_signature",
    "source_hash_for",
]


@dataclass(frozen=True, slots=True)
class HandlerInitParamInfo:
    """One ``__init__`` parameter, captured for compile-time validation + docs."""

    name: str
    kind: str  # "positional", "keyword", "var_keyword"
    required: bool
    annotation: str | None
    default_repr: str | None


@dataclass(frozen=True, slots=True)
class DiscoveredHandler:
    """Everything we know about a discovered handler class after compile discovery."""

    class_name: str
    handler_cls: type[Handler]
    file_path: Path
    module_path: str
    is_async_run: bool
    init_signature: tuple[HandlerInitParamInfo, ...]
    accepts_var_keyword: bool
    source_hash: str
    description: str = ""


@dataclass
class HandlerRegistry:
    """Mutable registry of discovered handler classes; frozen after ``phase_handlers_discovery``."""

    entries: dict[str, DiscoveredHandler] = field(default_factory=dict)

    def __contains__(self, name: str) -> bool:
        return name in self.entries

    def __getitem__(self, name: str) -> DiscoveredHandler:
        return self.entries[name]

    def get(self, name: str) -> DiscoveredHandler | None:
        return self.entries.get(name)

    def __iter__(self):
        return iter(self.entries)

    def items(self):
        return self.entries.items()

    def values(self):
        return self.entries.values()

    def __len__(self) -> int:
        return len(self.entries)


def _annotation_repr(ann: Any) -> str | None:
    if ann is inspect.Parameter.empty:
        return None
    if isinstance(ann, str):
        return ann
    mod = getattr(ann, "__module__", "")
    qual = getattr(ann, "__qualname__", None) or getattr(ann, "__name__", None)
    if qual is None:
        return repr(ann)
    if not mod or mod == "builtins":
        return qual
    return f"{mod}.{qual}"


def describe_init_signature(handler_cls: type[Handler]) -> tuple[tuple[HandlerInitParamInfo, ...], bool]:
    """Return ``(params, accepts_var_keyword)`` for *handler_cls*'s ``__init__``.

    Skips the leading ``self`` parameter. ``object.__init__`` (the default when
    a subclass declares no ``__init__``) is represented as a zero-param signature.
    """
    init = handler_cls.__init__
    if init is object.__init__:
        return (), False
    sig = inspect.signature(init)
    out: list[HandlerInitParamInfo] = []
    accepts_var_keyword = False
    for idx, p in enumerate(sig.parameters.values()):
        if idx == 0 and p.name == "self":
            continue
        if p.kind == inspect.Parameter.VAR_POSITIONAL:
            # Handlers should be configured via keyword args; we record VAR_POSITIONAL
            # as "positional" but compile-time validation rejects extra positionals.
            continue
        if p.kind == inspect.Parameter.VAR_KEYWORD:
            accepts_var_keyword = True
            continue
        kind = "keyword" if p.kind == inspect.Parameter.KEYWORD_ONLY else "positional"
        required = p.default is inspect.Parameter.empty
        default_repr = None if required else repr(p.default)
        out.append(
            HandlerInitParamInfo(
                name=p.name,
                kind=kind,
                required=required,
                annotation=_annotation_repr(p.annotation),
                default_repr=default_repr,
            )
        )
    return tuple(out), accepts_var_keyword


def source_hash_for(path: Path) -> str:
    """Stable 16-hex-char sha256 over the source bytes (for manifest drift checks)."""
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(data).hexdigest()[:16]
