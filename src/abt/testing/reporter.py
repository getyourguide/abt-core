"""Human-readable test reports (stderr), in the same shape as the ``abt bench`` report.

One line per test; under a failing test, only the checks that failed::

      ✓ triage · late refund
      ✗ triage · outage
          ✗ says "routes the ticket to refund" (it was routed to escalate)

    1 of 2 tests passed · judge gpt-4o-mini
"""

from __future__ import annotations

import sys

import rich_click as click

from abt.infra.terminal_style import styled, use_color
from abt.testing.models import AssertionResult, TestCaseResult


def _title(r: TestCaseResult) -> str:
    if r.display_kind != "suite" and r.scenario_title:
        return f"{r.scenario_title} · {r.row_caption or r.agent}"
    return f"{r.agent} · {r.test_name}"


def _check_line(a: AssertionResult) -> str:
    what = a.label or a.type
    detail = " ".join((a.reason or "").split())
    return f"{what} ({detail})" if detail else what


def _judges(results: list[TestCaseResult]) -> list[str]:
    return sorted({a.judge_model_id for r in results for a in r.assertions if a.judge_model_id})


def print_report(results: list[TestCaseResult]) -> None:
    """Print human-readable results to stderr."""
    uc = use_color(sys.stderr)
    ok_mark = styled("✓", fg="green", use_c=uc) if uc else "✓"
    fail_mark = styled("✗", fg="red", bold=True, use_c=uc) if uc else "✗"

    for r in results:
        click.echo(f"  {ok_mark if r.passed else fail_mark} {_title(r)}", err=True)
        # Comparison arms exist to compare arms side by side, so they list every check.
        shown = [a for a in r.assertions if not a.passed or r.display_kind == "comparison_arm"]
        lines = [f"✗ run failed ({' '.join(r.run_error.split())})"] if r.run_error else []
        lines += [f"{'✓' if a.passed else '✗'} {_check_line(a)}" for a in shown]
        for line in lines:
            text = f"      {line}"
            click.echo(styled(text, dim=True, use_c=uc) if uc else text, err=True)

    passed = sum(1 for r in results if r.passed)
    summary = f"{passed} of {len(results)} test{'s' if len(results) != 1 else ''} passed"
    judges = _judges(results)
    if judges:
        summary += f" · judge {', '.join(judges)}"
    click.echo("", err=True)
    if uc:
        fg = "green" if passed == len(results) else "red"
        click.echo(styled(summary, fg=fg, bold=True, use_c=True), err=True)
    else:
        click.echo(summary, err=True)


__all__ = ["print_report"]
