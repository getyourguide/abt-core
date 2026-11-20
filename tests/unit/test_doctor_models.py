"""Unit tests for ``DoctorReport`` severity thresholds (``abt doctor --fail-on``)."""

from __future__ import annotations

import pytest

from abt.doctor.models import DoctorFinding, DoctorReport


def _report(*severities: str) -> DoctorReport:
    findings = tuple(DoctorFinding(agent="a", rule="r", severity=s, message="m") for s in severities)
    return DoctorReport(findings=findings, agents_checked=1)


@pytest.mark.parametrize(
    ("severities", "threshold", "expected"),
    [
        ((), "warning", 0),
        (("info",), "warning", 0),
        (("warning",), "warning", 1),
        (("warning",), "error", 0),
        (("info", "error", "warning", "warning"), "warning", 3),
        (("info", "error"), "error", 1),
        (("error",), "error", 1),
    ],
)
def test_count_at_or_above(severities: tuple[str, ...], threshold: str, expected: int) -> None:
    assert _report(*severities).count_at_or_above(threshold) == expected


def test_count_at_or_above_ignores_a_plugin_finding_with_an_unknown_severity() -> None:
    assert _report("critical", "error").count_at_or_above("warning") == 1
