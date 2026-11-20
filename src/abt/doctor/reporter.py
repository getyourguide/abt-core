"""Text and JSON rendering for ``abt doctor``.

Pure string builders: the CLI prints them through ``abt.cli._ui`` so output is redacted in one place, and
``abt.doctor`` never imports from ``abt.cli``.
"""

from __future__ import annotations

import textwrap
from dataclasses import asdict

import orjson

from abt.doctor.models import DoctorFinding, DoctorReport
from abt.infra.terminal_style import styled

# Passing agents are listed inline; wrap so a project with dozens of them stays readable.
_OK_WIDTH = 100
_MUTE_HINT = " Mute a rule: doctor.disable: [rule_id] in the agent's frontmatter, or config.doctor.disable in abt.yaml."


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _finding_lines(f: DoctorFinding, *, color: bool) -> list[str]:
    if f.severity == "error":
        badge = styled("✖ ERROR", fg="red", bold=True, use_c=color)
    elif f.severity == "warning":
        badge = styled("▲ WARN ", fg="yellow", bold=True, use_c=color)
    else:
        badge = styled("ℹ INFO ", fg="blue", bold=True, use_c=color)
    rule = f.rule + (styled(" ◆ DEEP", fg="magenta", bold=True, use_c=color) if f.from_llm else "")
    lines = [f"   {badge} {styled(rule, dim=True, use_c=color)}", styled(f"           {f.message}", use_c=color)]
    if f.tip:
        lines.append(styled(f"           Tip: {f.tip}", dim=True, use_c=color))
    lines.append("")
    return lines


def _summary(report: DoctorReport) -> tuple[str, str]:
    """``(mark, sentence)``: ✓ nothing to fix, ! warnings, ✗ errors."""
    n_err, n_warn, n_info = (sum(1 for f in report.findings if f.severity == s) for s in ("error", "warning", "info"))
    counts = [(n_err, _count(n_err, "error")), (n_warn, _count(n_warn, "warning")), (n_info, f"{n_info} info")]
    parts = [text for n, text in counts if n]
    sentence = f"{_count(report.agents_checked, 'agent')} checked: {', '.join(parts) or 'no findings'}"
    if report.suppressed:
        sentence += f" ({report.suppressed} suppressed)"
    return ("✗" if n_err else "!" if n_warn else "✓"), sentence + "."


_MARK_STYLES = {"✓": {"fg": "green"}, "!": {"fg": "yellow"}, "✗": {"fg": "red"}}


def _headline(report: DoctorReport, *, color: bool) -> list[str]:
    mark, sentence = _summary(report)
    if report.agents_checked == 0:
        mark = "✗"
        first = "No agents were checked."
    else:
        return [styled(f"{mark} {sentence}", bold=True, use_c=color, **_MARK_STYLES[mark])]
    lines = [styled(f"{mark} {first}", bold=True, use_c=color, **_MARK_STYLES[mark])]
    return [*lines, f"  {sentence}"]


def render_doctor_text(report: DoctorReport, *, color: bool, show_suppressed: bool = False) -> str:
    out = [*_headline(report, color=color), ""]

    by_agent: dict[str, list[DoctorFinding]] = {}
    for f in report.findings:
        by_agent.setdefault(f.agent, []).append(f)
    for name in sorted(by_agent):
        out.append(f" {styled('●', dim=True, use_c=color)} {styled(name, fg='cyan', bold=True, use_c=color)}")
        for f in by_agent[name]:
            out += _finding_lines(f, color=color)

    checked = list(report.agent_names_checked) or sorted(by_agent)
    ok = sorted(set(checked) - set(by_agent))
    if ok:
        words = [f"✓ {n}" for n in ok] + [f"— {_count(len(ok), 'agent')} OK"]
        rows = textwrap.wrap(
            " ".join(words),
            width=_OK_WIDTH,
            initial_indent=" ",
            subsequent_indent=" ",
            break_long_words=False,
            break_on_hyphens=False,
        )
        out += [styled(row, fg="green", bold=True, use_c=color) for row in rows] + [""]

    if show_suppressed and report.muted:
        out.append(styled(f" Suppressed ({len(report.muted)}):", dim=True, use_c=color))
        out += [styled(f"   {f.agent}  {f.rule}  {f.message}", dim=True, use_c=color) for f in report.muted]
        out.append("")
    if report.findings:
        out.append(styled(_MUTE_HINT, dim=True, use_c=color))
    return "\n".join(out).rstrip("\n")


def render_skipped_note(skipped_rules: tuple[str, ...]) -> str:
    """Say which checks stayed silent for lack of a model profile, so a clean report is not over-read."""
    return (
        f" Note: no model profile is active, so these checks could not run for every agent: {', '.join(skipped_rules)}."
    )


def _finding_json(finding: DoctorFinding) -> dict[str, object]:
    # ``subject`` only exists on project-scoped findings; leaving it out elsewhere keeps their keys unchanged.
    return {key: value for key, value in asdict(finding).items() if key != "subject" or value}


def render_doctor_json(report: DoctorReport, *, skipped_rules: tuple[str, ...] = ()) -> str:
    """The report as JSON with stable keys, for CI annotations and other tooling."""
    payload = {
        "agents_checked": report.agents_checked,
        "findings": [_finding_json(f) for f in report.findings],
        "suppressed": report.suppressed,
        "suppressed_findings": [_finding_json(f) for f in report.muted],
        "skipped_rules_no_profile": list(skipped_rules),
    }
    return orjson.dumps(payload, option=orjson.OPT_INDENT_2).decode()


__all__ = ["render_doctor_json", "render_doctor_text", "render_skipped_note"]
