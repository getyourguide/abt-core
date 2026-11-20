"""Unit tests for ``abt bench`` (file format, grading, stats, report, tool stubs)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from pydantic import ValidationError

from abt.bench import loader
from abt.bench.checks import grade_run
from abt.bench.execute import NodeOutput, RunRecord, record_from_result
from abt.bench.models import Benchmark, Case
from abt.bench.report import BenchSummary, CaseRuns, SideResult, headline, render_markdown, render_text
from abt.bench.stats import compare_pass_rates, compare_tokens, paired
from abt.contracts.bench import STUBBED_TOOL_MESSAGE, current_stubbed_tools
from abt.contracts.types import RunResult
from abt.evaluation.judge import Verdict, Verdicts, verdict_pairs
from abt.exceptions import AbtError

pytestmark = pytest.mark.usefixtures("abt_project_dirs")

WORKFLOW_BENCH = """
workflow: support_ticket
cases:
  - name: late_refund
    sources: {ticket: "Tour cancelled, still no refund. — Ana"}
    agents:
      triage:
        output: {route: refund}
      close-ticket:
        says: [apologizes for the delay]
        contains: ["5–7 business days"]
        not_contains: ["**"]
  - name: spam
    sources: {ticket: "Earn 500% with our crypto bot"}
    agents:
      close-ticket:
