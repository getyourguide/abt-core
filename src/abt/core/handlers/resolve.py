"""Compile-time resolver: raw frontmatter → validated :class:`HandlerUseSiteRef` lists.

Single choke point reused by agent + workflow compile phases so both paths
apply the same parse → validate → render workflow.
"""

from __future__ import annotations

from typing import Any

from abt.context import VarCallable
from abt.contracts.handlers import HandlerUseSiteRef
from abt.core.handlers.kwargs import validate_use_site
from abt.core.handlers.refs import parse_handler_ref_list
from abt.core.handlers.registry import HandlerRegistry

__all__ = ["resolve_handler_use_sites"]


def resolve_handler_use_sites(
    raw: Any,
    *,
    registry: HandlerRegistry,
    site_label: str,
    event: str,
    var_callable: VarCallable | None,
    source: str = "frontmatter",
) -> list[HandlerUseSiteRef]:
    """Parse, validate, and render one frontmatter list into manifest refs.

    Returns an empty list for empty / missing input. Raises
    :class:`~abt.exceptions.ManifestError` on the first structural or
    validation failure (stable ``E_HANDLER_*`` codes).
    """
    decls = parse_handler_ref_list(raw, site_label=f"{site_label} {event}")
    out: list[HandlerUseSiteRef] = []
    for idx, decl in enumerate(decls):
        validated = validate_use_site(
            decl,
            registry=registry,
            site_label=site_label,
            event=event,
            index=idx,
            var_callable=var_callable,
        )
        out.append(
            HandlerUseSiteRef(
                class_name=validated.class_name,
                kwargs_rendered=validated.kwargs_rendered,
                kwargs_hash=validated.kwargs_hash,
                deferred_kwargs=validated.deferred_kwargs,
                source=source,  # type: ignore[arg-type]
            )
        )
    return out
