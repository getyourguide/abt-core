"""Paired comparison of two sides over the same cases (pure Python, no numpy)."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from functools import cache

#: The only threshold `abt bench` uses. Fixed on purpose, not a flag: see the "significance
#: threshold" note in https://github.com/getyourguide/abt-core/issues/407.
ALPHA = 0.05
#: Standard-normal quantile for 80% power (beta = 0.2, one-sided).
Z80 = 0.841621
#: The sign-flip test is exact while the distinct subset sums stay under this many (2**16); past it, it samples.
#: Pass/fail changes (one run per case) always stay under it. Pass-rate differences sit on a 1/runs grid, so the
#: count grows with cases * runs, and only cases with different run counts can reach the cap.
_MAX_SUMS = 2**16
_SAMPLES = 10_000
#: Case differences are multiples of 1/runs, so sums that differ by less than this are equal.
_EPS = 1e-9


@dataclass(frozen=True)
class Comparison:
    """Mean paired difference (candidate - baseline) with a two-sided p-value, and a 95% interval where one
    exists (``compare_pass_rates`` leaves it ``nan``: discrete pass/fail data has no interval that agrees with its test)."""

    n: int
    mean: float
    low: float
    high: float
    p: float = 1.0

    @property
    def significant(self) -> bool:
        return self.p < ALPHA

    @property
    def verdict(self) -> str:
        """``better`` / ``worse`` when the change is significant, else ``about the same``."""
        if not self.significant:
            return "about the same"
        return "better" if self.mean > 0 else "worse"


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the incomplete beta function (Numerical Recipes, ``betacf``)."""
    max_iter, eps, tiny = 200, 1e-12, 1e-30
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def _betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b), for 0 <= x <= 1."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_beta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x)
    front = math.exp(log_beta)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_test_p_value(t: float, df: int) -> float:
    """Two-sided p-value for a Student-t statistic *t* with *df* degrees of freedom."""
    if df <= 0:
        return 1.0
    x = df / (df + t * t)
    return _betainc(df / 2.0, 0.5, x)


@cache
def t_critical(df: int) -> float:
    """Two-sided critical value at ``ALPHA``: solved from ``t_test_p_value`` so interval and p-value agree."""
    if df < 1:
        return math.inf
    lo, hi = 0.0, 1e4
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if t_test_p_value(mid, df) > ALPHA else (lo, mid)
    return hi


def _flip_sums(magnitudes: list[float]) -> list[tuple[float, int]] | None:
    """``(subset sum, how many of the 2**k sign assignments give it)`` over *magnitudes*; flipping signs moves
    the total by 2 * sum. Equal sums are merged by a rounded key, but the float itself is carried unrounded so the
    error cannot build up (1/3 + 1/3 + 1/3 must stay a tie with 1.0). ``None`` once there are more than
    ``_MAX_SUMS`` distinct sums."""
    sums: dict[int, tuple[float, int]] = {0: (0.0, 1)}
    for m in magnitudes:
        nxt: dict[int, tuple[float, int]] = {}
        for total, count in sums.values():
            for new in (total, total + m):
                key = round(new / _EPS)
                kept, seen = nxt.get(key, (new, 0))
                nxt[key] = (kept, seen + count)
        if len(nxt) > _MAX_SUMS:
            return None
        sums = nxt
    return list(sums.values())


def sign_flip_mid_p(differences: list[float]) -> float:
    """Two-sided mid-p of the paired sign-flip (permutation) test on the sum of *differences*.

    Under "nothing changed" each case's difference is as likely to be +d as -d, so the observed sum is compared
    with every sign assignment. Exact whenever the outcomes can be enumerated (see ``_MAX_SUMS``), sampled (fixed seed) otherwise.
    Mid-p counts half the outcomes that tie with the observed sum, which keeps the test from being conservative
    on discrete data. For +/-1 differences it is exactly McNemar's mid-p test on the discordant pairs.
    """
    mags = [abs(d) for d in differences if abs(d) > _EPS]
    if not mags:
        return 1.0
    total, observed = sum(mags), abs(sum(d for d in differences if abs(d) > _EPS))  # nan counts as no change
    exact = _flip_sums(mags)
    if exact is not None:
        beyond = ties = 0
        for subset, count in exact:
            flipped = 2 * subset - total
            if flipped > observed + _EPS:
                beyond += count
            elif flipped > observed - _EPS:
                ties += count
        return min(1.0, (2 * beyond + ties) / 2 ** len(mags))  # integer numerator: 2**1024 does not fit a float
    rng = random.Random(0)  # noqa: S311 - a fixed-seed permutation sampler, not security randomness
    beyond, ties = 0, 1  # the observed assignment counts as one draw
    for _ in range(_SAMPLES):
        flipped = sum(m if rng.random() < 0.5 else -m for m in mags)
        if flipped > observed + _EPS:
            beyond += 1
        elif flipped > observed - _EPS:
            ties += 1
    return min(1.0, 2 * (beyond + ties / 2) / (_SAMPLES + 1))