"""


def _bench(text: str = WORKFLOW_BENCH) -> Benchmark:
    return Benchmark.model_validate(yaml.safe_load(text))


class _FakeJudge:
    model_id = "fake"

    def __init__(self, verdict: bool = True) -> None:
        self.verdict = verdict
        self.calls: list[list[str]] = []

    async def check(self, *, case_input: str, text: str, statements: list[str]) -> list[tuple[bool, str]]:
        self.calls.append(statements)
        return [(self.verdict, "" if self.verdict else "nope")] * len(statements)


def _record(close_text: str = "Sorry! Refunds take 5–7 business days.", **kwargs) -> RunRecord:
    nodes = {"triage": NodeOutput(text="", structured={"route": "refund"}), "close-ticket": NodeOutput(text=close_text)}
    base = {"ok": True, "nodes": nodes}
    base.update(kwargs)
    return RunRecord(**base)


def _grade(record: RunRecord, case_index: int = 0, judge: _FakeJudge | None = None):
    bench = _bench()
    return asyncio.run(grade_run(record, bench.cases[case_index], judge or _FakeJudge()))


# --- file format -------------------------------------------------------------------------------


def test_parses_the_documented_example() -> None:
    bench = _bench()
    assert bench.workflow == "support_ticket"
    late, spam = bench.cases
    assert late.sources["ticket"].startswith("Tour")
    assert late.agents["triage"].output == {"route": "refund"}
    assert spam.agents["close-ticket"].says == []  # empty = "must have run"


def test_typos_are_rejected() -> None:
    with pytest.raises(ValidationError):
        _bench("workflow: p\ncases:\n  - name: a\n    agents: {triage: {say: [x]}}\n")


def test_benchmarks_are_for_workflows_only() -> None:
    with pytest.raises(ValidationError):
        _bench("agent: triage\ncases: []\n")


def test_cases_must_be_inline(tmp_path) -> None:
    (tmp_path / "b.yaml").write_text("workflow: p\ncases: cases.jsonl\n", encoding="utf-8")
    with pytest.raises(AbtError, match="must be a list of cases"):
        loader.load_benchmark(tmp_path / "b.yaml")


def test_export_writes_one_dataset_row_per_case(tmp_path) -> None:

    from abt.bench.export import write_dataset

    bench = _bench().model_copy(update={"name": "support_ticket"})
    assert write_dataset([bench], tmp_path / "out" / "cases.jsonl") == 2
    rows = [json.loads(line) for line in (tmp_path / "out" / "cases.jsonl").read_text().splitlines()]
    assert rows[0] == {
        "id": "support_ticket/late_refund",
        "input": {"prompt": "", "sources": {"ticket": "Tour cancelled, still no refund. — Ana"}, "vars": {}},
        "expected": {
            "agents": {
                "triage": {"output": {"route": "refund"}},
                "close-ticket": {
                    "says": ["apologizes for the delay"],
                    "contains": ["5–7 business days"],
                    "not_contains": ["**"],
                },
            }
        },
        "metadata": {"benchmark": "support_ticket", "workflow": "support_ticket", "case": "late_refund"},
    }
    assert rows[1]["expected"] == {"agents": {"close-ticket": {}}}  # "must have run"


def test_case_names_must_not_share_an_output_folder(tmp_path) -> None:
    (tmp_path / "b.yaml").write_text("workflow: p\ncases: [{name: late.refund}, {name: late-refund}]\n")
    with pytest.raises(AbtError, match="too similar"):
        loader.load_benchmark(tmp_path / "b.yaml")


def test_stub_tools_must_be_a_list_in_yaml(tmp_path) -> None:
    (tmp_path / "b.yaml").write_text("workflow: p\nstub_tools: {push: }\ncases: []\n")
    with pytest.raises(AbtError, match="stub_tools must be a list"):
        loader.load_benchmark(tmp_path / "b.yaml")


def test_name_key_is_rejected(tmp_path) -> None:
    (tmp_path / "b.yaml").write_text("workflow: p\nname: x\ncases: []\n")
    with pytest.raises(AbtError, match="named after its file"):
        loader.load_benchmark(tmp_path / "b.yaml")


# --- validation against the manifest -------------------------------------------------------------


def _manifest_with(kinds: dict[str, str], monkeypatch) -> SimpleNamespace:
    monkeypatch.setattr(loader, "workflow_node_kinds", lambda _m, _p: kinds)
    return SimpleNamespace(workflows={"support_ticket": object()}, agents={})


def test_missing_references_names_what_the_manifest_lacks(monkeypatch) -> None:
    manifest = _manifest_with({"ticket": "source", "triage": "agent", "ticket_writeback": "exposure"}, monkeypatch)
    assert loader.missing_references(_bench(), manifest) == ["agent 'close-ticket'"]


def test_pointing_a_benchmark_at_an_agent_says_so() -> None:
    bench = _bench("workflow: triage\ncases: []\n")
    manifest = SimpleNamespace(workflows={}, agents={"triage": object()})
    with pytest.raises(AbtError, match="there is no workflow 'triage' — it's an agent"):
        loader.validate_benchmark(bench, manifest)


def test_every_workflow_source_needs_an_input(monkeypatch) -> None:
    kinds = {"ticket": "source", "user": "source", "triage": "agent", "close-ticket": "agent"}
    manifest = _manifest_with(kinds, monkeypatch)
    with pytest.raises(AbtError, match="no input for source 'user'"):
        loader.validate_benchmark(_bench(), manifest)


# --- grading -----------------------------------------------------------------------------------


def test_verdict_pairs_fail_statements_the_judge_skipped() -> None:
    judged = Verdicts(verdicts=[Verdict(reason="", passed=True), Verdict(reason="too long", passed=False)])
    assert verdict_pairs(judged, 3) == [(True, ""), (False, "too long"), (False, "no verdict from the judge")]
    assert verdict_pairs(judged, 1) == [(True, "")]
    assert verdict_pairs(None, 1) == [(False, "no verdict from the judge")]


def test_a_fully_matching_run_passes() -> None:
    judge = _FakeJudge()
    results = _grade(_record(), judge=judge)
    assert all(r.passed for r in results), results
    assert judge.calls == [["apologizes for the delay"]]


def test_code_checks() -> None:
    record = _record(close_text="**Hi**")
    record.nodes["triage"] = NodeOutput(text="", structured={"route": "escalate"})
    failed = {(r.label, r.detail) for r in _grade(record) if not r.passed}
    assert failed == {
        ("triage route = 'refund'", "got 'escalate'"),
        ('close-ticket contains "5–7 business days"', "not found"),
        ('close-ticket does not contain "**"', "found"),
    }


def test_listed_nodes_must_have_run() -> None:
    record = _record()
    del record.nodes["close-ticket"]
    assert [(r.label, r.detail) for r in _grade(record, case_index=1)] == [("close-ticket ran", "did not run")]


def test_failed_run_is_one_failing_check() -> None:
    results = _grade(RunRecord(ok=False, error="boom"))
    assert [(r.label, r.passed, r.detail) for r in results] == [("run finished", False, "boom")]


def test_called_and_not_called() -> None:
    bench = _bench(
        "workflow: p\ncases:\n  - name: a\n    agents:\n      triage: {called: [lookup], not_called: [write]}\n"
    )
    record = RunRecord(ok=True, nodes={"triage": NodeOutput(text="x", tools=frozenset({"lookup", "write"}))})
    results = asyncio.run(grade_run(record, bench.cases[0], _FakeJudge()))
    assert [(r.label, r.passed) for r in results] == [
        ("triage called lookup", True),
        ("triage did not call write", False),
    ]


# --- result tree + capture ---------------------------------------------------------------------


def test_record_from_result_walks_the_workflow_tree() -> None:
    from abt.core.components.workspace_phase import attach_dep_chain_context as chain

    ticket = RunResult(ok=True, text="ticket body", agent_name="ticket")
    triage = chain(
        RunResult(ok=True, structured={"route": "refund"}, input_tokens=10, output_tokens=2, tools_used=("lookup",)),
        dep_results=(ticket,),
        agent_name="triage",
    )
    refund = chain(RunResult(ok=True, text="done", input_tokens=5), dep_results=(triage,), agent_name="refund")
    exposure = chain(RunResult(ok=True, text="done"), dep_results=(refund,), agent_name="refund_api")
    kinds = {"ticket": "source", "triage": "agent", "refund": "agent", "refund_api": "exposure"}
    record = record_from_result(exposure, node_kinds=kinds, elapsed=1.0)
    assert record.path == ("triage", "refund")
    assert record.nodes["triage"].structured == {"route": "refund"}
    assert record.nodes["triage"].tokens == 12
    assert record.nodes["triage"].tools == frozenset({"lookup"})
    assert record.nodes["refund"].tools == frozenset()  # triage's tool isn't refund's


# --- tool stubs ----------------------------------------------------------------------------------


def test_stubbed_tools_never_run() -> None:
    from langchain_core.tools import tool

    from abt.runtime.tool_stubs import apply_tool_stubs

    calls: list[str] = []

    @tool
    def create_ticket(title: str) -> str:
        """File a ticket."""
        calls.append(title)
        return "filed"

    token = current_stubbed_tools.set({"create_ticket": ()})
    try:
        (stub,) = apply_tool_stubs([create_ticket])
    finally:
        current_stubbed_tools.reset(token)
    assert stub.name == "create_ticket" and stub.args_schema is create_ticket.args_schema
    assert asyncio.run(stub.ainvoke({"title": "x"})) == STUBBED_TOOL_MESSAGE
    assert calls == []
    assert apply_tool_stubs([create_ticket]) == [create_ticket]  # no stub set → untouched


def test_stub_key_written_like_a_tools_entry_stubs_the_bound_tool() -> None:
    from langchain_core.tools import tool

    from abt.contracts.bench import current_installed_stubs
    from abt.runtime.tool_stubs import apply_tool_stubs

    @tool
    def update_alert(alert_id: str) -> str:
        """Update an alert."""
        raise AssertionError("must not run")

    installed: set[str] = set()
    stubbed_token = current_stubbed_tools.set({"montecarlo__updateAlert": ()})
    installed_token = current_installed_stubs.set(installed)
    try:
        (stub,) = apply_tool_stubs([update_alert])
    finally:
        current_installed_stubs.reset(installed_token)
        current_stubbed_tools.reset(stubbed_token)
    assert stub.name == "update_alert"
    assert asyncio.run(stub.ainvoke({"alert_id": "1"})) == STUBBED_TOOL_MESSAGE
    assert installed == {"montecarlo__updateAlert"}


# --- stats + report ------------------------------------------------------------------------------


def test_paired_verdicts() -> None:
    assert paired([0.0] * 12).verdict == "about the same"
    assert paired([-0.5, -0.4, -0.6] * 4).verdict == "worse"
    assert paired([0.5, 0.4, 0.6] * 4).verdict == "better"
    assert paired([1.0, 1.0, 1.0]).verdict == "better"  # no minimum: 3 of 3 cases moved the same way
    assert paired([1.0]).verdict == "about the same"  # one case has no interval


def test_compare_only_uses_shared_cases() -> None:
    assert compare_pass_rates({"a": 1.0}, {"a": 0.0, "b": 1.0}).n == 1
    assert compare_tokens({"a": 100.0}, {"a": 150.0}).mean == pytest.approx(0.5)


def test_t_critical_matches_published_tables() -> None:
    from abt.bench.stats import t_critical, t_test_p_value

    for df, table in ((1, 12.706), (10, 2.228), (30, 2.042), (100, 1.984)):
        assert t_critical(df) == pytest.approx(table, abs=1e-3)
    assert t_test_p_value(0.0, 10) == pytest.approx(1.0)


def test_verdict_and_interval_agree_past_30_cases() -> None:
    # t between 1.96 and the df=30 critical value: verdict and interval must agree.
    diffs = [1.0, -1.0] * 15 + [1.0]
    c = paired([d + 0.353 for d in diffs])
    assert (c.low > 0) == c.significant
    assert c.verdict == ("better" if c.significant else "about the same")


def test_quality_matches_fagerland_2014_worked_example() -> None:
    # Fagerland, Lydersen & Laake (2014), Table V: 1 vs 7 discordant pairs out of 21 (their mid-p, 0.039).
    base = {"f": 0.0, **{f"r{i}": 1.0 for i in range(7)}, **{f"c{i}": 1.0 for i in range(13)}}
    cand = {"f": 1.0, **{f"r{i}": 0.0 for i in range(7)}, **{f"c{i}": 1.0 for i in range(13)}}
    q = compare_pass_rates(base, cand)
    assert q.p == pytest.approx(0.039, abs=1e-3)  # McNemar mid-p
    assert q.mean == pytest.approx(-6 / 21)


def test_quality_significance_holds_with_many_cases() -> None:
    # 50 cases, 3 fixed and none broken: only discordant cases carry information, so N doesn't rescue it.
    base = {f"c{i}": (0.0 if i < 3 else 1.0) for i in range(50)}
    q = compare_pass_rates(base, dict.fromkeys(base, 1.0))
    assert q.p == pytest.approx(0.125)
    assert q.verdict == "about the same"


def test_significant_agrees_with_verdict() -> None:
    assert paired([0.0] * 12).significant is False
    assert paired([1.0, 1.0, 1.0]).significant is True
    assert paired([1.0]).significant is False  # one case: no evidence either way


def test_token_ratio_cant_imply_a_change_below_100_percent() -> None:
    # One case shrank to nothing (-100%), the rest doubled: an average-of-ratios test would put
    # the lower bound below -100%, which can't happen for a token count.
    t = compare_tokens({"a": 100.0, "b": 100.0, "c": 100.0}, {"a": 1.0, "b": 200.0, "c": 200.0})
    assert t.low > -1.0


def test_unchanged_pass_fail_is_not_significant() -> None:
    # Same pass rate on every shared case: mean 0, not significant, whatever the case count.
    q = compare_pass_rates({"a": 1.0, "b": 0.0, "c": 1.0}, {"a": 1.0, "b": 0.0, "c": 1.0})
    assert q.mean == 0.0
    assert q.significant is False


def _side(name: str, passes: dict[str, bool], paths: dict[str, tuple[str, ...]], tokens: int = 1000) -> SideResult:
    cases = {}
    for case, ok in passes.items():
        record = RunRecord(ok=True, tokens=tokens, path=paths[case])
        cases[case] = CaseRuns(records=[record], checks=[[] if ok else [_fail(case)]])
    return SideResult(name=name, ref=f"{name} @ abc1234", cases=cases)


def test_a_side_where_nothing_ran_is_named() -> None:
    from abt.evaluation.checks import CheckResult

    broken = RunRecord(ok=False, error="Failed while loading tool module 'tools/pdf_report.py'")
    base = SideResult(
        name="main",
        ref="main @ abc1234",
        cases={"a": CaseRuns(records=[broken], checks=[[CheckResult("run finished", False, broken.error)]])},
    )
    cand = _side("your changes", {"a": True}, {"a": ("final-answer",)})
    summary = BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base)
    text = render_text(summary, results_dir="target/bench/x")
    assert text.splitlines()[0] == (
        "✗ Your changes vs main: can't compare, no run finished on main "
        "(Failed while loading tool module 'tools/pdf_report.py')."
    )
    assert "didn't finish on main" in text and "better quality" not in text


def test_cases_that_never_finished_on_the_baseline_are_not_compared() -> None:
    from abt.evaluation.checks import CheckResult

    broken = RunRecord(ok=False, error="tool failed to load")
    base = _side("main", {"a": True, "b": True}, {"a": ("x",), "b": ("x",)})
    base.cases["c"] = CaseRuns(records=[broken], checks=[[CheckResult("run finished", False, broken.error)]])
    cand = _side("your changes", {"a": True, "b": True, "c": True}, {"a": ("x",), "b": ("x",), "c": ("x",)})
    summary = BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base)
    assert summary.quality().n == 2  # "c" left out, not counted as a baseline failure
    text = render_text(summary, results_dir="x")
    assert "didn't finish on main" in text and "now passing" not in text  # not both


def test_no_shared_finished_case_is_not_called_same_quality() -> None:
    from abt.bench.report import quality_phrase
    from abt.bench.stats import Comparison

    assert quality_phrase(Comparison(0, 0.0, 0.0, 0.0), {}, {}).startswith("quality not comparable")
    # the counts come only from compared cases: "b" (not run on the baseline) can't move them
    six = {c: 1.0 for c in "abcdef"}
    assert quality_phrase(Comparison(6, 0.0, -1.0, 1.0), six, six) == "no quality change seen"
    # Under 5 cases the test can't show a change whatever happens, so "no change" says nothing.
    assert quality_phrase(Comparison(1, 0.0, -1.0, 1.0), {"a": 1.0}, {"a": 1.0}).endswith("too few to show one")
    # Equal counts moving opposite ways is not "no change".
    swap_base, swap_cand = {"a": 1.0, "b": 0.0}, {"a": 0.0, "b": 1.0}
    assert quality_phrase(Comparison(2, 0.0, -1.0, 1.0, p=1.0), swap_base, swap_cand) == (
        "can't tell if quality changed (1 better, 1 worse)"
    )


def test_fail_on_regression_catches_a_side_that_never_ran() -> None:
    broken = RunRecord(ok=False, error="boom")
    base = _side("main", {"a": True}, {"a": ("x",)})
    cand = SideResult(name="your changes", ref="x", cases={"a": CaseRuns(records=[broken], checks=[[_fail("a")]])})
    assert BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base).regressed()


def _fail(name: str):
    from abt.evaluation.checks import CheckResult

    return CheckResult(f'slack_reply says "{name}"', False, "nope")


def test_report_leads_with_a_headline() -> None:
    base = _side("main", {"a": True, "b": True}, {"a": ("final-answer",), "b": ("final-answer",)})
    cand = _side("your changes", {"a": True, "b": False}, {"a": ("final-answer",), "b": ("ask-clarity",)}, 3500)
    summary = BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base)
    text = render_text(summary, results_dir="target/bench/x")
    assert text.splitlines()[0] == (
        "? Your changes vs main: can't tell if quality changed (0 better, 1 worse), 3.5× the tokens, 1 case took a different path."
    )
    assert "was final-answer  →  now ask-clarity" in text
    assert "newly failing" in text and 'slack_reply says "b"' in text
    assert "nope" not in render_markdown(summary)  # judge reasons can quote content; keep them out of PR comments


def test_a_new_tool_counts_as_a_different_path() -> None:
    def side(name: str, tools: frozenset[str]) -> SideResult:
        record = RunRecord(ok=True, tokens=1000, path=("refund",), nodes={"refund": NodeOutput(text="", tools=tools)})
        return SideResult(name=name, ref=name, cases={"a": CaseRuns(records=[record], checks=[[]])})

    summary = BenchSummary(
        "help",
        "help_channel",
        1,
        "",
        candidate=side("your changes", frozenset({"lookup"})),
        baseline=side("main", frozenset()),
    )
    assert summary.path_changes() == [("a", "(nothing)", "refund:lookup")]


def test_token_change_on_the_few_cases_that_moved_is_not_averaged_away() -> None:
    def side(name: str, moved: int, noise: float) -> SideResult:
        cases = {}
        for i in range(60):
            touched = i < 5
            tokens = 1000 * (2.0 if touched and moved else 1.0) * (1 + noise * (-1) ** i * (i % 7) / 7)
            path = ("triage", "refund") if touched and moved else ("triage",)
            cases[f"c{i}"] = CaseRuns(records=[RunRecord(ok=True, tokens=int(tokens), path=path)], checks=[[]])
        return SideResult(name=name, ref=name, cases=cases)

    summary = BenchSummary(
        "help", "help_channel", 1, "", candidate=side("your changes", 1, 0.2), baseline=side("main", 0, 0.0)
    )
    assert summary.token_change().significant is False  # 5 of 60 doubled: drowned by the noise on the rest
    sub = summary.changed_path_token_change()
    assert sub.n == 5 and sub.significant and sub.mean > 0.5
    text = render_text(summary, results_dir="x")
    assert (
        "5 cases on a different path: +" in text
        and "for a typical case, clearly more (p<0.01; likely between +" in text
    )


def test_unclear_tokens_are_not_called_the_same() -> None:
    from abt.bench.report import token_phrase
    from abt.bench.stats import paired

    assert token_phrase(paired([2.5, -0.2, 0.1])) == "can't tell if tokens changed (+80%)"
    assert token_phrase(paired([0.01, -0.01, 0.0])) == "same tokens"
    assert headline  # exported


def test_token_detail_uses_plain_verdict_words() -> None:
    from abt.bench.report import token_detail
    from abt.bench.stats import Comparison

    assert (
        token_detail(Comparison(30, 0.03, -0.04, 0.09, p=0.61), "") == "about the same: +3% for a typical case (p=0.61)"
    )
    assert (
        token_detail(Comparison(30, 0.001, -0.05, 0.05, p=0.9), "") == "about the same: 0% for a typical case (p=0.90)"
    )
    # "The same" needs a tight interval: with a wide one, a small mean only says nothing showed.
    assert (
        token_detail(Comparison(3, 0.03, -0.20, 0.30, p=0.61), "") == "+3% for a typical case, can't tell yet (p=0.61)"
    )
    assert token_detail(Comparison(3, 0.25, -0.5, 1.0, p=0.4), "") == "+25% for a typical case, can't tell yet (p=0.40)"
    # Which nodes moved is only worth saying when the change is clear.
    detail = token_detail(Comparison(30, 0.03, -0.04, 0.09, p=0.61), "escalate +182% · refund -100%")
    assert detail == "about the same: +3% for a typical case (p=0.61)"
    # Certain but tiny is still "the same" to a person.
    assert (
        token_detail(Comparison(5, 0.01, 0.0, 0.03, p=0.001), "refund +11%")
        == "about the same: +1% for a typical case (p<0.01)"
    )
    detail = token_detail(Comparison(5, 0.21, 0.12, 0.30, p=0.001), "refund +143% · escalate +40%")
    assert (
        detail
        == "+21% for a typical case, clearly more (p<0.01; likely between +12% and +30%); refund +143% · escalate +40%"
    )
    detail = token_detail(Comparison(5, -0.21, -0.30, -0.12, p=0.001), "")
    assert detail == "-21% for a typical case, clearly fewer (p<0.01; likely between -30% and -12%)"


def test_token_phrase_calls_a_tiny_certain_change_the_same() -> None:
    from abt.bench.report import token_phrase
    from abt.bench.stats import Comparison

    assert token_phrase(Comparison(5, 0.01, 0.0, 0.03, p=0.001)) == "same tokens"
    # Nothing showed, but a wide interval can't back "the same": the suite may just be too small to see.
    assert token_phrase(Comparison(3, 0.01, -0.3, 0.4, p=0.9)) == "can't tell if tokens changed (+1%)"
    assert token_phrase(Comparison(30, 0.01, -0.04, 0.06, p=0.9)) == "same tokens"
    assert token_phrase(Comparison(5, 0.05, 0.02, 0.08, p=0.001)) == "5% more tokens"
    assert token_phrase(Comparison(5, -0.05, -0.08, -0.02, p=0.001)) == "5% fewer tokens"


def test_the_detectable_line_only_shows_when_no_token_change_showed() -> None:
    from abt.bench.report import _stat_lines

    def lines(ratios: list[float]) -> list[str]:
        summary = _summary("x", [True] * 4, [True] * 4)
        assert summary.baseline is not None
        for i, (b, c) in enumerate(zip(summary.baseline.cases.values(), summary.candidate.cases.values(), strict=True)):
            b.records[0].tokens = 1000 + 100 * i
            c.records[0].tokens = int((1000 + 100 * i) * ratios[i])
        return _stat_lines(summary, summary.baseline)

    assert any("are easy to miss" in line for line in lines([1.05, 0.96, 1.04, 0.97]))
    assert not any("are easy to miss" in line for line in lines([1.5, 1.51, 1.49, 1.5]))


def test_quality_detail_uses_plain_verdict_words_at_one_run() -> None:
    import math

    from abt.bench.report import quality_detail
    from abt.bench.stats import Comparison

    base3 = {"a": 1.0, "b": 1.0, "c": 1.0}
    one_of_three = {"a": 1.0, "b": 0.0, "c": 0.0}
    unclear = quality_detail(Comparison(3, -0.67, math.nan, math.nan, p=0.5), base3, one_of_three)
    assert unclear == "can't tell yet (p=0.50): 1 of 3 cases passed (was 3 of 3)"
    worse = quality_detail(Comparison(3, -0.67, math.nan, math.nan, p=0.01), base3, one_of_three)
    assert worse == "clearly worse (p=0.01): 1 of 3 cases passed (was 3 of 3)"
    better = quality_detail(Comparison(3, 0.67, math.nan, math.nan, p=0.01), one_of_three, base3)
    assert better == "clearly better (p=0.01): 3 of 3 cases passed (was 1 of 3)"
    same = quality_detail(Comparison(3, 0.0, math.nan, math.nan, p=1.0), base3, base3)
    assert same == "no change: 3 of 3 cases passed, same as before"


def test_quality_detail_uses_plain_verdict_words_when_runs_repeat() -> None:
    from abt.bench.report import quality_detail

    base = {"a": 1.0, "b": 1.0, "c": 1.0}
    cand = {"a": 1.0, "b": 0.0, "c": 0.0}
    unclear = quality_detail(compare_pass_rates(base, cand), base, cand, runs=3)
    assert unclear == "can't tell yet (p=0.25): pass rate went from 100% to 33% (2 cases got worse, 0 got better)"
    wide_base, wide_cand = dict.fromkeys("abcdefgh", 1.0), dict.fromkeys("abcdefgh", 0.0)
    clear = quality_detail(compare_pass_rates(wide_base, wide_cand), wide_base, wide_cand, runs=3)
    assert clear == "clearly worse (p<0.01): pass rate went from 100% to 0% (8 cases got worse, 0 got better)"
    one = {"a": 1.0, "b": 0.5}
    assert quality_detail(compare_pass_rates(one, one), one, one, runs=3) == "no change: pass rate stayed at 75%"
    assert quality_detail(compare_pass_rates(base, {**base, "a": 0.0}), base, {**base, "a": 0.0}, runs=3).endswith(
        "(1 case got worse, 0 got better)"
    )


def test_rendered_report_shows_p_values_but_no_other_stats_jargon() -> None:
    import re

    for summary in (_flip_summary(4, 1, 15), _flip_summary(8, 0, 2), _flip_summary(0, 0, 5)):
        text = render_text(summary, results_dir="x")
        assert re.search(r"\bp\s*[=<]", text) or "no change" in text, text
        for word in ("significant", "power", "sign-flip", "Holm", "lower bound"):
            assert word not in text, (word, text)


def test_detectable_effect_is_none_once_significant() -> None:
    from abt.bench.report import detectable_effect
    from abt.bench.stats import compare_tokens

    barely_noise = compare_tokens({"a": 100.0, "b": 100.0, "c": 100.0}, {"a": 105.0, "b": 95.0, "c": 140.0})
    assert not barely_noise.significant
    mde = detectable_effect(barely_noise)
    assert mde is not None and mde > 0

    clear_change = compare_tokens({"a": 100.0, "b": 100.0, "c": 100.0}, {"a": 200.0, "b": 210.0, "c": 190.0})
    assert clear_change.significant
    assert detectable_effect(clear_change) is None

    identical = compare_tokens({"a": 100.0, "b": 100.0}, {"a": 100.0, "b": 100.0})
    assert detectable_effect(identical) is None  # no spread: can't say, rather than "~0%"


def test_execute_case_argv_parses_through_the_real_runner(tmp_path: Path) -> None:
    """Bench's argv and kwargs must survive `AbtRunner`'s own CLI parser (a bare positional is rejected there)."""
    from abt.bench.execute import Side, execute_case
    from abt.bench.models import Benchmark, Case
    from abt.runner import AbtRunner
    from abt.runner.cli_args import RunnerInvokeOptions
    from abt.runner.core import AbtRunnerResult

    seen: list[RunnerInvokeOptions] = []

    class CapturingRunner(AbtRunner):
        async def _cmd_dispatch(self, opts: RunnerInvokeOptions) -> AbtRunnerResult:
            seen.append(opts)
            return AbtRunnerResult(success=False, exception=RuntimeError("stop"))

    bench = Benchmark(name="b", workflow="support_ticket", cases=[Case(name="a", prompt="hi")])
    side = Side(name="main", label="main", manifest=None, runner=CapturingRunner(project_root=tmp_path))  # type: ignore[arg-type]
    record = asyncio.run(execute_case(side, bench, bench.cases[0]))

    assert record.error == "stop"  # a usage error would surface here as "unrecognized arguments"
    (opts,) = seen
    assert (opts.command, opts.select, opts.prompt) == ("dispatch", "support_ticket", "hi")
    assert opts.bypass_approvals == "deny"
    assert opts.skip_exposures is True


def test_detectable_effect_is_the_80_percent_power_change() -> None:
    import math
    import random

    from abt.bench.report import detectable_effect
    from abt.bench.stats import compare_tokens

    sigma, n = 0.3, 10
    spread = sigma * math.sqrt((n - 1) / n)  # +/- this around 0 gives a sample sd of exactly sigma
    base = {f"c{i}": 1000.0 for i in range(n)}
    null = {f"c{i}": 1000.0 * math.exp(spread * (-1) ** i) for i in range(n)}
    mde = detectable_effect(compare_tokens(base, null))
    assert mde is not None

    rng = random.Random(0)
    hits = 0
    for _ in range(600):
        cand = {k: v * math.exp(math.log1p(mde) + rng.gauss(0, sigma)) for k, v in base.items()}
        hits += compare_tokens(base, cand).significant
    assert 0.7 <= hits / 600 <= 0.9  # the old half-width rule detected its own "effect" only ~55% of the time


def test_quality_hint_names_the_flips_needed_at_one_run() -> None:
    base = _side("main", {"a": True, "b": True, "c": False}, dict.fromkeys("abc", ("x",)))
    cand = _side("your changes", {"a": True, "b": False, "c": True}, dict.fromkeys("abc", ("x",)))
    text = render_text(BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base), results_dir="x")
    assert "3 cases are too few to show a quality change; add cases" in text

    same = _side("your changes", {"a": True, "b": True, "c": False}, dict.fromkeys("abc", ("x",)))
    text = render_text(BenchSummary("help", "help_channel", 1, "", candidate=same, baseline=base), results_dir="x")
    assert "change the same way" not in text  # nothing changed: nothing to say

    text = render_text(BenchSummary("help", "help_channel", 3, "", candidate=cand, baseline=base), results_dir="x")
    assert "change the same way" not in text  # a case that went 0 -> 1 -> 1 of 3 runs is not a flip either


def _flip_summary(fixed: int, broke: int, steady: int) -> BenchSummary:
    names = [f"f{i}" for i in range(fixed)] + [f"b{i}" for i in range(broke)] + [f"s{i}" for i in range(steady)]
    nodes = dict.fromkeys(names, ("x",))
    base = _side("main", {**dict.fromkeys(names[:fixed], False), **dict.fromkeys(names[fixed:], True)}, nodes)
    cand = _side(
        "your changes",
        {**dict.fromkeys(names[:fixed], True), **dict.fromkeys(names[fixed : fixed + broke], False)}
        | dict.fromkeys(names[fixed + broke :], True),
        nodes,
    )
    return BenchSummary("help", "help_channel", 1, "", candidate=cand, baseline=base)


def test_flips_hint_accounts_for_opposing_flips_and_case_count() -> None:
    one_way = render_text(_flip_summary(4, 0, 6), results_dir="x")
    assert "to show a quality change, at least 5 cases must change the same way (so far: 4 better, 0 worse)" in one_way
    assert (
        "to show a quality change, at least 5 cases must change the same way (so far: 0 better, 4 worse)"
        in render_text(_flip_summary(0, 4, 6), results_dir="x")
    )

    # 6-1 is p=0.070: the "5+" floor only holds when nothing flipped back
    mixed = render_text(_flip_summary(4, 1, 15), results_dir="x")
    assert (
        "to show a quality change, at least 7 cases must get better while 1 gets worse (so far: 4 better, 1 worse)"
        in mixed
    )
    assert (
        "to show a quality change, at least 7 cases must get worse while 1 gets better (so far: 1 better, 4 worse)"
        in render_text(_flip_summary(1, 4, 15), results_dir="x")
    )
    assert "at least 7 cases must change one way while 1 change the other (so far: 1 better, 1 worse)" in render_text(
        _flip_summary(1, 1, 15), results_dir="x"
    )

    tiny = render_text(_flip_summary(3, 0, 1), results_dir="x")
    assert "4 cases are too few to show a quality change; add cases" in tiny


def test_detectable_effect_line_does_not_print_absurd_percentages() -> None:
    from abt.bench.report import _detect_line

    assert (
        _detect_line(10, 0.25)
        == "with 10 cases, token changes under ~25% are easy to miss. Add cases to catch smaller ones."
    )
    assert _detect_line(3, 1000.0) == "3 cases are too few to see any token change. Add cases."


def _mcnemar_mid_p(fixed: int, regressed: int) -> float:
    """Reference: two-sided exact binomial test on the discordant pairs, minus half the observed point."""
    import math

    m = fixed + regressed
    if m == 0:
        return 1.0
    k = min(fixed, regressed)
    tail = sum(math.comb(m, i) for i in range(k + 1)) / 2**m
    return min(1.0, 2 * tail - math.comb(m, k) / 2**m)


def test_sign_flip_mid_p_is_mcnemar_mid_p_on_pass_fail_cases() -> None:
    from abt.bench.stats import sign_flip_mid_p

    for fixed in range(17):
        for regressed in range(17 - fixed):
            p = sign_flip_mid_p([1.0] * fixed + [-1.0] * regressed)
            assert p == pytest.approx(_mcnemar_mid_p(fixed, regressed), abs=1e-12), (fixed, regressed)
    assert sign_flip_mid_p([1.0] * 4) == pytest.approx(0.0625)
    assert sign_flip_mid_p([1.0] * 5) == pytest.approx(0.03125)  # the fewest one-way flips that can be significant
    assert sign_flip_mid_p([1.0] + [-1.0] * 7) == pytest.approx(0.0390625)
    assert sign_flip_mid_p([]) == sign_flip_mid_p([0.0, 0.0]) == 1.0


def test_sign_flip_mid_p_does_not_depend_on_the_scale_of_the_differences() -> None:
    """Pass-rate differences are fractions (1/3, 2/3...): sums like 1/3 + 1/3 + 1/3 must still tie with 1.0."""
    from abt.bench.stats import sign_flip_mid_p

    assert sign_flip_mid_p([1 / 3] * 3) == pytest.approx(sign_flip_mid_p([1.0] * 3)) == pytest.approx(0.125)
    ints = [1, 2, 1, 3, -1, 1, 2, -2, 1]
    for scale in (1 / 3, 1 / 5, 1 / 7):
        assert sign_flip_mid_p([d * scale for d in ints]) == pytest.approx(sign_flip_mid_p([float(d) for d in ints]))


def test_sign_flip_mid_p_samples_above_the_exact_limit_and_is_repeatable() -> None:
    from abt.bench.stats import sign_flip_mid_p

    diffs = [1.0] * 14 + [-1.0] * 6  # 20 changed cases: sampled
    first = sign_flip_mid_p(diffs)
    assert first == sign_flip_mid_p(diffs)  # fixed seed
    assert first == pytest.approx(_mcnemar_mid_p(14, 6), abs=0.01)


def test_quality_has_no_interval() -> None:
    import math

    q = compare_pass_rates({"a": 1.0, "b": 1.0}, {"a": 0.0, "b": 1.0})
    assert math.isnan(q.low) and math.isnan(q.high)
    assert q.mean == pytest.approx(-0.5)


def test_runs_are_averaged_not_voted() -> None:
    # 12 cases drop from 5/5 to 3/5 passing. A majority vote calls every case "passed" on both sides and sees nothing.
    base = {f"c{i}": 1.0 for i in range(12)}
    cand = {f"c{i}": 0.6 for i in range(12)}
    q = compare_pass_rates(base, cand)
    assert q.mean == pytest.approx(-0.4)
    assert q.verdict == "worse"


def test_quality_test_size_and_power_with_repeated_runs() -> None:
    import random

    from abt.bench.stats import sign_flip_mid_p

    rng = random.Random(7)

    def rates(truth: list[float], runs: int) -> dict[str, float]:
        return {f"c{i}": sum(rng.random() < p for _ in range(runs)) / runs for i, p in enumerate(truth)}

    def rejection_rate(n: int, runs: int, drop: float, reps: int) -> tuple[float, float]:
        new = old = 0
        for _ in range(reps):
            truth = [rng.choice([0.9, 0.7, 0.5, 0.3]) for _ in range(n)]
            base, cand = rates(truth, runs), rates([max(0.0, p - drop) for p in truth], runs)
            new += compare_pass_rates(base, cand).significant
            voted = [float(cand[c] > 0.5) - float(base[c] > 0.5) for c in base]
            old += sign_flip_mid_p(voted) < 0.05  # what a majority vote followed by McNemar would say
        return new / reps, old / reps

    assert rejection_rate(10, 3, 0.0, 400)[0] <= 0.06  # nothing changed: false alarms stay near 5%
    power, voted_power = rejection_rate(20, 5, 0.15, 300)  # a 15-point drop, five runs per case
    assert power > 0.5 and power > voted_power + 0.2
    one_run, one_run_voted = rejection_rate(20, 1, 0.15, 100)
    assert one_run == one_run_voted  # one run per case: the two are the same test


def test_table_shows_pass_rate_when_runs_repeat() -> None:
    base = _side("main", {"a": True, "b": True}, {"a": ("x",), "b": ("x",)})
    cand = _side("your changes", {"a": True, "b": False}, {"a": ("x",), "b": ("x",)})
    one = render_text(BenchSummary("h", "h", 1, "", candidate=cand, baseline=base), results_dir="x")
    many = render_text(BenchSummary("h", "h", 3, "", candidate=cand, baseline=base), results_dir="x")
    assert "passed   tokens/case" in one and " 1/2 " in one
    assert "pass rate   tokens/case" in many and "50%" in many and "100%" in many


def _rated_side(name: str, runs: int, passed: dict[str, int]) -> SideResult:
    """A side where case *c* passed ``passed[c]`` of its *runs* runs."""
    cases = {}
    for case, k in passed.items():
        records = [RunRecord(ok=True, tokens=1000, path=("x",)) for _ in range(runs)]
        cases[case] = CaseRuns(records=records, checks=[[] if i < k else [_fail(case)] for i in range(runs)])
    return SideResult(name=name, ref=f"{name} @ abc1234", cases=cases)


def test_sign_flip_mid_p_is_still_mcnemar_beyond_sixteen_flips() -> None:
    """A 40-case benchmark at one run per case easily has 17+ flips; sampling there could flip the verdict."""
    from abt.bench.stats import sign_flip_mid_p

    for changed in range(17, 61):
        for regressed in range(changed // 2 + 1):
            fixed = changed - regressed
            p = sign_flip_mid_p([1.0] * fixed + [-1.0] * regressed)
            assert p == pytest.approx(_mcnemar_mid_p(fixed, regressed), abs=1e-12), (fixed, regressed)


def test_headline_and_lists_follow_the_mean_rate_when_runs_repeat() -> None:
    # Every case slips from 5/5 to 3/5: still a majority pass on both sides, yet 100% -> 60%.
    base = _rated_side("main", 5, {"a": 5, "b": 5, "c": 5})
    cand = _rated_side("your changes", 5, {"a": 3, "b": 3, "c": 3})
    text = render_text(BenchSummary("h", "h", 5, "", candidate=cand, baseline=base), results_dir="x")
    assert text.splitlines()[0].startswith("? Your changes vs main: can't tell if quality changed (0 better, 3 worse)")
    assert "no quality change seen" not in text
    assert "pass rate dropped" in text and "failed in 2 of 5 runs" in text

    better = render_text(BenchSummary("h", "h", 5, "", candidate=base, baseline=cand), results_dir="x")
    assert "pass rate rose" in better and "pass rate dropped" not in better

    unchanged = render_text(BenchSummary("h", "h", 5, "", candidate=base, baseline=base), results_dir="x")
    assert unchanged.splitlines()[0].startswith("? Main vs main: no quality change in 3 cases, too few to show one")


def test_single_side_headline_reports_the_mean_rate_when_runs_repeat() -> None:
    side = _rated_side("your changes", 5, {"a": 5, "b": 3})
    assert headline(BenchSummary("h", "h", 5, "", candidate=side)).startswith("Your changes: 80% pass rate")
    assert headline(BenchSummary("h", "h", 1, "", candidate=_side("your changes", {"a": True}, {"a": ("x",)}))) == (
        "Your changes: 1/1 cases passed · 1.0k tokens/case."
    )


def test_quality_hint_at_repeated_runs_names_the_case_floor() -> None:
    base = _rated_side("main", 5, {"a": 5, "b": 5, "c": 5})
    cand = _rated_side("your changes", 5, {"a": 3, "b": 3, "c": 5})
    text = render_text(BenchSummary("h", "h", 5, "", candidate=cand, baseline=base), results_dir="x")
    assert "3 cases are too few to show a quality change; add cases" in text  # too few to ever reach it

    names = [f"c{i}" for i in range(8)]
    wide_base = _rated_side("main", 5, dict.fromkeys(names, 5))
    wide_cand = _rated_side("your changes", 5, {n: 3 if i < 2 else 5 for i, n in enumerate(names)})
    text = render_text(BenchSummary("h", "h", 5, "", candidate=wide_cand, baseline=wide_base), results_dir="x")
    assert "to show a quality change, at least 5 cases must change the same way (so far: 0 better, 2 worse)" in text
    assert "2 cases got worse, 0 got better" in text

    split = _rated_side("your changes", 5, {f"c{i}": 5 if i < 3 else 3 for i in range(6)})
    even = _rated_side("main", 5, {f"c{i}": 4 for i in range(6)})
    text = render_text(BenchSummary("h", "h", 5, "", candidate=split, baseline=even), results_dir="x")
    assert (
        "3 cases got worse, 3 got better" in text and "change the same way" not in text
    )  # enough cases moved: noise, not too few


def test_failed_runs_count_towards_tokens() -> None:
    """A side that crashes after spending tokens must not look cheaper because the crash was left out."""
    ok = RunRecord(ok=True, tokens=1000)
    crashed = RunRecord(ok=False, error="boom", tokens=3000)
    provider = RunRecord(ok=False, error="429", infra_error=True, tokens=9000)
    no_tokens = RunRecord(ok=False, error="boom")
    runs = CaseRuns(records=[ok, crashed, provider, no_tokens], checks=[[], [], [], []])
    assert runs.tokens == 2000  # the provider error and the run that spent nothing are left out


def test_token_split_is_recorded() -> None:
    rr = RunResult(ok=True, agent_name="a", input_tokens=700, output_tokens=300)
    record = record_from_result(rr, node_kinds={"a": "agent"}, elapsed=1.5)
    assert (record.input_tokens, record.output_tokens, record.tokens) == (700, 300, 1000)


def test_time_per_case_is_the_median_over_cases() -> None:
    from abt.bench.report import _secs

    def side(name: str, seconds: list[float]) -> SideResult:
        cases = {
            f"c{i}": CaseRuns(records=[RunRecord(ok=True, tokens=1, elapsed=t)], checks=[[]])
            for i, t in enumerate(seconds)
        }
        return SideResult(name=name, ref=name, cases=cases)

    assert side("a", [4.0, 100.0, 6.0]).median_seconds() == 6.0  # one slow case doesn't drag it
    assert side("a", [2.0, 4.0]).median_seconds() == 3.0
    assert (_secs(0.04), _secs(7.26), _secs(42.4), _secs(125)) == ("0.0s", "7.3s", "42s", "2m05s")
    summary = BenchSummary(
        "h", "h", 1, "", candidate=side("your changes", [8.0, 8.0]), baseline=side("main", [4.0, 4.0])
    )
    text, md = render_text(summary, results_dir="x"), render_markdown(summary)
    assert "tokens/case   time/case" in text and "  8.0s" in text
    assert "| tokens/case | time/case |" in md and "| 4.0s |" in md


def test_per_node_tokens_use_the_runs_behind_the_case_mean() -> None:
    """A run that crashed before any model call must not dilute the node means below the case total."""
    ok = RunRecord(ok=True, tokens=1000, nodes={"a": NodeOutput("", tokens=400), "b": NodeOutput("", tokens=600)})
    early_crash = RunRecord(ok=False, error="boom")
    runs = CaseRuns(records=[ok, early_crash], checks=[[], []])
    assert runs.tokens == 1000
    assert runs.node_tokens() == {"a": 400, "b": 600}


def test_time_ignores_runs_that_crashed_before_spending_anything() -> None:
    ok = RunRecord(ok=True, tokens=10, elapsed=10.0)
    spent_then_failed = RunRecord(ok=False, error="boom", tokens=5, elapsed=20.0)
    instant_crash = RunRecord(ok=False, error="boom", elapsed=0.1)
    provider = RunRecord(ok=False, error="429", infra_error=True, elapsed=99.0)
    runs = CaseRuns(records=[ok, spent_then_failed, instant_crash, provider], checks=[[], [], [], []])
    assert runs.seconds == 15.0


def test_a_successful_run_without_token_counts_adds_time_but_not_tokens() -> None:
    free = RunRecord(ok=True, tokens=0, elapsed=2.0)
    paid = RunRecord(ok=True, tokens=100, elapsed=4.0)
    runs = CaseRuns(records=[free, paid], checks=[[], []])
    assert runs.seconds == 3.0 and runs.tokens == 100.0


def test_secs_rounds_once_and_marks_nothing_finished() -> None:
    from abt.bench.report import _secs

    assert [_secs(n) for n in (0, 9.94, 9.96, 59.4, 59.6, 3599.9)] == ["0.0s", "9.9s", "10s", "59s", "1m00s", "60m00s"]
    assert _secs(None) == "-"
    empty = SideResult(name="main", ref="main", cases={"c": CaseRuns(records=[RunRecord(ok=False, infra_error=True)])})
    assert empty.median_seconds() is None


def test_the_side_that_runs_first_alternates_with_each_repetition(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provider drift (load, caching, model updates) must not land on one side only: with repeated runs the
    sides swap places each repetition, and every case still collects its runs in repetition order."""
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    seen: list[str] = []

    async def fake_execute(side, bench, case):
        seen.append(side.name)
        return RunRecord(ok=True, tokens=100 * len(seen), path=(side.name,))

    async def fake_grade(record, case, judge, **_):
        return []

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    bench = Benchmark(name="b", workflow="p", cases=[{"name": "c0"}])
    sides = [Side(name=n, label=n, manifest=None, runner=None) for n in ("main", "mine")]  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    [[main, mine]] = asyncio.run(
        bench_run._run_all([(bench, sides)], 3, judge, bench_run._Progress(None), asyncio.Semaphore(1))
    )
    assert seen == ["main", "mine", "mine", "main", "main", "mine"]
    assert [r.tokens for r in main.cases["c0"].records] == [100, 400, 500]  # repetition order, not finish order
    assert [r.tokens for r in mine.cases["c0"].records] == [200, 300, 600]


