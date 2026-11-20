"""Merge `config.handlers` project defaults with per-site frontmatter chains.

Precedence (lowest → highest, concatenated in source order):

1. ``config.handlers.agent_defaults`` — platform-team defaults (source=``config``).
2. Per-agent frontmatter ``on_success`` / ``on_failure`` —
   per-site overrides (source=``frontmatter``).

Dedup: if a ``(class_name, kwargs_hash)`` pair repeats in the merged chain the
second occurrence is dropped with a DEBUG log. This matches the plan rule
"avoid double-firing when a user manually copies a default into frontmatter".
"""

from __future__ import annotations

from abt.contracts.handlers import HandlerUseSiteRef
from abt.log import get_logger

__all__ = ["merge_chain"]

logger = get_logger(__name__)


def merge_chain(
    *chains: tuple[HandlerUseSiteRef, ...] | list[HandlerUseSiteRef],
    site_label: str = "",
) -> tuple[HandlerUseSiteRef, ...]:
    """Concatenate ordered chains; drop repeated ``(class_name, kwargs_hash)`` pairs."""
    out: list[HandlerUseSiteRef] = []
    seen: set[tuple[str, str]] = set()
    for chain in chains:
        for ref in chain:
            key = (ref.class_name, ref.kwargs_hash)
            if key in seen:
                logger.debug(
                    "handlers: skipping duplicate use-site %s %s at %s (same class + kwargs)",
                    ref.class_name,
                    ref.kwargs_hash,
                    site_label or "(unknown)",
                )
                continue
            seen.add(key)
            out.append(ref)
    return tuple(out)
