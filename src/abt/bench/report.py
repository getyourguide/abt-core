"""Summarize graded runs and render them as plain text (terminal) or Markdown (PR comment)."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

from abt.bench.execute import RunRecord
from abt.bench.stats import (
    Z80,
    Comparison,
    compare_noninferior,
    compare_pass_rates,
    compare_tokens,
    flips_needed,
    t_critical,
)
from abt.evaluation.checks import CheckResult


@dataclass
class CaseRuns:
    """Every run of one case on one side, with its check results."""

    records: list[RunRecord] = field(default_factory=list)
    checks: list[list[CheckResult]] = field(default_factory=list)

    def _counted(self) -> list[int]:
        return [i for i, r in enumerate(self.records) if not r.infra_error]

    @property
    def pass_rate(self) -> float | None:
        idx = self._counted()
        if not idx:
            return None
        return sum(1 for i in idx if all(c.passed for c in self.checks[i])) / len(idx)

    @property
    def passed(self) -> bool:
        rate = self.pass_rate
        return rate is not None and rate > 0.5

    def _spent(self) -> list[RunRecord]:
        """Runs that cost something: finished, or failed after spending tokens. A run that crashed before any model
        call says nothing about cost or speed, and counting it would make its side look cheaper and faster."""
        return [r for r in self.records if not r.infra_error and (r.ok or r.tokens)]

    @property
    def seconds(self) -> float | None:
        # The mean per case; the table shows the median of these across cases, so one slow case can't set the number.
        done = [r.elapsed for r in self._spent()]
        return sum(done) / len(done) if done else None

    @property
    def tokens(self) -> float | None:
        # Failed runs spent tokens too: leaving them out would make a side that crashes early look cheaper.
        done = [r.tokens for r in self._spent() if r.tokens]
        return sum(done) / len(done) if done else None

    def node_tokens(self) -> dict[str, float]:
        # Same runs as ``tokens`` so the per-node means add up to the per-case mean.
        done = [r for r in self._spent() if r.tokens]
        totals: Counter[str] = Counter()
        for r in done:
            for name, node in r.nodes.items():
                totals[name] += node.tokens
        return {k: v / len(done) for k, v in totals.items()} if done else {}

    @property
    def signature(self) -> frozenset[str] | None:
        """The most common set of nodes that ran and tools they called (``node:tool``), across completed runs."""
        sigs = [
            frozenset((*r.path, *(f"{n}:{t}" for n, o in r.nodes.items() for t in o.tools)))
            for r in self.records
            if r.ok
        ]
        return Counter(sigs).most_common(1)[0][0] if sigs else None

    def top_failure(self) -> tuple[CheckResult, int, int] | None:
        """The most frequent failing check, how many runs it failed in, and the run count."""
        idx = self._counted()
        failing = Counter(c.label for i in idx for c in self.checks[i] if not c.passed)
        if not failing:
            return None
        label, count = failing.most_common(1)[0]
        example = next(c for i in idx for c in self.checks[i] if c.label == label and not c.passed)
        return example, count, len(idx)


@dataclass
class SideResult:
    #: Short name for tables ("main", "your changes") and the full ref it stands for.
    name: str
    ref: str
    cases: dict[str, CaseRuns]

    @property
    def passed(self) -> int:
        return sum(1 for c in self.cases.values() if c.passed)

    def pass_rates(self) -> dict[str, float]:
        return {k: v for k, c in self.cases.items() if (v := c.pass_rate) is not None}

    def mean_pass_rate(self) -> float:
        rates = list(self.pass_rates().values())
        return sum(rates) / len(rates) if rates else 0.0

    def tokens(self) -> dict[str, float]:
        return {k: v for k, c in self.cases.items() if (v := c.tokens) is not None}

    def median_seconds(self) -> float | None:
        values = sorted(v for c in self.cases.values() if (v := c.seconds) is not None)
        if not values:
            return None
        mid = len(values) // 2
        return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2

    def mean_tokens(self) -> float:
        values = list(self.tokens().values())
        return sum(values) / len(values) if values else 0.0

    def node_tokens(self) -> dict[str, float]:
        per_case = [c.node_tokens() for c in self.cases.values()]
        per_case = [p for p in per_case if p]
        names = {n for p in per_case for n in p}
        return {n: sum(p.get(n, 0.0) for p in per_case) / len(per_case) for n in names} if per_case else {}

    def run_error(self) -> str | None:
        """The first error, when not a single run on this side finished (nothing to compare)."""
        records = [r for c in self.cases.values() for r in c.records]
        if not records or any(r.ok for r in records):
            return None
        first = " ".join(next((r.error for r in records if r.error), "run failed").split())
        # Cut the middle: the start says what failed, the end names the file (paths are long).
        return first if len(first) <= 140 else f"{first[:70]}…{first[-69:]}"

    @property
    def infra_excluded(self) -> int:
        return sum(1 for c in self.cases.values() for r in c.records if r.infra_error)


@dataclass
class BenchSummary:
    name: str
    workflow: str
    runs: int
    judge: str
    candidate: SideResult
    baseline: SideResult | None = None

    @property
    def n_cases(self) -> int:
        return len(self.candidate.cases)

    def quality(self) -> Comparison | None:
        if self.baseline is None:
            return None
        # A case that never finished on the baseline (e.g. a tool that failed to load there) says
        # nothing about quality; counting it as failed would make your side look better.
        return compare_pass_rates(*self.compared())

    def compared(self) -> tuple[dict[str, float], dict[str, float]]:
        """``(baseline, candidate)`` pass rates over the cases both sides can be compared on."""
        assert self.baseline is not None
        finished = {n for n, c in self.baseline.cases.items() if any(r.ok for r in c.records)}
        base = {n: v for n, v in self.baseline.pass_rates().items() if n in finished}
        cand = {n: v for n, v in self.candidate.pass_rates().items() if n in base}
        return base, cand

    def token_change(self) -> Comparison | None:
        if self.baseline is None:
            return None
        return compare_tokens(self.baseline.tokens(), self.candidate.tokens())

    def changed_path_token_change(self) -> Comparison | None:
        """Token change over only the cases that took a different path, so a change that touches a few
        cases isn't averaged away by the many that didn't move. "Different path" is decided the same
        way on both sides, so when nothing really changed this is as likely to show a rise as a drop
        and the p-value stays honest (the same reason McNemar can ignore unchanged cases)."""
        if self.baseline is None:
            return None
        changed = {n for n, _, _ in self.path_changes()}
        base, cand = self.baseline.tokens(), self.candidate.tokens()
        return compare_tokens(
            {n: v for n, v in base.items() if n in changed}, {n: v for n, v in cand.items() if n in changed}
        )

    def path_changes(self) -> list[tuple[str, str, str]]:
        if self.baseline is None:
            return []
        out: list[tuple[str, str, str]] = []
        for name, cand in self.candidate.cases.items():
            base = self.baseline.cases.get(name)
            a, b = (base.signature if base else None), cand.signature
            if a is None or b is None or a == b:
                continue
            was, now = _describe_change(a, b)
            out.append((name, was, now))
        return out

    def regressed(self) -> bool:
        if self.candidate.run_error():
            return True  # nothing finished on your side: broken, whatever the case count
        q = self.quality()
        return q is not None and q.verdict == "worse"

    def worse_p(self) -> float:
        """The (two-sided) quality p-value when your side is worse, else 1: what ``--fail-on-regression`` gates on."""
        q = self.quality()
        return q.p if q is not None and q.mean < 0 else 1.0

    def quality_drop_bound(self) -> Comparison | None:
        """Pass-rate change with a 95% interval whose lower end the ``--fail-on-quality-drop`` gate tests."""
        if self.baseline is None:
            return None
        return compare_noninferior(*self.compared())

    def token_increase_over(self, percent: float) -> bool:
        t = self.token_change()
        return t is not None and t.n >= 1 and t.low * 100 > percent


def _describe_change(base: frozenset[str], cand: frozenset[str]) -> tuple[str, str]:
    """Only the nodes (and `node:tool` calls) seen on one side and not the other."""
    was = ", ".join(sorted(base - cand)) or "(nothing)"
    now = ", ".join(sorted(cand - base)) or "(nothing)"
    return was, now


def _k(n: float) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else f"{n:.0f}"


def _secs(n: float | None) -> str:
    if n is None:
        return "-"
    if round(n, 1) < 10:
        return f"{max(n, 0.0):.1f}s"
    whole = round(n)  # rounded once up front so 59.6s reads 1m00s, never "60s"
    return f"{whole // 60}m{whole % 60:02d}s" if whole >= 60 else f"{whole}s"


def _pct(x: float) -> str:
    return f"{x * 100:+.0f}%"


def _moves(base: dict[str, float], cand: dict[str, float]) -> tuple[int, int]:
    """Cases that got better and cases that got worse, over the ones both sides ran."""
    shared = [c for c in cand if c in base]
    return sum(1 for c in shared if cand[c] > base[c]), sum(1 for c in shared if cand[c] < base[c])


def quality_phrase(q: Comparison, base: dict[str, float], cand: dict[str, float]) -> str:
    """*base* / *cand*: per-case pass rates over the cases being compared (see ``BenchSummary.compared``)."""
    if q.n == 0:
        return "quality not comparable (no case finished on both sides)"
    if q.verdict != "about the same":
        return f"{q.verdict} quality"
    up, down = _moves(base, cand)
    if up + down == 0:
        # Below this many cases the test cannot reject whatever happens, so "no change" would say nothing.
        if q.n < flips_needed(0):
            return f"no quality change in {_cases(q.n)}, too few to show one"
        return "no quality change seen"
    return f"can't tell if quality changed ({up} better, {down} worse)"


# "The same" is a claim the data has to back. When no change showed (p above 0.05), the whole 95% interval must sit
# inside ±10%: a small suite misses even big changes, and absence of evidence is not evidence of absence. A clear
# change is still "the same" below 3%: certain, but too small to matter.
_SAME_TOKENS = 0.1
_NEGLIGIBLE_TOKENS = 0.03


def _same_tokens(t: Comparison) -> bool:
    if t.significant:
        return abs(t.mean) < _NEGLIGIBLE_TOKENS
    return t.low > -_SAME_TOKENS and t.high < _SAME_TOKENS


def _clear_tokens(t: Comparison) -> bool:
    return t.significant and not _same_tokens(t)


def token_phrase(t: Comparison) -> str:
    if t.n == 0:
        return "tokens not comparable"
    if _same_tokens(t):
        return "same tokens"
    if t.significant and t.mean > 0:
        return f"{1 + t.mean:.1f}× the tokens" if t.mean >= 1 else f"{t.mean * 100:.0f}% more tokens"
    if t.significant:
        return f"{-t.mean * 100:.0f}% fewer tokens"
    return f"can't tell if tokens changed ({_pct(t.mean)})"


def _p(p: float) -> str:
    return "p<0.01" if p < 0.01 else f"p={p:.2f}"


def _cases(n: int) -> str:
    return f"{n} case{'' if n == 1 else 's'}"


def _quality_verdict(q: Comparison, *, unchanged: bool) -> str:
    if unchanged:
        return "no change"
    return f"{'clearly ' + q.verdict if q.significant else 'can' + chr(39) + 't tell yet'} ({_p(q.p)})"


def quality_detail(q: Comparison, base: dict[str, float], cand: dict[str, float], *, runs: int = 1) -> str:
    """The pass-rate change in cases, with a verdict word (``clearly better`` / ``clearly worse`` once the paired
    sign-flip test is under p < 0.05, ``can't tell yet`` otherwise) and its p-value."""
    if q.n == 0:
        return "no case finished on both sides"
    shared = [c for c in cand if c in base]
    up, down = _moves(base, cand)
    verdict = _quality_verdict(q, unchanged=up + down == 0)
    if runs > 1:
        was = sum(base[c] for c in shared) / len(shared) * 100
        now = sum(cand[c] for c in shared) / len(shared) * 100
        if up + down == 0:
            return f"{verdict}: pass rate stayed at {now:.0f}%"
        moved = f"{_cases(down)} got worse, {up} got better"
        return f"{verdict}: pass rate went from {was:.0f}% to {now:.0f}% ({moved})"
    was_passed = sum(1 for c in shared if base[c] > 0.5)
    now_passed = sum(1 for c in shared if cand[c] > 0.5)
    total = len(shared)
    if up + down == 0:
        return f"{verdict}: {now_passed} of {total} cases passed, same as before"
    return f"{verdict}: {now_passed} of {total} cases passed (was {was_passed} of {total})"


def token_detail(t: Comparison, node_deltas: str) -> str:
    """The token change for a typical case (the geometric mean of per-case ratios, so one huge case does not move it). A clear one (ratio t-test under p < 0.05) gets its likely range and the nodes
    that moved; one that is tiny, or that no change showed and the whole 95% interval is within ±10%, reads ``about the same``. Every line carries its p-value."""
    if t.n == 0:
        return ""
    if _same_tokens(t):
        # A rounded-to-zero change would read "+0%".
        return f"about the same: {'0%' if round(t.mean * 100) == 0 else _pct(t.mean)} for a typical case ({_p(t.p)})"
    if not t.significant:
        return f"{_pct(t.mean)} for a typical case, can't tell yet ({_p(t.p)})"
    word = "more" if t.mean > 0 else "fewer"
    rng = (
        f"{_pct(t.mean)} for a typical case, clearly {word} "
        f"({_p(t.p)}; likely between {_pct(t.low)} and {_pct(t.high)})"
    )
    return f"{rng}; {node_deltas}" if node_deltas else rng


def detectable_effect(t: Comparison) -> float | None:
    """The smallest per-case token change these cases would flag 80% of the time; ``None`` when
    the change is already significant or the spread can't be estimated. The interval half-width
    alone is only the 50%-power effect, so it is scaled by ``(t_crit + z_80) / t_crit``."""
    if t.n < 2 or t.significant or not math.isfinite(t.high) or t.low <= -1.0 or t.high <= t.low:
        return None
    half = (math.log1p(t.high) - math.log1p(t.low)) / 2
    return math.exp(half * (1 + Z80 / t_critical(t.n - 1))) - 1.0


def _flips_hint(s: BenchSummary, q: Comparison) -> str | None:
    """How many cases would have to change to show a quality change, given those seen so far. The test cannot
    reject below a handful of changed cases however many runs each has."""
    if q.n == 0 or q.significant:
        return None
    up, down = _moves(*s.compared())
    if up + down == 0:
        return None
    # Repeated runs make moves of different sizes, so an opposing move can be tiny: only one run per case can
    # claim the opposing cases count in full.
    against = min(up, down) if s.runs == 1 else 0
    needed = flips_needed(against)
    if s.runs > 1 and up + down >= needed + against:
        return None  # enough cases moved: the count is not what holds the result back
    if needed + against > q.n:
        return f"{q.n} cases are too few to show a quality change; add cases"
    so_far = f"so far: {up} better, {down} worse"
    if against == 0:
        more = " (more if some move the other way)" if s.runs > 1 and min(up, down) > 0 else ""
        return f"to show a quality change, at least {needed} cases must change the same way{more} ({so_far})"
    if up == down:
        way = f"change one way while {against} change the other"
    else:
        wanted, other = ("better", "worse") if up > down else ("worse", "better")
        way = f"get {wanted} while {against} {'gets' if against == 1 else 'get'} {other}"
    return f"to show a quality change, at least {needed} cases must {way} ({so_far})"


def _node_deltas(base: SideResult, cand: SideResult) -> str:
    b, c = base.node_tokens(), cand.node_tokens()
    parts = []
    for name in sorted(set(b) | set(c), key=lambda n: -abs(c.get(n, 0) - b.get(n, 0))):
        if b.get(name):
            change = (c.get(name, 0.0) / b[name] - 1) * 100
            if abs(change) >= 5:
                parts.append(f"{name} {change:+.0f}%")
        elif c.get(name):
            parts.append(f"{name} new")
    return " · ".join(parts[:4])


def verdict_mark(s: BenchSummary) -> str:
    """One glyph for the first line: ✗ quality is clearly worse or a side didn't run, ✓ quality held or improved,
    ! tokens clearly grew, ? the cases can't tell or took a different path. Empty without a baseline."""
    if s.baseline is None:
        return ""
    if s.baseline.run_error() or s.candidate.run_error():
        return "✗"
    q, t = s.quality(), s.token_change()
    if q is None or t is None or q.n == 0:
        return "?"
    if q.verdict == "worse":
        return "✗"
    if q.verdict != "better" and (sum(_moves(*s.compared())) or q.n < flips_needed(0)):
        return "?"
    if t.mean > 0 and _clear_tokens(t):
        return "!"
    # Other steps or tools can change behaviour that pass/fail checks don't cover: don't wave it through.
    return "?" if s.path_changes() else "✓"


def headline(s: BenchSummary) -> str:
    cand = s.candidate
    if s.baseline is None:
        has_rates = s.runs > 1 and bool(cand.pass_rates())
        passed = (
            f"{cand.mean_pass_rate() * 100:.0f}% pass rate" if has_rates else f"{cand.passed}/{s.n_cases} cases passed"
        )
        return f"{cand.name.capitalize()}: {passed} · {_k(cand.mean_tokens())} tokens/case."
    for side in (s.baseline, cand):
        error = side.run_error()
        if error:
            return f"✗ {cand.name.capitalize()} vs {s.baseline.name}: can't compare, no run finished on {side.name} ({error})."
    q, t = s.quality(), s.token_change()
    parts = [quality_phrase(q, *s.compared()), token_phrase(t)] if q and t else []
    changes = len(s.path_changes())
    if changes:
        parts.append(f"{changes} case{'s' if changes > 1 else ''} took a different path")
    return f"{verdict_mark(s)} {cand.name.capitalize()} vs {s.baseline.name}: " + ", ".join(parts) + "."


def _header(s: BenchSummary) -> str:
    what = s.name if s.name == s.workflow else f"{s.name} (workflow {s.workflow})"
    runs = f"{s.runs} run{'s' if s.runs > 1 else ''}"
    judge = f" · judge {s.judge}" if s.judge else ""
    refs = f" · {s.candidate.name} = {s.candidate.ref}"
    if s.baseline is not None and s.baseline.ref != s.baseline.name:
        refs += f" · {s.baseline.name} = {s.baseline.ref}"
    return f"{what} · {s.n_cases} cases × {runs}{judge}{refs}"


def _failure_lines(side: SideResult, names: list[str]) -> list[str]:
    lines = []
    width = max((len(n) for n in names), default=0)
    for name in names:
        top = side.cases[name].top_failure()
        if top is None:
            continue
        check, count, total = top
        short = check.detail if len(check.detail) <= 100 else check.detail[:97] + "…"
        detail = f" ({short})" if short else ""
        runs = f" — failed in {count} of {total} runs" if total > 1 else ""
        lines.append(f"    {name:<{width}}   {check.label}{detail}{runs}")
    return lines


def _detect_line(n: int, mde: float) -> str:
    # Past 10x the estimate is spread noise from a handful of cases; a percentage that large reads as a measurement.
    if mde >= 9.0:
        return f"{n} cases are too few to see any token change. Add cases."
    return f"with {n} cases, token changes under ~{mde * 100:.0f}% are easy to miss. Add cases to catch smaller ones."


def _stat_lines(s: BenchSummary, base: SideResult) -> list[str]:
    q, t = s.quality(), s.token_change()
    if q is None or t is None or base.run_error() or s.candidate.run_error():
        return []
    out = ["", f"  quality   {quality_detail(q, *s.compared(), runs=s.runs)}"]
    detail = token_detail(t, _node_deltas(base, s.candidate))
    if detail:
        out.append(f"  tokens    {detail}")
    sub = s.changed_path_token_change()
    if sub is not None and 2 <= sub.n < t.n:
        out.append(f"            {sub.n} cases on a different path: {token_detail(sub, '')}")
    mde = None if _clear_tokens(t) else detectable_effect(t)  # only worth saying when no change showed
    if mde is not None:
        out.append(f"            {_detect_line(t.n, mde)}")
    hint = _flips_hint(s, q)
    if hint:
        out.append(f"            {hint}")
    return out


def _passed_cell(s: BenchSummary, side: SideResult) -> str:
    """Cases passed at one run per case; the mean pass rate when a case ran more than once. Padded to sit under
    its header (``passed`` / ``pass rate``) with the gap before ``tokens/case``."""
    if s.runs > 1:
        rates = side.pass_rates()
        if s.baseline is not None:  # the cases both sides finished, so the cell matches the quality line
            rates = {c: rates[c] for c in s.compared()[1]}
        text = f"{sum(rates.values()) / len(rates) * 100:.0f}%" if rates else "-"
        return text.ljust(len("pass rate") + 1)
    return f"{side.passed:>2}/{s.n_cases:<4}"


def _moved_cases(s: BenchSummary, base: SideResult, base_ran: set[str]) -> tuple[list[str], list[str]]:
    """Cases that got worse and better: pass/fail flips at one run per case, a changed pass rate above that, so the
    lists agree with the mean-rate test (a 5/5 -> 3/5 drop is a drop, not still passing)."""
    cases = [(n, c) for n, c in s.candidate.cases.items() if n in base_ran]
    if s.runs > 1:
        rates = [(n, c.pass_rate, base.cases[n].pass_rate) for n, c in cases]
        return (
            [n for n, now, was in rates if now is not None and was is not None and now < was],
            [n for n, now, was in rates if now is not None and was is not None and now > was],
        )
    return (
        [n for n, c in cases if not c.passed and base.cases[n].passed],
        [n for n, c in cases if c.passed and not base.cases[n].passed],
    )


def _comparison_lines(s: BenchSummary, base: SideResult) -> list[str]:
    cand = s.candidate
    w = max(len(cand.name), len(base.name))
    out = [f"  {'':<{w}}   {'pass rate' if s.runs > 1 else 'passed'}   tokens/case   time/case"]
    out += [
        f"  {side.name:<{w}}   {_passed_cell(s, side)}  {_k(side.mean_tokens()):<11}   {_secs(side.median_seconds())}"
        for side in (base, cand)
    ]
    out += _stat_lines(s, base)
    changes = s.path_changes()
    if changes:
        width = max(len(n) for n, _, _ in changes)
        out += ["", "  ⚠ different path"]
        out += [f"    {n:<{width}}   was {was}  →  now {now}" for n, was, now in changes]
    # A case that never finished on the baseline wasn't failing there, it didn't run: it goes under
    # "didn't finish", not "now passing".
    base_ran = {n for n, c in base.cases.items() if any(r.ok for r in c.records)}
    newly, fixed = _moved_cases(s, base, base_ran)
    still = [n for n, c in cand.cases.items() if not c.passed and n not in newly and n not in fixed]
    if newly:
        out += ["", "  ✗ newly failing" if s.runs == 1 else "  ✗ pass rate dropped", *_failure_lines(cand, newly)]
    if fixed:
        out += ["", "  ✓ now passing" if s.runs == 1 else "  ✓ pass rate rose", *[f"    {n}" for n in fixed]]
    if still:
        out += ["", "  ✗ still failing", *_failure_lines(cand, still)]
    # Checks are only listed for your side; a run that didn't finish on the baseline must still show.
    base_errors = [n for n, c in base.cases.items() if c.records and n not in base_ran]
    if base_errors:
        out += ["", f"  ✗ didn't finish on {base.name}", *_failure_lines(base, base_errors)]
    return out


def _single_side_lines(s: BenchSummary) -> list[str]:
    cand = s.candidate
    nodes = " · ".join(f"{n} {_k(v)}" for n, v in sorted(cand.node_tokens().items(), key=lambda kv: -kv[1]))
    out = [f"  tokens/case by node: {nodes}"] if nodes else []
    failing = [n for n, c in cand.cases.items() if not c.passed]
    if failing:
        out += ["", "  ✗ failing", *_failure_lines(cand, failing)]
    return out


def render_text(s: BenchSummary, *, results_dir: str) -> str:
    out = [headline(s), _header(s), ""]
    out += _single_side_lines(s) if s.baseline is None else _comparison_lines(s, s.baseline)
    excluded = s.candidate.infra_excluded + (s.baseline.infra_excluded if s.baseline else 0)
    if excluded:
        out.append(f"\n  {excluded} run(s) hit provider errors after retries and were left out")
    out += ["", f"  outputs: {results_dir}/outputs"]
    return "\n".join(out)


def render_markdown(s: BenchSummary) -> str:
    """Content-free summary for PR comments: names, the user's check sentences, numbers."""
    cand = s.candidate
    lines = [f"### {headline(s)}", f"`{_header(s)}`", ""]
    sides = [cand] if s.baseline is None else [s.baseline, cand]
    lines += [f"| | {'pass rate' if s.runs > 1 else 'passed'} | tokens/case | time/case |", "|---|---|---|---|"]
    lines += [
        f"| {side.name} | {_passed_cell(s, side).strip()} | {_k(side.mean_tokens())} | {_secs(side.median_seconds())} |"
        for side in sides
    ]
    changes = s.path_changes()
    if changes:
        lines += ["", "**Different path**"] + [f"- {n}: was {was} → now {now}" for n, was, now in changes]
    failing = [n for n, c in cand.cases.items() if not c.passed]
    if failing:
        lines += ["", "**Failing cases**"]
        for name in failing:
            top = cand.cases[name].top_failure()
            if top:
                check, count, total = top
                lines.append(
                    f"- {name}: {check.label}" + (f" — failed in {count} of {total} runs" if total > 1 else "")
                )
    return "\n".join(lines) + "\n"


__all__ = ["BenchSummary", "CaseRuns", "SideResult", "headline", "render_markdown", "render_text", "verdict_mark"]