def flips_needed(against: int) -> int:
    """Fewest flips in one direction that make ``sign_flip_mid_p`` fall under ``ALPHA`` against *against* the other
    way (5 when none: 4-0 gives 0.0625, 5-0 gives 0.031; 6-1 still misses at 0.070)."""
    m = against + 1
    while sign_flip_mid_p([1.0] * m + [-1.0] * against) >= ALPHA:
        m += 1
    return m


def paired(differences: list[float]) -> Comparison:
    n = len(differences)
    if n == 0:
        return Comparison(0, 0.0, 0.0, 0.0, 1.0)
    mean = sum(differences) / n
    if n == 1:
        return Comparison(1, mean, -math.inf, math.inf, 1.0)  # can't estimate variance from one point
    var = sum((d - mean) ** 2 for d in differences) / (n - 1)
    df = n - 1
    se = math.sqrt(var / n)
    half = t_critical(df) * se
    p = t_test_p_value(mean / se, df) if se > 0 else (1.0 if mean == 0 else 0.0)
    return Comparison(n, mean, mean - half, mean + half, p)


def compare_pass_rates(baseline: dict[str, float], candidate: dict[str, float]) -> Comparison:
    """Per-case pass rate (0-1) -> paired difference, over cases both sides ran.

    Averaging the runs of a case, instead of voting them into pass/fail, keeps what extra runs measure
    (Miller 2024, "Adding Error Bars to Evals"). Significance is the sign-flip mid-p test on the per-case
    differences: with one run per case it is McNemar's mid-p test, which only the cases that flipped decide
    (Fagerland, Lydersen & Laake 2014). Mid-p keeps its size near 5% (up to ~7% when only 5-8 cases changed).
    Interval: none (see ``Comparison``).
    """
    shared = [c for c in candidate if c in baseline]
    if not shared:
        return Comparison(0, 0.0, 0.0, 0.0, 1.0)
    diffs = [candidate[c] - baseline[c] for c in shared]
    return Comparison(len(shared), sum(diffs) / len(diffs), math.nan, math.nan, sign_flip_mid_p(diffs))


def compare_noninferior(baseline: dict[str, float], candidate: dict[str, float]) -> Comparison:
    """Per-case pass-rate difference with a 95% interval, for "is the drop smaller than X points?".

    A paired t over the case differences plus two pseudo-cases of +/-1 (one whole case flipping each way),
    so a suite of identical cases can't claim a zero-width interval. The pseudo-cases are a full flip, not
    1/runs: a drop usually sits in a few cases that break outright, and with several runs per case a 1/runs
    pseudo-case is far too small to stand for that (simulated: a 5-point drop of that kind cleared 36% of the
    time at 20 cases and 3 runs). Its ``low`` is the bound ``--fail-on-quality-drop`` tests: the drop is ruled
    out when ``low`` is above minus the margin (a one-sided test at 2.5%, the convention for non-inferiority).
    In simulated suites of 10-60 cases and 1-5 runs it clears a drop of exactly the margin about 3% of the
    time (nominal 2.5%), up to about 6% at 60 cases when the whole drop sits in a few fully broken cases.
    """
    diffs = [candidate[c] - baseline[c] for c in candidate if c in baseline]
    if not diffs:
        return Comparison(0, 0.0, 0.0, 0.0, 1.0)
    return paired([*diffs, 1.0, -1.0])


def holm(p_values: list[float]) -> list[float]:
    """Holm's step-down adjustment: each p-value, raised so that failing any benchmark's gate by chance
    stays under ``ALPHA`` across the whole set."""
    adjusted = [0.0] * len(p_values)
    running = 0.0
    for rank, i in enumerate(sorted(range(len(p_values)), key=p_values.__getitem__)):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[i]))
        adjusted[i] = running
    return adjusted


def compare_tokens(baseline: dict[str, float], candidate: dict[str, float]) -> Comparison:
    """Per-case mean tokens -> paired relative change (0.1 = 10% more), over cases both sides ran.

    Runs the paired t-test on log(candidate / baseline) per case and converts back with ``exp``
    (the "ratio t-test"): the result is a geometric-mean ratio, so it can't imply a change below
    -100% the way a t-test on raw ratios can. See the GraphPad guide on the paired vs. ratio t-test
    and https://github.com/getyourguide/abt-core/issues/407.
    """
    shared = [c for c in candidate if baseline.get(c)]
    in_log_space = paired([math.log(candidate[c] / baseline[c]) for c in shared])
    if in_log_space.n == 0:
        return in_log_space
    return Comparison(
        in_log_space.n,
        math.exp(in_log_space.mean) - 1.0,
        math.exp(in_log_space.low) - 1.0,
        math.exp(in_log_space.high) - 1.0,
        in_log_space.p,
    )


__all__ = [
    "ALPHA",
    "Z80",
    "Comparison",
    "compare_noninferior",
    "compare_pass_rates",
    "compare_tokens",
    "flips_needed",
    "holm",
    "paired",
    "sign_flip_mid_p",
    "t_critical",
    "t_test_p_value",
]
