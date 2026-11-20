"""Unit tests for ``abt doctor`` baselines (``--baseline`` / ``--write-baseline``)."""

from __future__ import annotations

from pathlib import Path

import orjson
import pytest

from abt.doctor.baseline import load_baseline, write_baseline
from abt.doctor.models import DoctorFinding, DoctorReport


def _finding(agent: str, rule: str, severity: str = "warning", message: str = "m") -> DoctorFinding:
    return DoctorFinding(agent=agent, rule=rule, severity=severity, message=message)


def test_write_then_load_round_trips_agent_and_rule(tmp_path: Path) -> None:
    report = DoctorReport(findings=(_finding("b", "r2"), _finding("a", "r1")), agents_checked=2)
    path = tmp_path / "doctor-baseline.json"
    assert write_baseline(report, path) == 2
    assert load_baseline(path) == {("a", "r1"), ("b", "r2")}


def test_baseline_file_is_stable_for_review_and_diffs(tmp_path: Path) -> None:
    findings = (_finding("b", "r2"), _finding("a", "r1"), _finding("a", "r1", message="same finding, new numbers"))
    path = tmp_path / "doctor-baseline.json"
    write_baseline(DoctorReport(findings=findings, agents_checked=2), path)
    assert orjson.loads(path.read_bytes()) == {
        "version": 1,
        "findings": [{"agent": "a", "rule": "r1"}, {"agent": "b", "rule": "r2"}],
    }
    assert path.read_text().endswith("\n")


def test_message_changes_do_not_make_a_baselined_finding_new() -> None:
    baselined = frozenset({("a", "context_bloat")})
    report = DoctorReport(findings=(_finding("a", "context_bloat", message="~31% of 200,000"),), agents_checked=1)
    assert report.count_at_or_above("warning", baselined=baselined) == 0


def test_count_at_or_above_still_counts_a_new_rule_on_a_baselined_agent() -> None:
    baselined = frozenset({("a", "r1")})
    report = DoctorReport(findings=(_finding("a", "r1"), _finding("a", "r2")), agents_checked=1)
    assert report.count_at_or_above("warning", baselined=baselined) == 1


def test_an_empty_baseline_file_is_valid(tmp_path: Path) -> None:
    path = tmp_path / "b.json"
    write_baseline(DoctorReport(findings=(), agents_checked=1), path)
    assert load_baseline(path) == frozenset()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "not found"),
        (b"{broken", "not valid JSON"),
        (b"[]", "version 1"),
        (b'{"version": 2, "findings": []}', "version 1"),
        (b'{"version": 1, "findings": [{"agent": "a"}]}', "malformed"),
        (b'{"version": 1, "findings": ["a"]}', "malformed"),
    ],
)
def test_load_baseline_rejects_unusable_files(tmp_path: Path, content: bytes | None, message: str) -> None:
    path = tmp_path / "b.json"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(ValueError, match=message):
        load_baseline(path)
