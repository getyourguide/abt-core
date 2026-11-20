"""Compile-time kwarg validation + Jinja rendering for handler use-sites.

Given a parsed :class:`~abt.core.handlers.refs.HandlerRefDecl` and a
:class:`~abt.core.handlers.registry.DiscoveredHandler`, :func:`validate_use_site`
checks that every supplied kwarg exists in ``__init__`` (unless the class
accepts ``**kwargs``) and that no required parameter is missing. String values
containing ``{{`` are rendered with :class:`~abt.context.VarCallable` through
the shared ``render_io_config_value`` helper so compile-time ``var('name')``
placeholders resolve to concrete values in the manifest. ``env_var('NAME')`` calls stay verbatim
(they are routinely tokens or webhook URLs) and are resolved when the handler is built.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from abt.context import VarCallable
from abt.context.io_config_template import references_env_var, render_io_config_value
from abt.core.handlers.refs import HandlerRefDecl
from abt.core.handlers.registry import HandlerRegistry
from abt.exceptions import ManifestError

__all__ = [
    "ValidatedHandlerUseSite",
    "kwargs_hash_for",
    "render_use_site_kwargs",
    "validate_use_site",
]


@dataclass(frozen=True, slots=True)
class ValidatedHandlerUseSite:
    """One compile-validated handler reference with rendered kwargs."""

    class_name: str
    kwargs_rendered: dict[str, Any]
    kwargs_hash: str
    deferred_kwargs: tuple[str, ...] = ()


def _render_one(value: Any, *, var_callable: VarCallable) -> Any:
    return render_io_config_value(value, var_callable=var_callable, strict=True, defer_env_var=True)


def render_use_site_kwargs(
    raw: dict[str, Any],
    *,
    var_callable: VarCallable | None,
) -> dict[str, Any]:
    """Jinja-render every string value in *raw* against *var_callable*.

    When *var_callable* is ``None`` the kwargs are returned unchanged (useful
    at manifest round-trip time when the kwargs have already been rendered).
    """
    if var_callable is None:
        return dict(raw)
    out: dict[str, Any] = {}
    for k, v in raw.items():
        out[k] = _render_one(v, var_callable=var_callable)
    return out


def kwargs_hash_for(kwargs: dict[str, Any]) -> str:
    """Stable short digest over sorted kwargs; used for dedup + manifest id."""
    try:
        payload = json.dumps(kwargs, sort_keys=True, default=str)
    except TypeError:
        payload = repr(sorted(kwargs.items()))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _site_prefix(site_label: str, event: str, index: int) -> str:
    return f"{site_label} {event}[{index}]"


def validate_use_site(
    decl: HandlerRefDecl,
    *,
    registry: HandlerRegistry,
    site_label: str,
    event: str,
    index: int,
    var_callable: VarCallable | None,
) -> ValidatedHandlerUseSite:
    """Validate *decl* against *registry* and render its kwargs.

    Raises :class:`ManifestError` with the stable ``E_HANDLER_*`` code on the
    first failure. Checks, in order:

    1. The class name is in *registry* (``E_HANDLER_UNKNOWN``).
    2. Every supplied kwarg is declared on ``__init__`` (``E_HANDLER_INVALID_KWARG``).
       Skipped when the handler's ``__init__`` accepts ``**kwargs``.
    3. Every required ``__init__`` param is provided (``E_HANDLER_MISSING_KWARG``).
    """
    name = decl.class_name
    handler = registry.get(name)
    if handler is None:
        known = ", ".join(sorted(registry)) or "(none registered)"
        raise ManifestError(
            f"{_site_prefix(site_label, event, index)}: unknown handler {name!r}. Known handlers: {known}",
            code="E_HANDLER_UNKNOWN",
        )

    rendered = render_use_site_kwargs(decl.kwargs, var_callable=var_callable)
    deferred = tuple(k for k, v in decl.kwargs.items() if var_callable is not None and references_env_var(v))

    declared_names = {p.name for p in handler.init_signature}
    required_names = {p.name for p in handler.init_signature if p.required}
    supplied_names = set(rendered)

    if not handler.accepts_var_keyword:
        unknown = supplied_names - declared_names
        if unknown:
            joined = ", ".join(sorted(unknown))
            raise ManifestError(
                f"{_site_prefix(site_label, event, index)} {name}: unknown kwarg(s): {joined}. "
                f"Declared: {sorted(declared_names) or '(none)'}.",
                code="E_HANDLER_INVALID_KWARG",
            )

    missing = required_names - supplied_names
    if missing:
        joined = ", ".join(sorted(missing))
        raise ManifestError(
            f"{_site_prefix(site_label, event, index)} {name}: missing required kwarg(s): {joined}.",
            code="E_HANDLER_MISSING_KWARG",
        )

    # Optional value check. Compile cannot instantiate a handler (constructors may do I/O), so a
    # handler that needs one can check its kwargs here without side effects. A deferred kwarg is
    # still a template, so the check runs once it is rendered, when the handler is built.
    check_values = getattr(handler.handler_cls, "validate_kwargs", None)
    if check_values is not None and not deferred:
        try:
            check_values(rendered)
        except ValueError as exc:
            raise ManifestError(
                f"{_site_prefix(site_label, event, index)} {name}: {exc}",
                code="E_HANDLER_INVALID_KWARG",
            ) from exc

    return ValidatedHandlerUseSite(
        class_name=name,
        kwargs_rendered=rendered,
        kwargs_hash=kwargs_hash_for(rendered),
        deferred_kwargs=deferred,
    )
