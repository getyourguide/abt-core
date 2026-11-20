"""Terminal rendering for :class:`~abt.commands.dry_run.DryRunPlan` (split from plan builders)."""

from __future__ import annotations

from abt.cli._ui import plain
from abt.commands.dry_run import (
    DryRunPlan,
    RunAgentDryRunSection,
    TestDryRunSection,
)
from abt.infra.terminal_style import styled, use_color


def _sep(use_c: bool) -> None:
    line = styled("─" * 56, dim=True, use_c=use_c)
    plain(line)


def _render_run_agent(sec: RunAgentDryRunSection, use_c: bool) -> None:
    plain(
        styled("● ", fg="green", use_c=use_c)
        + styled("Run target", bold=True, use_c=use_c)
        + styled(
            f"  selector={sec.selector_label!r}",
            dim=True,
            use_c=use_c,
        )
    )
    plain(styled("  Execution order:", dim=True, use_c=use_c) + " " + " → ".join(sec.execution_order))
    for row in sec.agents:
        plain()
        plain(
            styled("  ✓ ", fg="green", use_c=use_c)
            + styled(row.name, fg="cyan", bold=True, use_c=use_c)
            + styled(
                f"  model={row.model_id}  "
                f"tools={row.tools_count}  skills={row.skills_count}  "
                f"sys_prompt_chars={row.system_prompt_chars}",
                dim=True,
                use_c=use_c,
            )
        )
        if row.activates:
            plain(styled(f"    subagents: {', '.join(row.activates)}", dim=True, use_c=use_c))
        if row.output_schema:
            schema_label = row.output_schema if isinstance(row.output_schema, str) else "(inline)"
            plain(styled(f"    output_schema: {schema_label}", dim=True, use_c=use_c))
    plain()
    plain(
        styled("  Prompt ", bold=True, use_c=use_c)
        + styled(
            f"stem/raw={sec.prompt_stem_or_raw!r}  resolved_chars={sec.resolved_prompt_chars}",
            dim=True,
            use_c=use_c,
        )
    )


def render_dry_run_plan(plan: DryRunPlan, *, use_c: bool | None = None) -> None:
    """Print a dry-run plan to stdout (TTY-aware colors)."""
    uc = use_color() if use_c is None else use_c
    title = styled("Dry-run plan", fg="cyan", bold=True, use_c=uc)
    plain(f"{title}  [{plan.command}]")
    plain(
        styled("  project: ", dim=True, use_c=uc)
        + plan.project_name
        + styled(f"  root={plan.project_root}", dim=True, use_c=uc)
    )
    plain(
        styled("  manifest schema: ", dim=True, use_c=uc)
        + plan.schema_version
        + styled(f"  profile model: {plan.profile_model_hint}", dim=True, use_c=uc)
    )
    _sep(uc)
    sec = plan.section
    if isinstance(sec, RunAgentDryRunSection):
        _render_run_agent(sec, uc)
    elif isinstance(sec, TestDryRunSection):
        plain(styled("● ", fg="green", use_c=uc) + styled("Test suites", bold=True, use_c=uc))
        if not sec.suites:
            plain(styled("  ▲ No matching test suites.", fg="yellow", use_c=uc))
        for su in sec.suites:
            plain()
            plain(
                styled("  ✓ ", fg="green", use_c=uc)
                + styled(su.agent, fg="cyan", bold=True, use_c=uc)
                + styled(f"  cases={su.case_count}", dim=True, use_c=uc)
            )
            for c in su.cases:
                plain(
                    styled(f"    · {c.name}", use_c=uc)
                    + styled(
                        f"  checks: {c.assertion_summary}  prompt_chars={c.prompt_chars}",
                        dim=True,
                        use_c=uc,
                    )
                )
                plain(styled(f"      preview: {c.prompt_preview}", dim=True, use_c=uc))
    _sep(uc)
    plain(styled("No LLM calls or test execution performed.", dim=True, use_c=uc))


def render_dry_run_plan_for_cli(plan: DryRunPlan) -> None:
    """Print a dry-run plan using :func:`use_color` (respects TTY and ``NO_COLOR``)."""
    render_dry_run_plan(plan, use_c=use_color())


__all__ = ["render_dry_run_plan", "render_dry_run_plan_for_cli"]