def test_progress_rows_name_the_round_when_runs_repeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row label like 'run main 1/3' reads as a second X/Y next to the run counter; rows say 'round'."""
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    labels: list[str] = []

    class Spy(bench_run._Progress):
        def runs(self, label, total):
            labels.append(label)
            return super().runs(label, total)

    async def fake_execute(side, bench, case):
        return RunRecord(ok=True)

    async def fake_grade(record, case, judge, **_):
        return []

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    bench = Benchmark(name="b", workflow="p", cases=[{"name": "c0"}])
    sides = [Side(name=n, label=n, manifest=None, runner=None) for n in ("main", "mine")]  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    asyncio.run(bench_run._run_all([(bench, sides)], 2, judge, Spy(None), asyncio.Semaphore(1)))
    asyncio.run(bench_run._run_all([(bench, sides)], 1, judge, Spy(None), asyncio.Semaphore(1)))
    asyncio.run(bench_run._run_all([(bench, sides[:1])], 2, judge, Spy(None), asyncio.Semaphore(1)))  # --no-baseline
    assert labels == [
        "run main · round 1/2",
        "run mine · rounds 1-2/2",  # one side ends a round and starts the next: one wait, not two
        "run main · round 2/2",
        "run main",
        "run mine",
        "run main",  # no baseline: nothing to alternate, so one phase
    ]


def test_holm_adjusts_p_values_step_down() -> None:
    from abt.bench.stats import holm

    assert holm([0.01, 0.04, 0.03]) == pytest.approx([0.03, 0.06, 0.06])
    assert holm([0.5]) == [0.5]
    assert holm([0.001, 0.2, 0.3, 0.04]) == pytest.approx([0.004, 0.4, 0.4, 0.12])
    assert holm([]) == []


def test_quality_drop_gate_size_and_power() -> None:
    import random

    from abt.bench.stats import compare_noninferior

    rng = random.Random(11)

    def rates(truth: list[float], runs: int) -> dict[str, float]:
        return {f"c{i}": sum(rng.random() < p for _ in range(runs)) / runs for i, p in enumerate(truth)}

    def cleared(n: int, runs: int, drop: float, margin: float, reps: int) -> float:
        hits = 0
        for _ in range(reps):
            truth = [rng.choice([0.9, 0.7, 0.5, 0.3]) for _ in range(n)]
            base, cand = rates(truth, runs), rates([p - drop for p in truth], runs)
            hits += compare_noninferior(base, cand).low > -margin
        return hits / reps

    assert cleared(20, 3, 0.10, 0.10, 800) <= 0.05  # a drop of exactly the margin is not waved through
    assert cleared(40, 5, 0.0, 0.15, 300) >= 0.8  # no change at all: a big enough suite proves it


def _summary(name: str, base: list[bool], cand: list[bool], runs: int = 1) -> BenchSummary:
    keys = [f"c{i}" for i in range(len(base))]
    paths = dict.fromkeys(keys, ("x",))
    return BenchSummary(
        name,
        "wf",
        runs,
        "",
        candidate=_side("your changes", dict(zip(keys, cand, strict=True)), paths),
        baseline=_side("main", dict(zip(keys, base, strict=True)), paths),
    )


def test_quality_drop_gate_needs_proof_and_says_how_much_the_cases_can_prove(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from abt.bench.run import BenchOptions, _gate_exit_code

    def exit_code(summaries: list[BenchSummary], margin: float) -> int:
        return _gate_exit_code(summaries, BenchOptions(project_root=Path("."), fail_on_quality_drop=margin))

    same = _summary("big", [True] * 40, [True] * 40)  # nothing changed in 40 cases
    assert exit_code([same], 10) == 0
    assert exit_code([same], 5) == 1
    err = capsys.readouterr().err
    # lower bound -7 points; the margin 40 cases could prove at 80% power is wider: 6.9 * (1 + 0.84 / 2.02) = 10
    assert err.strip() == (
        "big: can't confirm quality dropped by less than 5 points: these results allow a drop of up to 7 points. "
        "A suite this size can only confirm drops smaller than about 10 points; add cases."
    )

    broke = _summary("small", [True] * 10, [True] * 6 + [False] * 4)
    assert exit_code([broke], 50) == 1
    assert exit_code([same, broke], 10) == 1  # every benchmark has to clear it
    assert exit_code([_summary("tiny", [True] * 5, [True] * 5)], 10) == 1  # too few cases to prove anything
    capsys.readouterr()
    assert exit_code([_summary("three", [True] * 3, [False, False, True])], 10) == 1
    err = capsys.readouterr().err  # the interval is wider than the 0-100 scale: say so instead of printing -151
    assert err.strip() == (
        "three: can't confirm quality dropped by less than 10 points: 3 cases are too few to tell. Add cases."
    )
    no_baseline = BenchSummary("x", "wf", 1, "", candidate=_side("your changes", {"a": True}, {"a": ("x",)}))
    capsys.readouterr()
    assert exit_code([no_baseline], 5) == 0  # nothing to compare with: nothing to gate
    assert capsys.readouterr().err.strip() == "x: gates skipped, nothing to compare with."


def test_quality_drop_gate_does_not_trust_a_few_runs_to_stand_for_a_broken_case() -> None:
    from abt.bench.run import BenchOptions, _gate_exit_code

    opts = BenchOptions(project_root=Path("."), fail_on_quality_drop=5)
    # A drop usually sits in a few cases that break outright, so more runs per case must not shrink the
    # allowance for that: 20 identical cases cannot rule out 5 points at 1 run, nor at 3.
    assert _gate_exit_code([_summary("s", [True] * 20, [True] * 20, runs=1)], opts) == 1
    assert _gate_exit_code([_summary("s", [True] * 20, [True] * 20, runs=3)], opts) == 1


def test_quality_drop_margin_must_be_a_number_in_range() -> None:
    from click.testing import CliRunner

    from abt.cli.bench import _bench_cmd

    for bad in ("nan", "-1", "0", "101"):
        result = CliRunner().invoke(_bench_cmd, ["--fail-on-quality-drop", bad])
        assert result.exit_code == 2, bad
        assert "--fail-on-quality-drop" in result.output


def test_the_first_line_leads_with_a_verdict_mark() -> None:
    from abt.bench.report import verdict_mark

    assert verdict_mark(_summary("s", [True] * 10, [True] * 10)) == "✓"
    assert verdict_mark(_summary("s", [False] * 10, [True] * 10)) == "✓"
    assert verdict_mark(_summary("s", [True] * 10, [False] * 10)) == "✗"
    assert verdict_mark(_summary("s", [True] * 3, [True] * 3)) == "?"  # too few cases to show a change
    assert verdict_mark(_summary("s", [True, False] * 5, [False, True] * 5)) == "?"  # 5 better, 5 worse
    assert headline(_summary("s", [True] * 10, [False] * 10)).startswith("✗ Your changes vs main")
    no_baseline = BenchSummary("x", "wf", 1, "", candidate=_side("your changes", {"a": True}, {"a": ("x",)}))
    assert verdict_mark(no_baseline) == ""


def test_a_case_on_a_different_path_is_not_waved_through_with_a_tick() -> None:
    from abt.bench.report import verdict_mark

    keys = [f"c{i}" for i in range(10)]
    same = {k: ("a",) for k in keys}
    moved = {**same, "c9": ("b",)}
    base = _side("main", dict.fromkeys(keys, True), same)
    cand = _side("your changes", dict.fromkeys(keys, True), moved)
    assert verdict_mark(BenchSummary("s", "wf", 1, "", candidate=cand, baseline=base)) == "?"
    assert verdict_mark(BenchSummary("s", "wf", 1, "", candidate=base, baseline=base)) == "✓"


def test_a_single_run_failure_does_not_say_failed_in_1_of_1_runs() -> None:
    text = render_text(_summary("s", [True] * 2, [True, False]), results_dir="x")
    assert "newly failing" in text and "of 1 runs" not in text


def test_gates_cannot_combine_with_no_baseline() -> None:
    from click.testing import CliRunner

    from abt.cli.bench import _bench_cmd

    result = CliRunner().invoke(_bench_cmd, ["--no-baseline", "--fail-on-regression"])
    assert result.exit_code != 0 and "--fail-on-regression needs a baseline" in str(result.exception or result.output)
    for bad in ("nan", "-1", "0"):
        result = CliRunner().invoke(_bench_cmd, ["--fail-on-token-increase", bad])
        assert result.exit_code == 2, bad


def test_token_gate_fails_when_your_side_never_ran() -> None:
    from abt.bench.run import BenchOptions, _gate_exit_code

    broken = RunRecord(ok=False, error="boom")
    cand = SideResult(name="your changes", ref="x", cases={"a": CaseRuns(records=[broken], checks=[[]])})
    base = _side("main", {"a": True}, {"a": ("x",)})
    opts = BenchOptions(project_root=Path("."), fail_on_token_increase=10)
    assert _gate_exit_code([BenchSummary("s", "wf", 1, "", candidate=cand, baseline=base)], opts) == 1


def test_a_benchmark_without_cases_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "empty.yaml"
    path.write_text("workflow: wf\ncases: []\n", encoding="utf-8")
    with pytest.raises(AbtError, match="`cases:` is empty"):
        loader.load_benchmark(path)


def test_a_failed_baseline_checkout_leaves_no_temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from abt.bench.baseline import Baseline, GitState, baseline_worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    state = GitState(repo_root=repo, project_rel=Path("."), branch="main", head="0" * 40, dirty=False)
    with pytest.raises(AbtError), baseline_worktree(state, Baseline("main", "f" * 40, "ref"), repo):
        pass
    assert list(scratch.iterdir()) == []


def test_holm_keeps_a_suite_of_benchmarks_from_failing_by_chance(capsys: pytest.CaptureFixture[str]) -> None:
    from abt.bench.run import BenchOptions, _gate_exit_code

    opts = BenchOptions(project_root=Path("."), fail_on_regression=True)
    worse = [_summary(f"b{i}", [True] * 5, [False] * 5) for i in range(3)]  # each alone: p = 0.031
    assert _gate_exit_code(worse[:1], opts) == 1
    capsys.readouterr()
    assert _gate_exit_code(worse, opts) == 0  # three at once: adjusted p = 0.094
    assert capsys.readouterr().err.splitlines()[0] == (
        "b0: quality looks worse, but with 3 benchmarks in this run that could be chance, so the gate passes"
    )
    broken = BenchSummary(
        "dead",
        "wf",
        1,
        "",
        candidate=SideResult(
            name="your changes",
            ref="x",
            cases={"a": CaseRuns(records=[RunRecord(ok=False, error="boom")], checks=[[_fail("a")]])},
        ),
        baseline=_side("main", {"a": True}, {"a": ("x",)}),
    )
    assert _gate_exit_code([*worse, broken], opts) == 1  # a side where nothing ran fails whatever the p-value


def _case_run() -> tuple[Case, RunRecord, list]:
    from abt.evaluation.checks import CheckResult

    case = Case(name="late_refund", prompt="hi", sources={"ticket": "refund me"}, vars={"k": 1})
    record = RunRecord(
        ok=True,
        path=("triage", "refund"),
        tokens=1000,
        input_tokens=700,
        output_tokens=300,
        elapsed=2.5,
        started_at=1000.0,
        nodes={
            "triage": NodeOutput(text='{"route": "refund"}', tokens=400),
            "refund": NodeOutput(text="Refunding 84 EUR", tools=frozenset({"lookup"}), tokens=600),
        },
    )
    checks = [
        CheckResult('refund says "84 EUR"', True, "", "says"),
        CheckResult('refund says "84 EUR"', False, "no", "says"),
    ]
    return case, record, checks


def test_a_result_row_is_shaped_for_eval_tools() -> None:
    from abt.bench.results import result_row

    case, record, checks = _case_run()
    row = result_row("candidate", "feat/x @ abc1234", case, case.name, 2, record, checks, benchmark="support")
    assert row["id"] == "late_refund/candidate/run2"
    assert row["input"] == {"prompt": "hi", "sources": {"ticket": "refund me"}, "vars": {"k": 1}}
    assert row["output"] == "Refunding 84 EUR"  # the last node of the path
    assert row["scores"] == {'refund says "84 EUR"': 1.0, 'refund says "84 EUR" #2': 0.0, "case_pass": 0.0}
    assert row["metrics"] == {
        "prompt_tokens": 700,
        "completion_tokens": 300,
        "tokens": 1000,
        "start": 1000.0,
        "end": 1002.5,
        "duration_s": 2.5,
    }
    assert row["error"] is None
    meta = row["metadata"]
    assert (meta["case"], meta["side"], meta["ref"], meta["run"], meta["passed"]) == (
        "late_refund",
        "candidate",
        "feat/x @ abc1234",
        2,
        False,
    )
    assert meta["path"] == ["triage", "refund"] and meta["tools"] == {"refund": ["lookup"]}
    assert [c["passed"] for c in meta["checks"]] == [True, False]


def test_a_provider_error_run_has_no_case_score() -> None:
    from abt.bench.results import result_row

    record = RunRecord(ok=False, error="429 slow down", infra_error=True)
    row = result_row("baseline", "main", None, "a", 1, record, [], benchmark="b")
    assert row["scores"] == {"case_pass": None} and row["output"] is None and row["input"] == {}
    assert row["error"] == "429 slow down" and row["metadata"]["infra_error"] is True


NO_PROJECT_CONFIG = SimpleNamespace(for_agent=lambda _name: None)


def test_run_setup_records_what_it_takes_to_reproduce_without_leaking_model_kwargs() -> None:
    from abt.bench.baseline import Baseline, GitState
    from abt.bench.execute import Side
    from abt.bench.results import run_metadata

    agents = {
        "triage": SimpleNamespace(
            model_id="m-1", temperature=0.1, model_kwargs={"reasoning_effort": "low", "api_key": "sk-secret"}
        ),
        "refund": SimpleNamespace(model_id=None, temperature=None, model_kwargs=None),
    }
    manifest = SimpleNamespace(agents=agents, project_config=NO_PROJECT_CONFIG)
    kinds = {"ticket": "source", "triage": "agent", "refund": "agent"}
    sides = [Side(name=n, label=n, manifest=manifest, runner=None, node_kinds=kinds) for n in ("main", "mine")]  # type: ignore[arg-type]
    bench = Benchmark(name="b", workflow="support", cases=[{"name": "a", "prompt": "x"}], stub_tools={"push": None})
    state = GitState(repo_root=Path("."), project_rel=Path("."), branch="feat/x", head="f" * 40, dirty=True)
    setup = run_metadata(
        bench,
        sides,
        runs=3,
        threads=4,
        judge_model="judge-1",
        state=state,
        baseline=Baseline(ref="main", sha="a" * 40, how="merge-base"),
    )
    assert setup["runs"] == 3 and setup["threads"] == 4 and setup["judge_model"] == "judge-1"
    assert setup["side_order"] == "alternating" and setup["stub_tools"] == ["push"]
    assert setup["sides"]["baseline"]["sha"] == "a" * 40
    assert setup["sides"]["candidate"]["sha"] == "f" * 40 and setup["sides"]["candidate"]["dirty"] is True
    assert setup["sides"]["candidate"]["agents"] == {
        "triage": {"model_id": "m-1", "temperature": 0.1, "reasoning_effort": "low"},
        "refund": {"model_id": None, "temperature": None, "reasoning_effort": None},
    }
    assert "sk-secret" not in str(setup)
    assert (
        setup["benchmark"]["sha256"]
        == run_metadata(bench, sides, runs=1, threads=1, judge_model=None, state=None, baseline=None)["benchmark"][
            "sha256"
        ]
    )
    other = Benchmark(name="b", workflow="support", cases=[{"name": "a", "prompt": "y"}], stub_tools={"push": None})
    assert (
        run_metadata(other, sides, runs=1, threads=1, judge_model=None, state=None, baseline=None)["benchmark"][
            "sha256"
        ]
        != setup["benchmark"]["sha256"]
    )
    assert (
        "sha"
        not in run_metadata(bench, sides, runs=1, threads=1, judge_model=None, state=None, baseline=None)["sides"][
            "candidate"
        ]
    )
    assert "Holm" in setup["statistics"]["regression_gate"] and "interval" in setup["statistics"]["quality_drop_gate"]
    alone = run_metadata(bench, sides[:1], runs=3, threads=1, judge_model=None, state=None, baseline=None)
    assert alone["side_order"] == "single side"
    assert (
        run_metadata(bench, sides, runs=1, threads=1, judge_model=None, state=None, baseline=None)["side_order"]
        == "baseline first"
    )


def test_results_are_written_as_rows_setup_and_outputs(tmp_path: Path) -> None:

    from abt.bench.results import write_results

    case, record, checks = _case_run()
    runs = CaseRuns(records=[record], checks=[checks])
    side = SideResult(name="your changes", ref="feat/x @ abc", cases={"late_refund": runs})
    summary = BenchSummary("b", "wf", 1, "", candidate=side)
    bench = Benchmark(name="b", workflow="wf", cases=[case.model_dump()])
    write_results(tmp_path, [side], summary, bench, {"runs": 1})
    rows = [json.loads(line) for line in (tmp_path / "results.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows] == ["late_refund/candidate/run1"]
    assert json.loads((tmp_path / "run.json").read_text()) == {"runs": 1}
    assert (tmp_path / "outputs" / "late_refund" / "candidate" / "run1" / "refund.md").read_text() == "Refunding 84 EUR"
    assert (tmp_path / "summary.md").exists()


def _strict_loads(line: str) -> dict:
    import json

    def reject(constant: str) -> None:
        raise ValueError(f"not JSON: {constant}")

    return json.loads(line, parse_constant=reject)


def test_results_are_strict_json_even_when_a_case_var_is_nan(tmp_path: Path) -> None:
    case, record, checks = _case_run()
    case = case.model_copy(update={"vars": {"x": float("nan"), "y": float("inf")}})
    side = SideResult(name="your changes", ref="r", cases={"late_refund": CaseRuns(records=[record], checks=[checks])})
    bench = Benchmark(name="b", workflow="wf", cases=[case.model_dump()])
    from abt.bench.results import write_results

    write_results(tmp_path, [side], BenchSummary("b", "wf", 1, "", candidate=side), bench, {"runs": 1})
    rows = [_strict_loads(line) for line in (tmp_path / "results.jsonl").read_text().splitlines()]
    assert rows[0]["input"]["vars"] == {"x": None, "y": None}


def test_result_rows_join_to_the_exported_dataset_by_id() -> None:
    from abt.bench.export import dataset_rows
    from abt.bench.results import result_row

    case, record, checks = _case_run()
    bench = Benchmark(name="support", workflow="wf", cases=[case.model_dump()])
    row = result_row("candidate", "r", case, case.name, 1, record, checks, benchmark=bench.name)
    assert row["metadata"]["dataset_id"] == dataset_rows(bench)[0]["id"]


def test_run_setup_survives_an_uninstalled_distribution(monkeypatch: pytest.MonkeyPatch) -> None:
    from importlib.metadata import PackageNotFoundError

    from abt.bench import results
    from abt.bench.execute import Side

    def missing(_name: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr(results, "version", missing)
    bench = Benchmark(name="b", workflow="wf", cases=[{"name": "a"}])
    side = Side(name="m", label="m", manifest=SimpleNamespace(agents={}), runner=None)  # type: ignore[arg-type]
    setup = results.run_metadata(bench, [side], runs=1, threads=1, judge_model=None, state=None, baseline=None)
    assert setup["abt_version"] == "0.0.0"


def test_run_setup_records_the_profile_model_for_agents_and_judge_without_their_own() -> None:
    from abt.bench.execute import Side
    from abt.bench.results import run_metadata
    from abt.profiles._context import _active_profile
    from abt.profiles.models import ProfileTarget

    agents = {"triage": SimpleNamespace(model_id=None, temperature=None, model_kwargs=None)}
    manifest = SimpleNamespace(agents=agents, project_config=NO_PROJECT_CONFIG)
    side = Side(name="mine", label="mine", manifest=manifest, runner=None, node_kinds={"triage": "agent"})  # type: ignore[arg-type]
    bench = Benchmark(name="b", workflow="wf", cases=[{"name": "a"}])
    token = _active_profile.set(ProfileTarget(model_id="openai:gpt-x", temperature=0.3))
    try:
        setup = run_metadata(bench, [side], runs=1, threads=1, judge_model=None, state=None, baseline=None)
    finally:
        _active_profile.reset(token)
    assert setup["judge_model"] == "openai:gpt-x"
    assert setup["sides"]["candidate"]["agents"]["triage"] == {
        "model_id": "openai:gpt-x",
        "temperature": 0.3,
        "reasoning_effort": None,
    }


def test_run_setup_records_the_settings_the_model_is_built_with() -> None:
    from abt.bench.execute import Side
    from abt.bench.results import run_metadata
    from abt.profiles._context import _active_profile
    from abt.profiles.models import ProfileTarget

    project = SimpleNamespace(for_agent=lambda _name: SimpleNamespace(model_kwargs={"reasoning_effort": "high"}))
    agents = {
        "triage": SimpleNamespace(model_id=None, temperature=None, model_kwargs=None),
        "refund": SimpleNamespace(model_id=None, temperature=0.9, model_kwargs={"reasoning_effort": "low"}),
    }
    kinds = {"triage": "agent", "refund": "agent"}
    side = Side(
        name="m",
        label="m",
        manifest=SimpleNamespace(agents=agents, project_config=project),
        runner=None,
        node_kinds=kinds,
    )  # type: ignore[arg-type]
    bench = Benchmark(name="b", workflow="wf", cases=[{"name": "a"}])
    token = _active_profile.set(ProfileTarget(model_id="openai:gpt-x", temperature=0.3))
    try:
        setup = run_metadata(bench, [side], runs=1, threads=1, judge_model=None, state=None, baseline=None)
    finally:
        _active_profile.reset(token)
    triage, refund = (setup["sides"]["candidate"]["agents"][n] for n in ("triage", "refund"))
    assert (triage["reasoning_effort"], triage["temperature"]) == ("high", 0.3)  # project kwargs, profile temperature
    assert (refund["reasoning_effort"], refund["temperature"]) == ("low", 0.9)  # the agent's own settings win


def test_the_benchmark_hash_covers_the_cases_only() -> None:
    from abt.bench.execute import Side
    from abt.bench.results import run_metadata

    side = Side(name="m", label="m", manifest=None, runner=None)  # type: ignore[arg-type]

    def digest(**kw: object) -> str:
        bench = Benchmark(name="b", workflow="wf", cases=[{"name": "a", "prompt": "x"}], **kw)  # type: ignore[arg-type]
        return run_metadata(bench, [side], runs=1, threads=1, judge_model=None, state=None, baseline=None)["benchmark"][
            "sha256"
        ]

    assert digest() == digest(stub_tools={"push": None})


def test_a_retried_run_is_timed_from_its_first_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import execute
    from abt.bench.execute import Side, execute_case

    calls = []

    class Runner:
        async def ainvoke(self, argv: list[str], **_kwargs: object) -> SimpleNamespace:
            calls.append(time.time())
            return SimpleNamespace(result=None, exception=RuntimeError("ThrottlingException: slow down"))

    real_sleep = asyncio.sleep

    async def fake_sleep(_seconds: float) -> None:
        await real_sleep(0.05)

    monkeypatch.setattr(execute.asyncio, "sleep", fake_sleep)
    side = Side(name="m", label="m", manifest=None, runner=Runner())  # type: ignore[arg-type]
    bench = Benchmark(name="b", workflow="w", cases=[Case(name="a")])
    record = asyncio.run(execute_case(side, bench, bench.cases[0]))
    assert len(calls) > 1 and record.started_at <= calls[0] + 0.01
    assert record.elapsed >= 0.1  # three attempts, two waits of 0.05s: the earlier attempts and the waits count


def test_a_run_records_when_it_started() -> None:
    import time

    from abt.bench.execute import Side, execute_case

    class Runner:
        async def ainvoke(self, argv: list[str], **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(result=None, exception=RuntimeError("stop"))

    bench = Benchmark(name="b", workflow="w", cases=[Case(name="a")])
    side = Side(name="main", label="main", manifest=None, runner=Runner())  # type: ignore[arg-type]
    before = time.time()
    record = asyncio.run(execute_case(side, bench, bench.cases[0]))
    assert before <= record.started_at <= time.time()


# --- review fixes --------------------------------------------------------------------------------


def test_node_keeps_its_own_tool_when_upstream_used_it_too() -> None:
    from abt.core.components.workspace_phase import attach_dep_chain_context

    upstream = RunResult(ok=True, agent_name="router", tools_used=("search",))
    node = attach_dep_chain_context(
        RunResult(ok=True, tools_used=("search", "lookup")), dep_results=(upstream,), agent_name="manager"
    )
    record = record_from_result(node, node_kinds={"router": "agent", "manager": "agent"}, elapsed=0)
    assert record.nodes["manager"].tools == frozenset({"search", "lookup"})
    assert record.nodes["router"].tools == frozenset({"search"})


def test_exposure_names_cannot_escape_the_results_dir() -> None:
    assert "/" not in loader.slug("../../etc/passwd") and ".." not in loader.slug("../x")


def test_stub_list_can_mix_names_and_responses() -> None:
    bench = _bench(
        "workflow: p\nstub_tools:\n  - push\n  - jira_create_issue: Created OPS-1\n"
        "  - jira_search:\n      - when: {jql: a}\n        returns: found\ncases: []\n"
    )
    assert bench.stub_tools["push"] == []
    assert bench.stub_tools["jira_create_issue"][0].returns == "Created OPS-1"
    assert bench.stub_tools["jira_search"][0].when == {"jql": "a"}


def test_select_is_by_benchmark_name_only() -> None:
    bench = _bench().model_copy(update={"name": "refunds"})
    assert loader.select_benchmarks({"refunds": bench}, "refunds") == [bench]
    with pytest.raises(AbtError, match="no benchmark matches 'support_ticket'"):
        loader.select_benchmarks({"refunds": bench}, "support_ticket")  # the workflow name doesn't select


def test_name_keeps_one_case_across_benchmarks() -> None:
    a = Benchmark(name="a", workflow="p", cases=[Case(name="late_refund"), Case(name="site_down")])
    b = Benchmark(name="b", workflow="p", cases=[Case(name="other")])
    [only] = loader.select_benchmarks({"a": a, "b": b}, None, "site_down")
    assert (only.name, [c.name for c in only.cases]) == ("a", ["site_down"])
    with pytest.raises(AbtError, match="no case is named 'nope'. Known cases: late_refund, site_down"):
        loader.select_benchmarks({"a": a, "b": b}, "a", "nope")


def test_case_names_cannot_contain_spaces() -> None:
    with pytest.raises(ValidationError, match="must not contain spaces, e.g. 'late_refund'"):
        Case(name="late refund")


def test_builtin_agent_tools_cannot_be_stubbed() -> None:
    with pytest.raises(ValidationError, match="can't stub task, write_file"):
        _bench("workflow: p\nstub_tools: [write_file, task, push]\ncases: []\n")


def test_a_stub_that_matched_no_tool_stops_the_benchmark() -> None:
    from abt.bench.run import _check_stubs

    bench = _bench("workflow: p\nstub_tools: [push, pusj]\ncases: []\n").model_copy(update={"name": "b"})
    with pytest.raises(AbtError, match="stub_tools pusj matched no tool"):
        _check_stubs(bench, RunRecord(ok=True, stubs_installed=frozenset({"push"})))
    _check_stubs(bench, RunRecord(ok=False))  # a failed run proves nothing


def test_stubs_report_what_they_installed() -> None:
    from langchain_core.tools import tool

    from abt.contracts.bench import current_installed_stubs
    from abt.runtime.tool_stubs import apply_tool_stubs

    @tool
    def push(ref: str) -> str:
        """Push."""
        return "pushed"

    installed: set[str] = set()
    tokens = current_stubbed_tools.set({"push": (), "pusj": ()}), current_installed_stubs.set(installed)
    try:
        apply_tool_stubs([push])
    finally:
        current_installed_stubs.reset(tokens[1])
        current_stubbed_tools.reset(tokens[0])
    assert installed == {"push"}


# --- compile-time validation ---------------------------------------------------------------------


def test_errors_name_the_case_and_key(tmp_path) -> None:
    (tmp_path / "b.yaml").write_text(
        "workflow: p\ncases:\n  - name: late_refund\n    agents: {triage: {say: [x]}}\n", encoding="utf-8"
    )
    with pytest.raises(AbtError) as err:
        loader.load_benchmark(tmp_path / "b.yaml")
    assert "case 'late_refund' › agents › triage › say: unknown key" in str(err.value)
    assert "string" not in str(err.value)  # no noise from the `cases: <file>` alternative


def test_compile_checks_and_stores_every_benchmark(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "benchmarks"
    folder.mkdir()
    (folder / "broken.yaml").write_text("workflow: support_ticket\ncases:\n  - name: a\n    agents: {nope: {}}\n")
    manifest = _manifest_with({"ticket": "source", "triage": "agent"}, monkeypatch)
    with pytest.raises(AbtError, match="has no agent 'nope'"):
        loader.collect_project_benchmarks(tmp_path, manifest)
    (folder / "broken.yaml").write_text(
        "workflow: support_ticket\ncases:\n  - {name: a, sources: {ticket: hi}, agents: {triage: }}\n"
    )
    stored = loader.collect_project_benchmarks(tmp_path, manifest)
    assert list(stored) == ["broken"] and stored["broken"].cases[0].name == "a"


def test_benchmarks_survive_a_manifest_round_trip() -> None:
    from abt.artifacts.models import WritableManifest

    field = WritableManifest.model_fields["benchmarks"]
    bench = _bench().model_copy(update={"name": "support_ticket"})
    dumped = bench.model_dump(mode="json")
    assert dumped["name"] == "support_ticket"
    assert type(bench).model_validate(dumped) == bench
    assert field.annotation == dict[str, Benchmark]


def test_benchmark_edits_invalidate_the_compile_cache(tmp_path) -> None:
    from abt.artifacts.partial_parse import _walk_fingerprint_files

    (tmp_path / "abt.yaml").write_text("profile: x\n")
    (tmp_path / "benchmarks").mkdir()
    (tmp_path / "benchmarks" / "b.yaml").write_text("workflow: p\ncases: []\n")
    assert tmp_path / "benchmarks" / "b.yaml" in {p.absolute() for p in _walk_fingerprint_files(tmp_path)}


def test_benchmarks_share_one_pool_but_sides_never_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    active: list[str] = []
    peak, mixed = 0, False

    async def fake_execute(side, bench, case):
        nonlocal peak, mixed
        active.append(side.name)
        peak = max(peak, len(active))
        mixed = mixed or len(set(active)) > 1  # each run repoints ABT_PROJECT_ROOT at its own side
        await asyncio.sleep(0.01)
        active.remove(side.name)
        return RunRecord(ok=True, tokens=100, path=(side.name,))

    async def fake_grade(record, case, judge, **_):
        return []

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    benches = [Benchmark(name=n, workflow="p", cases=[{"name": f"c{i}"} for i in range(4)]) for n in ("one", "two")]
    sides = [Side(name=n, label=n, manifest=None, runner=None) for n in ("main", "your changes")]  # type: ignore[arg-type]
    plan = [(b, sides) for b in benches]
    judge = bench_run.Judge(model_id=None, temperature=0.0)

    def go(limit: int) -> list[list[SideResult]]:
        nonlocal peak
        peak = 0
        return asyncio.run(bench_run._run_all(plan, 1, judge, bench_run._Progress(None), asyncio.Semaphore(limit)))

    results = go(16)
    assert not mixed
    # Per side: all 8 runs of both benchmarks at once (no stub_tools, so no lone first run).
    assert peak == 8
    assert [[s.name for s in r] for r in results] == [["main", "your changes"]] * 2
    assert results[1][1].cases["c3"].records[0].path == ("your changes",)
    go(3)
    assert peak == 3  # never more than the pool


def test_a_failure_cancels_the_other_runs_and_is_raised_as_is() -> None:
    from abt.bench.run import _all

    cancelled = []

    async def slow():
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def boom():
        raise AbtError("stub typo", code="E_BENCH_INVALID")

    with pytest.raises(AbtError, match="stub typo"):
        asyncio.run(_all([slow(), boom()]))
    assert cancelled == [True]


def test_benchmarks_that_slug_alike_get_their_own_results_folder(tmp_path) -> None:
    from abt.bench.run import _fresh_dir

    first, second = _fresh_dir(tmp_path, "20260924T010203-foo-bar"), _fresh_dir(tmp_path, "20260924T010203-foo-bar")
    assert first.name == "20260924T010203-foo-bar" and second.name == "20260924T010203-foo-bar-2"


def test_with_stub_tools_a_typo_stops_after_one_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    calls = []

    async def fake_execute(side, bench, case):
        calls.append(case.name)
        return RunRecord(ok=True, stubs_installed=frozenset())  # the stub name matched no tool

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    bench = Benchmark(name="b", workflow="p", stub_tools=["pusj"], cases=[{"name": f"c{i}"} for i in range(4)])
    side = Side(name="your changes", label="x", manifest=None, runner=None)  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    with pytest.raises(AbtError, match="pusj"):
        asyncio.run(bench_run._run_all([(bench, [side])], 1, judge, bench_run._Progress(None), asyncio.Semaphore(8)))
    assert calls == ["c0"]


class _FakeView:
    """Stands in for SpanProgressView: keeps each row's right-hand text."""

    def __init__(self):
        self.rows: dict[str, str] = {}
        self.closed_open_as = None

    def begin(self, key, label, *, right):
        self.rows[key] = right

    def update_right(self, key, right):
        self.rows[key] = right

    def end(self, key, *, right):
        self.rows[key] = "✓ " + right

    def elapsed(self, key):
        return 83.0

    def stop(self, *, close_open_as=None):
        self.closed_open_as = close_open_as


