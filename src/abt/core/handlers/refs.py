"""Frontmatter ``on_success`` / ``on_failure`` parsing and validation.

A handler reference in YAML frontmatter can be either:

* A bare class name: ``- AuditLogHandler`` — means "invoke ``AuditLogHandler()``".
* A single-key mapping: ``- DatadogHandler: {metric: "x", tags: ["env:prod"]}``
  — means "invoke ``DatadogHandler(metric="x", tags=["env:prod"])``".

This module parses raw YAML into :class:`HandlerRefDecl` declarations; compile-time
validation against the discovered registry lives in
:mod:`abt.core.handlers.kwargs`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from abt.exceptions import ManifestError

__all__ = ["HandlerRefDecl", "parse_handler_ref_list"]


@dataclass(frozen=True, slots=True)
class HandlerRefDecl:
    """One parsed ``on_success`` / ``on_failure`` entry, pre-validation."""

    class_name: str
    kwargs: dict[str, Any] = field(default_factory=dict)


def _parse_one(entry: Any, *, site_label: str, index: int) -> HandlerRefDecl:
    """Coerce one YAML list entry to a :class:`HandlerRefDecl`."""
    if isinstance(entry, str):
        name = entry.strip()
        if not name:
            raise ManifestError(
                f"{site_label}[{index}] is an empty string; expected a handler class name.",
                code="E_HANDLER_INVALID",
            )
        return HandlerRefDecl(class_name=name, kwargs={})
    if isinstance(entry, dict):
        if len(entry) != 1:
            raise ManifestError(
                f"{site_label}[{index}] must be a single-key mapping {{ClassName: {{kwargs}}}}; got {len(entry)} keys.",
                code="E_HANDLER_INVALID",
            )
        key, cfg = next(iter(entry.items()))
        if not isinstance(key, str) or not key.strip():
            raise ManifestError(
                f"{site_label}[{index}] key must be a non-empty string (handler class name).",
                code="E_HANDLER_INVALID",
            )
        if cfg is None:
            return HandlerRefDecl(class_name=key.strip(), kwargs={})
        if not isinstance(cfg, dict):
            raise ManifestError(
                f"{site_label}[{index}] {key!r}: kwargs must be a mapping, got {type(cfg).__name__}.",
                code="E_HANDLER_INVALID",
            )
        return HandlerRefDecl(
            class_name=key.strip(),
            kwargs={str(k): v for k, v in cfg.items()},
        )
    raise ManifestError(
        f"{site_label}[{index}] must be a string or a single-key mapping; got {type(entry).__name__}.",
        code="E_HANDLER_INVALID",
    )


def parse_handler_ref_list(
    raw: Any,
    *,
    site_label: str,
) -> list[HandlerRefDecl]:
    """Parse the value of a ``on_success:`` / ``on_failure:`` frontmatter key.

    ``None`` / missing → empty list (a common YAML shape). Anything other than
    ``None`` or a list raises :class:`ManifestError` with ``E_HANDLER_INVALID``.
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ManifestError(
            f"{site_label} must be a list of handler references; got {type(raw).__name__}.",
            code="E_HANDLER_INVALID",
        )
    return [_parse_one(entry, site_label=site_label, index=idx) for idx, entry in enumerate(raw)]
