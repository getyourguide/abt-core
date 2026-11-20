"""Unit tests for ``abt.testing.reporter``."""

from __future__ import annotations

import io

import pytest

from abt.testing.models import AssertionResult, TestCaseResult
from abt.testing.reporter import print_report


def _report(monkeypatch: pytest.MonkeyPatch, results: list[TestCaseResult], *, color: bool = False) -> str:
    if color:
        monkeypatch.delenv("NO_COLOR", raising=False)
    else:
        monkeypatch.setenv("NO_COLOR", "1")
    err = io.StringIO()
    if color:
        err.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr("abt.testing.reporter.sys.stderr", err)
    print_report(results)
    return err.getvalue()


def _check(label: str, passed: bool, reason: str = "", **kw: object) -> AssertionResult:
    return AssertionResult(type="says", label=label, passed=passed, reason=reason, **kw)


def test_print_report_lists_tests_and_only_failing_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    results = [
        TestCaseResult(
            agent="triage",
            test_name="late refund",
            passed=True,
            assertions=[_check('says "mentions 84 EUR"', True, judge_model_id="m")],
        ),
        TestCaseResult(
            agent="triage",
            test_name="outage",
            passed=False,
            assertions=[
                _check('says "asks for the order"', False, "it doesn't ask", judge_model_id="m"),
                _check("called lookup", True),
            ],
        ),
    ]
    text = _report(monkeypatch, results)
    assert text.splitlines() == [
        "  ✓ triage · late refund",
        "  ✗ triage · outage",
        """      ✗ says "asks for the order" (it doesn't ask)""",
        "",
        "1 of 2 tests passed · judge m",
    ]


def test_print_report_run_error(monkeypatch: pytest.MonkeyPatch) -> None:
    results = [TestCaseResult(agent="a2", test_name="t2", passed=False, assertions=[], run_error="boom\nmore")]
    text = _report(monkeypatch, results)
    assert "  ✗ a2 · t2\n      ✗ run failed (boom more)\n" in text
    assert text.endswith("0 of 1 test passed\n")


def test_print_report_stability_row(monkeypatch: pytest.MonkeyPatch) -> None:
    stability = AssertionResult(
        type="stability",
        passed=False,
        reason="agent run failed: timeout",
        label="passed 1 of 2 runs, needs 100%",
    )
    rows = [TestCaseResult(agent="ag", test_name="flaky", passed=False, assertions=[stability], run_error="timeout")]
    text = _report(monkeypatch, rows)
    assert "✗ run failed (timeout)" in text
    assert "✗ passed 1 of 2 runs, needs 100% (agent run failed: timeout)" in text


def test_print_report_comparison_arms_list_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    judge = AssertionResult(type="says", passed=True, label='says "is clear"')
    row = TestCaseResult(
        agent="leaf",
        test_name="cmp::leaf",
        passed=True,
        assertions=[judge],
        display_kind="comparison_arm",
        scenario_title="cmp",
        row_caption="Arm · leaf",
    )
    text = _report(monkeypatch, [row])
    assert '  ✓ cmp · Arm · leaf\n      ✓ says "is clear"\n' in text


def test_print_report_singular_rows_use_scenario_title(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        TestCaseResult(
            agent="model-leaf",
            test_name="cmp::model-leaf",
            passed=True,
            assertions=[],
            display_kind="comparison_arm",
            scenario_title="cmp",
            row_caption="Arm · model-leaf",
        ),
        TestCaseResult(
            agent="a1",
            test_name="conv::turn_1",
            passed=True,
            assertions=[],
            display_kind="conversation_turn",
            scenario_title="conv",
            row_caption="Turn 1",
        ),
    ]
    text = _report(monkeypatch, rows)
    assert "  ✓ cmp · Arm · model-leaf" in text
    assert "  ✓ conv · Turn 1" in text
    assert "cmp::model-leaf" not in text


def test_print_report_colored_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [TestCaseResult(agent="x", test_name="y", passed=True, assertions=[])]
    text = _report(monkeypatch, rows, color=True)
    assert "\x1b[" in text
    assert "1 of 1 test passed" in text
