"""Text and JSON rendering for ``abt doctor`` (verdict line, color on/off, OK collapse, suppressed, skipped)."""

from __future__ import annotations

import orjson

from abt.doctor.models import DoctorFinding, DoctorReport
from abt.doctor.reporter import render_doctor_json, render_doctor_text, render_skipped_note


def _finding(
    agent: str = "a",
    rule: str = "r",
    severity: str = "warning",
    *,
    message: str = "m",
    tip: str = "",
    from_llm: bool = False,
) -> DoctorFinding:
    return DoctorFinding(agent=agent, rule=rule, severity=severity, message=message, tip=tip, from_llm=from_llm)


def test_render_report_plain_all_branches() -> None:
    findings = (
        _finding("broken", "rule_llm", message="needs attention", tip="fix it", from_llm=True),
        _finding("broken", "rule_static", "info", message="FYI only"),
    )
    report = DoctorReport(findings=findings, agents_checked=3, agent_names_checked=("broken", "clean_a", "clean_b"))
    out = render_doctor_text(report, color=False)
    assert out.splitlines()[0] == "! 3 agents checked: 1 warning, 1 info."
    assert "needs attention" in out and "Tip: fix it" in out and "FYI only" in out and "DEEP" in out
    assert "✓ clean_a ✓ clean_b — 2 agents OK" in out


def test_verdict_mark_follows_the_worst_finding() -> None:
    def first(*severities: str) -> str:
        findings = tuple(_finding(severity=s) for s in severities)
        return render_doctor_text(DoctorReport(findings=findings, agents_checked=1), color=False).splitlines()[0]

    assert first() == "✓ 1 agent checked: no findings."
    assert first("info") == "✓ 1 agent checked: 1 info."
    assert first("warning", "warning") == "! 1 agent checked: 2 warnings."
    assert first("warning", "error") == "✗ 1 agent checked: 1 error, 1 warning."


def test_headline_is_colored_only_when_asked() -> None:
    report = DoctorReport(findings=(), agents_checked=1)
    assert "\x1b[" not in render_doctor_text(report, color=False)
    assert "\x1b[" in render_doctor_text(report, color=True)


def test_ok_line_uses_singular_for_one_agent() -> None:
    report = DoctorReport(findings=(), agents_checked=1, agent_names_checked=("alpha",))
    assert "✓ alpha — 1 agent OK" in render_doctor_text(report, color=False)


def test_ok_list_wraps_so_a_large_project_is_readable() -> None:
    """A project with dozens of passing agents must not render as one 1,000+ character line."""
    names = tuple(f"agent_with_a_long_name_{i:02d}" for i in range(40))
    report = DoctorReport(findings=(), agents_checked=40, agent_names_checked=names)
    out = render_doctor_text(report, color=False)
    assert all(len(line) <= 100 for line in out.splitlines()), out
    assert "agent_with_a_long_name_39" in out and "— 40 agents OK" in out


def test_report_issues_without_explicit_ok_list() -> None:
    """When ``agent_names_checked`` is empty, the OK list is derived from agents that had findings."""
    report = DoctorReport(findings=(_finding("only"),), agents_checked=1)
    assert "✓ only" not in render_doctor_text(report, color=False)


def test_summary_reports_suppressed_findings_and_show_suppressed_lists_them() -> None:
    muted = (_finding("a", "context_bloat", message="too big"),)
    report = DoctorReport(findings=(), agents_checked=1, muted=muted)
    out = render_doctor_text(report, color=False)
    assert out.splitlines()[0] == "✓ 1 agent checked: no findings (1 suppressed)."
    assert "context_bloat" not in out
    shown = render_doctor_text(report, color=False, show_suppressed=True)
    assert "Suppressed (1):" in shown and "a  context_bloat  too big" in shown


def test_no_agents_checked_is_a_failed_verdict() -> None:
    assert render_doctor_text(DoctorReport(findings=(), agents_checked=0), color=False).startswith(
        "✗ No agents were checked."
    )


def test_report_with_findings_ends_with_a_hint_on_how_to_mute() -> None:
    with_findings = render_doctor_text(DoctorReport(findings=(_finding(),), agents_checked=1), color=False)
    assert "config.doctor.disable" in with_findings.splitlines()[-1]
    assert "doctor.disable" not in render_doctor_text(DoctorReport(findings=(), agents_checked=1), color=False)


def test_render_doctor_json_has_stable_keys() -> None:
    finding = _finding(rule="r", tip="t", from_llm=True)
    muted = _finding("b", "ctx")
    report = DoctorReport(findings=(finding,), agents_checked=3, muted=(muted,))
    payload = orjson.loads(render_doctor_json(report, skipped_rules=("context_bloat",)))
    assert payload == {
        "agents_checked": 3,
        "findings": [{"agent": "a", "rule": "r", "severity": "warning", "message": "m", "tip": "t", "from_llm": True}],
        "suppressed": 1,
        "suppressed_findings": [
            {"agent": "b", "rule": "ctx", "severity": "warning", "message": "m", "tip": "", "from_llm": False}
        ],
        "skipped_rules_no_profile": ["context_bloat"],
    }


def test_render_doctor_json_includes_subject_only_when_a_finding_has_one() -> None:
    plain = _finding(rule="r")
    scoped = DoctorFinding(
        agent="(project)", rule="unknown_resource_type", severity="error", message="m", subject="source:alert"
    )
    payload = orjson.loads(render_doctor_json(DoctorReport(findings=(plain, scoped), agents_checked=1)))
    assert "subject" not in payload["findings"][0]
    assert payload["findings"][1]["subject"] == "source:alert"


def test_render_skipped_note_names_every_skipped_rule() -> None:
    out = render_skipped_note(("context_bloat", "aggressive_prompt_language"))
    assert "no model profile is active" in out
    assert "context_bloat, aggressive_prompt_language" in out
