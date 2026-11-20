"""Runtime gating shared by sources (inputs) and exposures (outputs).

Both resolve a resource's templated ``config`` against runtime vars and its
``credentials:`` namespace before calling a plugin; these helpers are the one
place the "is it ready?" checks and freshness actions live.
"""

from __future__ import annotations

from typing import Any, Protocol

from abt.context import VarCallable
from abt.context.jinja_refs import extract_config_var_names
from abt.io_models import FreshnessAction
from abt.log import get_logger

logger = get_logger(__name__)


class _TemplatedResource(Protocol):
    io_required_var_names: tuple[str, ...]
    config: dict[str, Any]


def has_credentials(creds: dict[str, str]) -> bool:
    """True when any credential value in the namespace is non-blank."""
    return any(str(value or "").strip() for value in creds.values())


def apply_freshness(action: FreshnessAction, *, message: str) -> bool:
    """Apply a freshness *action*: ``error`` raises, ``warn`` logs, ``skip`` is silent. Returns False."""
    if action == "error":
        raise ValueError(message)
    if action == "warn":
        logger.warning(message)
    return False


def missing_template_vars(resource: _TemplatedResource, var_callable: VarCallable) -> list[str]:
    """Required template vars that are blank at runtime (works after compile replaces ``config`` templates)."""
    required = (
        set(resource.io_required_var_names)
        if resource.io_required_var_names
        else extract_config_var_names(resource.config)[0]
    )
    return [name for name in sorted(required) if not str(var_callable(name, "")).strip()]


__all__ = ["apply_freshness", "has_credentials", "missing_template_vars"]