def test_progress_rows_show_x_of_y_failures_and_time() -> None:
    from abt.bench.run import _Progress

    view = _FakeView()
    progress = _Progress(view)  # type: ignore[arg-type]

    async def go():
        async with progress.step("compile your changes"):
            pass
        async with progress.runs("run main", 4):
            progress.started()
            progress.started()
            progress.finished(failed=True)
            assert "1/4" in view.rows["run main"] and "1 failed" in view.rows["run main"]
            assert "1 running" in view.rows["run main"] and "1m23s" in view.rows["run main"]
            progress.finished(failed=False)
            progress.done = 4  # the rest, for the final row
        progress.stop()

    asyncio.run(go())
    assert view.rows["compile your changes"] == "✓ 1m23s"
    assert view.rows["run main"].startswith("✓ 4/4") and "running" not in view.rows["run main"]


def test_a_step_that_fails_is_closed_as_stopped() -> None:
    from abt.bench.run import _Progress

    view = _FakeView()
    progress = _Progress(view)  # type: ignore[arg-type]

    async def go():
        async with progress.step("compile main"):
            raise AbtError("compile failed", code="E_BENCH_COMPILE")

    with pytest.raises(AbtError):
        asyncio.run(go())
    assert not view.rows["compile main"].startswith("✓")
    progress.stop()
    progress.stop()  # safe to call twice (the error path and the normal path both stop)
    assert view.closed_open_as == "stopped"


