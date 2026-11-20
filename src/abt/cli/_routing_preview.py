"""Terminal preview for ``--auto`` routing (used by run)."""

from __future__ import annotations

import sys

from abt.commands.routing import RoutingDecision, routing_preview_target_and_kind
from abt.infra.terminal_style import styled, use_color


def _routing_kind_badge(kind: str, *, uc: bool) -> str:
    """Match discover-style badges — every routing target is an agent."""
    if not uc:
        return f"[{kind}]"
    return styled(f" {kind} ", fg="black", bg="cyan", bold=True, use_c=True)


def emit_routing_preview(query: str, decision: RoutingDecision) -> None:
    spec, kind = routing_preview_target_and_kind(decision)
    uc = use_color(sys.stderr)
    w = sys.stderr.write
    w("\n")
    if uc:
        w(styled("Routing", fg="cyan", bold=True, use_c=True) + f': "{query}"\n\n')
        w(f"  {styled('Target', fg='white', dim=True, use_c=True)}     ")
        w(styled(spec, fg="cyan", bold=True, use_c=True))
        w(" ")
        w(_routing_kind_badge(kind, uc=uc))
        w("\n")
        w(f"  {styled('Reason', fg='white', dim=True, use_c=True)}     {decision.reason}\n")
    else:
        w(f'Routing: "{query}"\n\n')
        w(f"  Target     {spec} [{kind}]\n")
        w(f"  Reason     {decision.reason}\n")
    w("\n")
