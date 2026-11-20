"""``abt bench`` — compare a workflow on your checkout against its baseline."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path

import rich_click as click

from abt.cli._options import PROFILES_DIR_OPTION_HELP, PROJECT_ROOT_OPTION_HELP, parse_cli_template_vars
from abt.exceptions import AbtError


def _not_nan(_ctx: click.Context, _param: click.Parameter, value: float | None) -> float | None:
    # FloatRange lets nan through (every comparison with it is false), and the gate would then always fail.
    if value is not None and math.isnan(value):
        raise click.BadParameter("must be a number")
    return value


@click.command(
    "bench",
    help=(
        "Check whether your changes made a workflow better, worse or costlier. Runs benchmarks/*.yaml with your "
        "changes and without them (the baseline: where you forked from the default branch), then compares pass "
        "rate and token usage. Nothing is sent."
    ),
    epilog=(
        "Examples:\n\n  abt bench -s support_ticket\n\n  abt bench -s support_ticket --against v1.4 --runs 5"
        "\n\n  abt bench -s support_ticket -n late_refund\n\n  abt bench -s support_ticket --export cases.jsonl"
    ),
)
@click.option(
    "-s", "--select", "select", default=None, help="Benchmark name (the file name under benchmarks/). Omit to run all."
)
@click.option("-n", "--name", "test_name", default=None, help="Run only the case with this exact name.")
@click.option("--against", default=None, help="Git ref to compare with. Default: merge-base with the default branch.")
@click.option("--no-baseline", is_flag=True, default=False, help="Just score your changes; don't compare.")
@click.option(
    "--runs",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help="How many times to run each case on each side; more runs make the comparison steadier.",
)
@click.option(
    "--fail-on-regression", is_flag=True, default=False, help="Exit 1 when quality is clearly worse than the baseline."
)
@click.option(
    "--fail-on-quality-drop",
    type=click.FloatRange(min=0, min_open=True, max=100),  # 0 points can never be proven
    default=None,
    metavar="POINTS",
    callback=_not_nan,
    help="Exit 1 unless the results confirm quality dropped by less than POINTS points of pass rate (0-100).",
)
@click.option(
    "--fail-on-token-increase",
    type=click.FloatRange(min=0, min_open=True),
    default=None,
    metavar="PCT",
    callback=_not_nan,
    help="Exit 1 when tokens for a typical case clearly grew by more than PCT percent (not the total).",
)
@click.option(
    "--changed-only",
    is_flag=True,
    default=False,
    help="Skip benchmarks whose workflow and benchmark file are unchanged from the baseline.",
)
@click.option("--output-md", default=None, metavar="PATH", help="Also write a Markdown summary (for PR comments).")
@click.option(
    "--export",
    default=None,
    metavar="PATH",
    help="Write the cases as JSONL dataset rows instead of running.",
)
@click.option("--vars", "vars_raw", default=None, help="Template vars (YAML/JSON), applied to both sides.")
@click.option("--project-root", default=".", help=PROJECT_ROOT_OPTION_HELP)
@click.option("--profiles-dir", default=None, help=PROFILES_DIR_OPTION_HELP)
@click.option("--target", default=None, help="Profile target (profiles.yaml outputs.<target>).")
def _bench_cmd(
    select: str | None,
    test_name: str | None,
    against: str | None,
    no_baseline: bool,
    runs: int,
    fail_on_regression: bool,
    fail_on_quality_drop: float | None,
    fail_on_token_increase: float | None,
    changed_only: bool,
    output_md: str | None,
    export: str | None,
    vars_raw: str | None,
    project_root: str,
    profiles_dir: str | None,
    target: str | None,
) -> None:
    from abt.bench import BenchOptions, run_bench

    gates = {
        "--fail-on-regression": fail_on_regression,
        "--fail-on-quality-drop": fail_on_quality_drop is not None,
        "--fail-on-token-increase": fail_on_token_increase is not None,
    }
    if no_baseline and any(gates.values()):
        names = ", ".join(flag for flag, on in gates.items() if on)
        raise AbtError(f"{names} needs a baseline; drop --no-baseline.", code="E_CLI_USAGE")

    if no_baseline and changed_only:
        raise AbtError("--changed-only needs a baseline; drop --no-baseline.", code="E_CLI_USAGE")

    try:
        cli_vars = parse_cli_template_vars(vars_raw)
    except click.BadParameter as exc:
        raise AbtError(str(exc), code="E_CLI_USAGE") from exc
    opts = BenchOptions(
        project_root=Path(project_root),
        select=select,
        test_name=(test_name or "").strip() or None,
        against=against,
        no_baseline=no_baseline,
        runs=runs,
        profiles_dir=profiles_dir,
        target=target,
        vars=cli_vars or None,
        output_md=output_md,
        fail_on_regression=fail_on_regression,
        fail_on_quality_drop=fail_on_quality_drop,
        fail_on_token_increase=fail_on_token_increase,
        export=export,
        changed_only=changed_only,
    )
    raise SystemExit(asyncio.run(run_bench(opts)))