def test_provider_errors_are_not_counted_as_failed_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side
    from abt.evaluation.checks import CheckResult

    async def fake_execute(side, bench, case):
        return RunRecord(ok=False, infra_error=case.name == "rate_limited")

    async def fake_grade(record, case, judge, **_):
        return [CheckResult(label="x", passed=False)]

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    bench = Benchmark(name="b", workflow="p", cases=[{"name": "rate_limited"}, {"name": "wrong_answer"}])
    side = Side(name="your changes", label="x", manifest=None, runner=None)  # type: ignore[arg-type]
    view = _FakeView()
    progress = bench_run._Progress(view)  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    asyncio.run(bench_run._run_all([(bench, [side])], 1, judge, progress, asyncio.Semaphore(4)))
    assert progress.failed == 1
    assert "2/2" in view.rows["run your changes"] and "1 failed" in view.rows["run your changes"]


def test_bench_runs_in_project_without_profiles_yaml(tmp_path, monkeypatch) -> None:
    # Profiles are optional for compile; bench must not crash when there is no profiles.yaml.
    from abt.bench import run as bench_run

    monkeypatch.setenv("ABT_PROJECT_ROOT", "")

    async def fake_compile(name, label, root, opts):
        return SimpleNamespace(manifest=SimpleNamespace(benchmarks={}))

    monkeypatch.setattr(bench_run, "_compile_side", fake_compile)
    opts = bench_run.BenchOptions(project_root=tmp_path, export=str(tmp_path / "cases.jsonl"))
    assert asyncio.run(bench_run.run_bench(opts)) == 0


