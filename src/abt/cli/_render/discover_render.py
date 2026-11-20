"""Terminal rendering for :mod:`abt.commands.discover` results.

Kept in ``commands/`` (not ``cli/``) so ``cli/discover.py`` only touches Click
and this module — no direct manifest imports in the CLI layer (B6). The
renderers here operate on :class:`~abt.artifacts.WritableManifest` and on
:class:`DiscoverMatch` items produced by the LLM-backed ranker.
"""

from __future__ import annotations

import sys

import orjson

from abt.artifacts import WritableManifest
from abt.cli._ui import plain
from abt.commands.discover import (
    DiscoverKind,
    DiscoverMatch,
    build_agent_catalog,
    discover_matches_for_json,
    discover_output_description,
    dry_run_catalog_json_all,
)
from abt.infra.terminal_style import styled, use_color

__all__ = [
    "render_discover_catalog",
    "render_discover_catalog_json",
    "render_discover_human",
    "render_discover_matches_json",
]


# (short label, click fg for badge text, click bg for badge when color on)
_TYPE_BADGE_STYLES: dict[DiscoverKind, tuple[str, str, str]] = {
    DiscoverKind.AGENTS: ("Agent", "black", "cyan"),
}


def _format_type_badge(kind: DiscoverKind, *, uc: bool) -> str:
    label, fg, bg = _TYPE_BADGE_STYLES[kind]
    if not uc:
        return f"[{label}]"
    return styled(f" {label} ", fg=fg, bg=bg, bold=True, use_c=True)


def _name_color_for_kind(kind: DiscoverKind) -> str:
    _, _, bg = _TYPE_BADGE_STYLES[kind]
    return "bright_magenta" if "magenta" in bg else "cyan"


def render_discover_human(
    query: str,
    matches: list[DiscoverMatch],
    manifest: WritableManifest,
    *,
    uc: bool | None = None,
) -> None:
    """Render LLM-ranked matches to stdout as a human-readable list."""
    if uc is None:
        uc = use_color(sys.stdout)
    title = f'Discover: "{query}"'
    plain(styled(title, bold=True, use_c=True) if uc else title)
    plain("")

    if not matches:
        hint = "Nothing scored above the match threshold. Refine your task or browse the project with `abt list`."
        plain(styled(hint, dim=True, use_c=True) if uc else hint)
        return

    name_w = max(len(m.name) for m in matches)
    for i, m in enumerate(matches, start=1):
        desc = discover_output_description(m, manifest)
        score_s = f"{m.score:g}/10"
        badge = _format_type_badge(m.kind, uc=uc)
        nm_color = _name_color_for_kind(m.kind)
        idx = f"{i}."
        if uc:
            idx_s = styled(idx, dim=True, use_c=True)
            nm = styled(m.name.ljust(name_w), fg=nm_color, bold=True, use_c=True)
            sc = styled(score_s.rjust(6), fg="yellow", use_c=True)
            plain(f"{idx_s} {badge}  {nm}  {sc}")
            if desc:
                plain(styled(f"         {desc}", dim=True, use_c=True))
            plain(styled(f"         {m.reason}", dim=True, use_c=True))
        else:
            plain(f"{idx} {badge}  {m.name.ljust(name_w)}  {score_s.rjust(6)}")
            if desc:
                plain(f"         {desc}")
            plain(f"         {m.reason}")
        if i < len(matches):
            plain("")


def render_discover_matches_json(
    matches: list[DiscoverMatch],
    manifest: WritableManifest,
) -> None:
    """Emit ``--json`` payload for ranked matches."""
    payload = discover_matches_for_json(matches, manifest)
    plain(orjson.dumps(payload, option=orjson.OPT_INDENT_2, default=lambda x: str(x)).decode())


def render_discover_catalog(manifest: WritableManifest, *, uc: bool | None = None) -> None:
    """Render the full agents catalog (``--dry-run``)."""
    if uc is None:
        uc = use_color(sys.stdout)
    if manifest.agents:
        h = "Agents"
        plain(styled(h, bold=True, fg="cyan", use_c=uc) if uc else h)
        plain(build_agent_catalog(manifest) or "(none)")
    else:
        plain("(empty manifest: no agents)")


def render_discover_catalog_json(manifest: WritableManifest) -> None:
    """Emit ``--dry-run --json`` full catalog payload."""
    plain(
        orjson.dumps(
            dry_run_catalog_json_all(manifest),
            option=orjson.OPT_INDENT_2,
            default=lambda x: str(x),
        ).decode()
    )
