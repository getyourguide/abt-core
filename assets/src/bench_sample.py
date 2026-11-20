"""Print an `abt bench` report for the README picture.

A real bench run spends model tokens and its numbers change from run to run. This feeds fixed, made-up run records
through abt's own report renderer, so the layout, wording and colour are exactly what `abt bench` prints.

    uv run python assets/src/bench_sample.py
"""

from abt.bench.execute import NodeOutput, RunRecord
from abt.bench.report import BenchSummary, CaseRuns, SideResult, render_text, verdict_mark
from abt.bench.run import _print_report
from abt.evaluation.checks import CheckResult

# (case, tokens on main, tokens with the change, seconds on main, seconds with the change)
CASES = [
    ("late_refund", 2310, 1490, 9.4, 6.1),
    ("double_charge", 2050, 1380, 8.8, 5.9),
    ("outage", 1720, 1210, 7.2, 5.4),
    ("wrong_date", 2240, 1470, 9.0, 6.0),
    ("lost_voucher", 1980, 1300, 8.1, 5.6),
    ("guide_no_show", 2480, 1620, 10.2, 6.8),
    ("price_mismatch", 2120, 1410, 8.7, 5.8),
    ("gift_card", 1890, 1260, 7.9, 5.5),
    ("language_switch", 2390, 1550, 9.8, 6.4),
    ("group_booking", 2150, 1440, 8.9, 6.0),
]


def _side(name: str, ref: str, tokens_at: int, seconds_at: int) -> SideResult:
    cases = {}
    for case in CASES:
        record = RunRecord(
            ok=True,
            nodes={"triage": NodeOutput(text="refunds", tokens=case[tokens_at])},
            path=("support_thread", "triage"),
            tokens=case[tokens_at],
            elapsed=case[seconds_at],
        )
        checks = [CheckResult(label='triage says "routes the message correctly"', passed=True, kind="says")]
        cases[case[0]] = CaseRuns(records=[record], checks=[checks])
    return SideResult(name=name, ref=ref, cases=cases)


summary = BenchSummary(
    name="support_ticket",
    workflow="support_ticket",
    runs=1,
    judge="",
    candidate=_side("your changes", "lean-triage @ a1b2c3d", 2, 4),
    baseline=_side("main", "main @ 9f8e7d6 (merge-base)", 1, 3),
)
_print_report(render_text(summary, results_dir="target/bench/20260923T101500-support_ticket"), verdict_mark(summary))