def test_bench_rejects_malformed_profiles_yaml(tmp_path, monkeypatch) -> None:
    from abt.bench import run as bench_run
    from abt.exceptions import ProfileError

    monkeypatch.setenv("ABT_PROJECT_ROOT", "")
    (tmp_path / "profiles.yaml").write_text("- not\n- a mapping\n", encoding="utf-8")
    opts = bench_run.BenchOptions(project_root=tmp_path)
    with pytest.raises(ProfileError) as exc:
        asyncio.run(bench_run.run_bench(opts))
    assert exc.value.code == "E_PROFILES_TOP_LEVEL"


def test_bench_rejects_missing_explicit_profiles_dir(tmp_path, monkeypatch) -> None:
    from abt.bench import run as bench_run
    from abt.exceptions import ProfileError

    monkeypatch.setenv("ABT_PROJECT_ROOT", "")
    opts = bench_run.BenchOptions(project_root=tmp_path, profiles_dir=str(tmp_path / "nowhere"))
    with pytest.raises(ProfileError) as exc:
        asyncio.run(bench_run.run_bench(opts))
    assert exc.value.code == "E_PROFILES_DIR_MISSING"


def test_sign_flip_mid_p_matches_brute_force_and_ignores_nan() -> None:
    import itertools

    from abt.bench.stats import sign_flip_mid_p

    for diffs in ([1, 1, 1, 1, 1, -0.2], [1 / 3, 1 / 3, -1 / 3, 0.2, 0.2], [0.5, -0.25, 0.25, 1, 1, 1, -1]):
        outcomes = [
            abs(sum(s * d for s, d in zip(signs, diffs, strict=True)))
            for signs in itertools.product((1, -1), repeat=len(diffs))
        ]
        observed = abs(sum(diffs))
        beyond = sum(o > observed + 1e-9 for o in outcomes)
        ties = sum(abs(o - observed) <= 1e-9 for o in outcomes)
        assert sign_flip_mid_p(diffs) == pytest.approx((beyond + ties / 2) / len(outcomes), abs=1e-12)
    assert sign_flip_mid_p([1, 1, 1, 1, 1, float("nan")]) == sign_flip_mid_p([1, 1, 1, 1, 1])


def test_flips_hint_does_not_rule_out_a_win_with_small_opposing_moves() -> None:
    # Four cases up by a full run, two down by a fifth: enough cases moved that the count is not what holds the result back.
    base = _rated_side("main", 5, dict.fromkeys("abcd", 0) | {"e": 5, "f": 5})
    cand = _rated_side("your changes", 5, dict.fromkeys("abcd", 5) | {"e": 4, "f": 4})
    text = render_text(BenchSummary("h", "h", 5, "", candidate=cand, baseline=base), results_dir="x")
    assert "too few" not in text and "to be sure about quality" not in text


def test_table_average_covers_the_cases_both_sides_finished() -> None:
    base = _rated_side("main", 2, {"a": 2})
    base.cases["b"] = CaseRuns(records=[RunRecord(ok=False, infra_error=True, path=())] * 2, checks=[[], []])
    cand = _rated_side("your changes", 2, {"a": 1, "b": 2})
    text = render_text(BenchSummary("h", "h", 2, "", candidate=cand, baseline=base), results_dir="x")
    table = [line for line in text.splitlines() if line.strip().startswith(("main", "your changes"))]
    assert "100%" in table[0] and "50%" in table[1]  # both over case "a": "b" never finished on main
    assert "from 100% to 50%" in text


def test_case_whose_rate_rose_is_not_also_listed_as_still_failing() -> None:
    base = _rated_side("main", 3, {"a": 0})
    cand = _rated_side("your changes", 3, {"a": 1})
    text = render_text(BenchSummary("h", "h", 3, "", candidate=cand, baseline=base), results_dir="x")
    assert "pass rate rose" in text and "still failing" not in text


def test_sign_flip_mid_p_handles_a_thousand_changed_cases() -> None:
    from abt.bench.stats import sign_flip_mid_p

    assert sign_flip_mid_p([1.0] * 1100) == pytest.approx(0.0, abs=1e-12)
    assert sign_flip_mid_p([1.0] * 550 + [-1.0] * 550) == 1.0


def test_headline_without_baseline_skips_the_pass_rate_when_no_run_finished() -> None:
    cand = SideResult(
        name="your changes",
        ref="x",
        cases={"a": CaseRuns(records=[RunRecord(ok=False, infra_error=True, path=())] * 2, checks=[[], []])},
    )
    text = render_text(BenchSummary("h", "h", 2, "", candidate=cand, baseline=None), results_dir="x")
    assert "0% pass rate" not in text.splitlines()[0]


def test_case_count_hint_warns_that_opposing_moves_raise_the_bar() -> None:
    steady = dict.fromkeys("efghij", 5)
    base = _rated_side("main", 5, dict.fromkeys("abc", 5) | {"d": 4} | steady)
    cand = _rated_side("your changes", 5, dict.fromkeys("abc", 3) | {"d": 5} | steady)
    text = render_text(BenchSummary("h", "h", 5, "", candidate=cand, baseline=base), results_dir="x")
    assert "(more if some move the other way)" in text


def test_run_record_keeps_its_positional_order() -> None:
    record = RunRecord(True, "", False, {}, ("a",), 10, 2.5)
    assert (record.tokens, record.elapsed, record.input_tokens, record.output_tokens) == (10, 2.5, 0, 0)
    with pytest.raises(TypeError):
        RunRecord(True, "", False, {}, ("a",), 10, 2.5, frozenset(), 7, 3)


def test_phases_merge_rounds_where_a_side_ends_one_and_starts_the_next() -> None:
    from abt.bench.run import _phases

    assert _phases(2, 1) == [(0, [0]), (1, [0])]
    assert _phases(2, 3) == [(0, [0]), (1, [0, 1]), (0, [1, 2]), (1, [2])]
    assert _phases(1, 4) == [(0, [0, 1, 2, 3])]
    for runs in range(1, 8):  # each side still runs every repetition exactly once, and the order alternates
        done = {0: [], 1: []}
        for side, reps in _phases(2, runs):
            done[side] += reps
        assert done[0] == done[1] == list(range(runs))


def test_stub_check_still_runs_before_the_other_rounds_without_a_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    events: list[str] = []

    async def fake_execute(side, bench, case):
        events.append("run")
        return RunRecord(ok=True, stubs_installed=frozenset({"t"}))

    async def fake_grade(record, case, judge, **_):
        return []

    def fake_check(bench, record):
        events.append("check")

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    monkeypatch.setattr(bench_run, "_check_stubs", fake_check)
    bench = Benchmark(name="b", workflow="p", cases=[{"name": "c0"}], stub_tools={"t": "x"})
    side = Side(name="mine", label="mine", manifest=None, runner=None)  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    asyncio.run(bench_run._run_all([(bench, [side])], 3, judge, bench_run._Progress(None), asyncio.Semaphore(8)))
    assert events[:2] == ["run", "check"] and events.count("run") == 3


def test_a_stubbed_benchmark_does_not_hold_back_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side

    release = asyncio.Event()
    events: list[str] = []

    async def fake_execute(side, bench, case):
        events.append(f"{bench.name}:{case.name}")
        if bench.name == "stubbed":
            await release.wait()  # repetition 0 of the stubbed benchmark stays open
        elif events.count("plain:c0") == 2:
            release.set()
        return RunRecord(ok=True, stubs_installed=frozenset({"t"}))

    async def fake_grade(record, case, judge, **_):
        return []

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    monkeypatch.setattr(bench_run, "_check_stubs", lambda bench, record: None)
    cases = [{"name": "c0"}]
    stubbed = Benchmark(name="stubbed", workflow="p", cases=cases, stub_tools={"t": "x"})
    plain = Benchmark(name="plain", workflow="p", cases=cases)
    side = Side(name="mine", label="mine", manifest=None, runner=None)  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    plan = [(stubbed, [side]), (plain, [side])]
    asyncio.run(
        asyncio.wait_for(bench_run._run_all(plan, 2, judge, bench_run._Progress(None), asyncio.Semaphore(8)), 5)
    )
    assert events.count("plain:c0") == 2 and events.count("stubbed:c0") == 2


def test_wording_change_leaves_verdicts_and_exit_codes_alone() -> None:
    from abt.bench.run import BenchOptions, _gate_exit_code

    worse, same = _summary("w", [True] * 5, [False] * 5), _summary("s", [True] * 5, [True] * 5)
    assert (worse.quality().verdict, same.quality().verdict) == ("worse", "about the same")
    assert (worse.regressed(), same.regressed()) == (True, False)
    regression = BenchOptions(project_root=Path("."), fail_on_regression=True)
    assert (_gate_exit_code([worse], regression), _gate_exit_code([same], regression)) == (1, 0)
    drop = BenchOptions(project_root=Path("."), fail_on_quality_drop=10)
    assert _gate_exit_code([_summary("big", [True] * 40, [True] * 40)], drop) == 0
    assert _gate_exit_code([same], drop) == 1


def _apply_stubs(stubbed, tools):
    from abt.contracts.bench import current_installed_stubs
    from abt.runtime.tool_stubs import apply_tool_stubs

    installed: set[str] = set()
    stubbed_token = current_stubbed_tools.set(stubbed)
    installed_token = current_installed_stubs.set(installed)
    try:
        return apply_tool_stubs(tools), installed
    finally:
        current_installed_stubs.reset(installed_token)
        current_stubbed_tools.reset(stubbed_token)


def _named_tools(*names: str):
    from langchain_core.tools import StructuredTool

    return [StructuredTool.from_function(lambda: "live", name=n, description=n) for n in names]


def test_stub_key_matches_camel_case_spec_and_leaves_other_tools_live() -> None:
    tools = _named_tools("get_alerts", "update_alert")
    out, installed = _apply_stubs({"server__updateAlert": ()}, tools)
    assert out[0] is tools[0] and out[1] is not tools[1]
    assert installed == {"server__updateAlert"}


def test_stub_response_follows_the_key_that_resolved() -> None:
    (stub,), _ = _apply_stubs({"server__getAlerts": (({}, "canned"),)}, _named_tools("get_alerts"))
    assert asyncio.run(stub.ainvoke({})) == "canned"


def test_stub_key_matching_no_tool_is_not_installed() -> None:
    tools = _named_tools("get_alerts")
    out, installed = _apply_stubs({"server__nope": ()}, tools)
    assert out == tools and installed == set()


def test_two_stub_keys_for_one_tool_are_rejected() -> None:
    with pytest.raises(AbtError, match="both stub tool 'update_alert'") as exc:
        _apply_stubs(
            {"update_alert": (({}, "a"),), "montecarlo__updateAlert": (({}, "b"),)}, _named_tools("update_alert")
        )
    assert exc.value.code == "E_BENCH_INVALID"


def test_running_row_names_slow_nodes_per_case(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run

    clock = [1000.0]
    monkeypatch.setattr(bench_run.time, "monotonic", lambda: clock[0])
    view = _FakeView()
    progress = bench_run._Progress(view)  # type: ignore[arg-type]

    async def go():
        async with progress.runs("run main", 4):
            for _ in range(3):
                progress.started()
            progress.node(0, "late_refund", "triage", True)
            clock[0] += 1
            progress.node(1, "outage", "refund", True)
            clock[0] += 1
            progress.node(2, "[odd]", "a", True)
            progress.finished(failed=False)  # redraws the row
            assert "(" not in view.rows["run main"]  # nodes under 3s add nothing
            clock[0] += 72
            progress.finished(failed=False)
            row = view.rows["run main"]
            # oldest first, two shown; a bracketed name is escaped so Rich doesn't read it as markup
            assert "(late_refund: triage 1m14s, outage: refund 1m13s, +1 more)" in row
            progress.node(0, "late_refund", "triage", False)
            progress.node(1, "outage", "refund", False)
            progress.forget(2)  # a cancelled run never reports its nodes ending
            progress.finished(failed=False)
            assert "(" not in view.rows["run main"]
        progress.stop()

    asyncio.run(go())


def test_running_row_is_silent_without_a_live_view() -> None:
    from abt.bench.run import _Progress

    progress = _Progress(None)
    progress.node(0, "c", "triage", True)
    assert progress._nodes == {}


def test_each_run_reports_its_nodes_under_its_case_name(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run
    from abt.bench.execute import Side
    from abt.contracts.bench import current_node_observer

    seen: list[tuple[int, str, str, bool]] = []

    class Spy(bench_run._Progress):
        def node(self, run, case, node, running):
            seen.append((run, case, node, running))

    async def fake_execute(side, bench, case):
        current_node_observer.get()("triage", True)  # what the quiet dispatch sink does
        current_node_observer.get()("triage", False)
        return RunRecord(ok=True)

    async def fake_grade(record, case, judge, **_):
        return []

    monkeypatch.setattr(bench_run, "execute_case", fake_execute)
    monkeypatch.setattr(bench_run, "grade_run", fake_grade)
    bench = Benchmark(name="b", workflow="p", cases=[{"name": "a"}, {"name": "b"}])
    side = Side(name="main", label="main", manifest=None, runner=None)  # type: ignore[arg-type]
    judge = bench_run.Judge(model_id=None, temperature=0.0)
    asyncio.run(bench_run._run_all([(bench, [side])], 1, judge, Spy(None), asyncio.Semaphore(2)))
    assert sorted((case, node, running) for _, case, node, running in seen) == [
        ("a", "triage", False),
        ("a", "triage", True),
        ("b", "triage", False),
        ("b", "triage", True),
    ]
    assert len({run for run, *_ in seen}) == 2  # two cases, two distinct run keys
    assert current_node_observer.get() is None  # unbound once the run ends


def test_a_node_running_twice_at_once_stays_listed_until_both_end(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.bench import run as bench_run

    clock = [0.0]
    monkeypatch.setattr(bench_run.time, "monotonic", lambda: clock[0])
    progress = bench_run._Progress(_FakeView())  # type: ignore[arg-type]
    progress.node(0, "c", "fan", True)
    clock[0] += 5
    progress.node(0, "c", "fan", True)
    progress.node(0, "c", "fan", False)
    clock[0] += 5
    assert progress._where() == " (c: fan 5s)"  # one execution is still running, so the node stays listed
    progress.node(0, "c", "fan", False)
    assert progress._where() == "" and progress._nodes == {}
