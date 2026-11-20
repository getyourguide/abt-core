"""Unit tests for the workflow executor's topology walk.

Every test drives :func:`~abt.core.orchestrator.workflow_executor.execute_workflow` with a fake
``run_in_workspace``/``get_config`` pair, so what is under test is purely the activation model:
join synchronization, dead-edge propagation, cycle re-entry, the ``max_iterations`` boundary,
and ``END`` as a per-path (never global) sink. Assertions are on exact node-visit counts and
exact predecessor sets — "it didn't crash" is not a passing condition here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from abt.contracts.types import RunResult
from abt.core.components.workspace_phase import attach_dep_chain_context
from abt.core.orchestrator.workflow_executor import (
    WorkflowExecutionError,
    classify_workflow_edges,
    downstream_agent_nodes,
    execute_workflow,
    workflow_node_names,
)
from abt.infra.llm.image_support import ImageAttachment
from abt.output.sink import NullRunOutputSink
from abt.workflows import WorkflowResource
from abt.workflows.desugar import desugar_steps, parse_edges


def _upstreams(context: str | None) -> list[str]:
    """The ``<upstream_agent name="...">`` blocks present in one node's thread context."""
    return re.findall(r'<upstream_agent name="([^"]+)">', context or "")


def _workflow(name: str, raw_edges: list[Any], *, max_iterations: int | None = None) -> WorkflowResource:
    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(parse_edges(raw_edges, workflow_name=name)),
        max_iterations=max_iterations,
        source_path="workflows/flow.yaml",
    )


def _steps_workflow(name: str, steps: list[str]) -> WorkflowResource:
    return WorkflowResource(
        unique_id=f"workflow.test.{name}",
        name=name,
        edges=tuple(desugar_steps(steps, workflow_name=name)),
        source_path="workflows/flow.yaml",
    )


@dataclass(slots=True)
class _FakeConfig:
    """Stand-in for the compiled ``AgentConfig`` — the fake runner only reads ``name``/``tags``."""

    name: str
    tags: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _Recorder:
    """Fake ``run_in_workspace``: records each node execution, returns canned structured output.

    ``structured`` maps a node name to either a single dict (same every execution) or a list of
    dicts consumed one per execution — the latter is how a loop node is made to change its mind.
    """

    structured: dict[str, Any] = field(default_factory=dict)
    fail: set[str] = field(default_factory=set)
    paused: set[str] = field(default_factory=set)
    #: Pause a node only on its Nth execution (1-based) — a gate hit mid-loop.
    pause_on: dict[str, int] = field(default_factory=dict)
    calls: list[tuple[str, str | None]] = field(default_factory=list)
    prompts: list[tuple[str, str]] = field(default_factory=list)
    own_tags: dict[str, list[str]] = field(default_factory=dict)
    configs: list[Any] = field(default_factory=list)
    extra_dep_results: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    images_seen: list[tuple[str, Any]] = field(default_factory=list)

    @property
    def order(self) -> list[str]:
        return [name for name, _ in self.calls]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for name in self.order:
            out[name] = out.get(name, 0) + 1
        return out

    def contexts(self, node: str) -> list[str | None]:
        return [ctx for name, ctx in self.calls if name == node]

    def prompts_for(self, node: str) -> list[str]:
        return [p for name, p in self.prompts if name == node]

    def extra_dep_names_for(self, node: str) -> list[str]:
        for name, deps in self.extra_dep_results:
            if name == node:
                return [d.agent_name for d in deps]
        raise AssertionError(f"{node!r} never ran")

    def images_for(self, node: str) -> Any:
        for name, images in self.images_seen:
            if name == node:
                return images
        raise AssertionError(f"{node!r} never ran")

    async def get_config(self, name: str) -> Any:
        return _FakeConfig(name=name, tags=list(self.own_tags.get(name, [])))

    async def run(self, config: Any, prompt: str, **kwargs: Any) -> RunResult:
        self.configs.append(config)
        name = config.name
        self.calls.append((name, kwargs.get("thread_context")))
        self.prompts.append((name, prompt))
        self.extra_dep_results.append((name, kwargs.get("extra_dep_results", ())))
        self.images_seen.append((name, kwargs.get("images")))
        if name in self.fail:
            return RunResult(ok=False, error=f"{name} blew up", agent_name=name)
        if name in self.paused or self.pause_on.get(name) == self.counts()[name]:
            # Matches the real pause-before-any-text shape (head_execution.py): ok=False,
            # warning="paused_for_approval" — the workflow walk must check .warning before
            # .ok, not treat this as a hard failure.
            return RunResult(ok=False, text="", warning="paused_for_approval", agent_name=name)
        raw = self.structured.get(name)
        if isinstance(raw, list):
            index = min(self.counts()[name] - 1, len(raw) - 1)
            structured = raw[index]
        else:
            structured = raw
        return RunResult(ok=True, text=f"{name} output", structured=structured, agent_name=name)


async def _run(workflow: WorkflowResource, rec: _Recorder, tmp_path: Path, prompt: str = "go") -> RunResult:
    return await execute_workflow(
        workflow,
        prompt,
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
    )


# --------------------------------------------------------------------------- #
# Graph shape
# --------------------------------------------------------------------------- #


def test_workflow_node_names_is_declaration_order_without_sentinels() -> None:
    workflow = _workflow(
        "p",
        [
            ["START", "triage"],
            {"from": "triage", "when": "{{ output.route }}", "cases": {"refund": "refund"}, "default": "escalate"},
            ["refund", "close"],
            ["escalate", "close"],
            ["close", "END"],
        ],
    )
    assert workflow_node_names(workflow) == ("triage", "refund", "escalate", "close")


# --------------------------------------------------------------------------- #
# Rule 1/3: linear order and per-node context
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_linear_steps_run_in_order_each_node_once(tmp_path: Path) -> None:
    rec = _Recorder()
    result = await _run(_steps_workflow("linear", ["a", "b", "c"]), rec, tmp_path)
    assert rec.order == ["a", "b", "c"]
    assert rec.counts() == {"a": 1, "b": 1, "c": 1}
    assert result.ok
    assert result.text == "c output"
    assert "Workflow 'linear' nodes: a×1, b×1, c×1" in result.footnote


class _SpanRecorder(NullRunOutputSink):
    def __init__(self) -> None:
        self.begun: list[tuple[str, int, int]] = []

    def begin_agent_span(self, name: str, index: int, total: int) -> None:
        self.begun.append((name, index, total))


@pytest.mark.asyncio
async def test_progress_spans_number_nodes_by_position_in_the_graph(tmp_path: Path) -> None:
    rec, spans = _Recorder(), _SpanRecorder()
    await execute_workflow(
        _steps_workflow("linear", ["a", "b", "c"]),
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        progress_sink=spans,
    )
    assert spans.begun == [("a", 1, 3), ("b", 2, 3), ("c", 3, 3)]


@pytest.mark.asyncio
async def test_progress_spans_keep_the_graph_position_when_a_loop_re_runs_a_node(tmp_path: Path) -> None:
    rec, spans = _Recorder(structured={"join": [{"done": False}, {"done": True}]}), _SpanRecorder()
    await execute_workflow(
        _cycle_workflow(5),
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        progress_sink=spans,
    )
    plan_positions = {index for name, index, _ in spans.begun if name == "plan"}
    assert plan_positions == {1}
    assert len([1 for name, _, _ in spans.begun if name == "plan"]) == 2


@pytest.mark.asyncio
async def test_node_sees_only_its_immediate_predecessor_output(tmp_path: Path) -> None:
    rec = _Recorder()
    await _run(_steps_workflow("linear", ["a", "b", "c"]), rec, tmp_path)
    ctx_b = rec.contexts("b")[0] or ""
    ctx_c = rec.contexts("c")[0] or ""
    assert '<upstream_agent name="a">' in ctx_b
    assert '<upstream_agent name="b">' in ctx_c
    # c sees b only, never a as well.
    assert '<upstream_agent name="a">' not in ctx_c


@pytest.mark.asyncio
async def test_downstream_node_without_own_turn_does_not_inherit_entry_prompt(tmp_path: Path) -> None:
    """A node with predecessors that declares no ``prompts:``/``sources:`` of its own must not
    repeat the workflow's entry prompt as a fabricated second turn — its predecessor's output is
    the task, and ``build_messages`` only promotes it that way when the node's own prompt is
    empty (see ``workflow_phase._entry_prompt`` / ``prompt_builder.build_messages``).
    """
    rec = _Recorder()
    await _run(_steps_workflow("linear", ["a", "b"]), rec, tmp_path, prompt="investigate the outage")
    assert rec.prompts_for("a") == ["investigate the outage"]
    assert rec.prompts_for("b") == [""]


# --------------------------------------------------------------------------- #
# Rules 2/3/4: branch fan-in — the worked example
# --------------------------------------------------------------------------- #


def _branch_fan_in() -> WorkflowResource:
    return _workflow(
        "branch",
        [
            ["START", "classify"],
            {"from": "classify", "when": "{{ output.route }}", "cases": {"x": "a", "y": "b"}, "default": "b"},
            ["a", "join"],
            ["b", "join"],
            ["join", "END"],
        ],
    )


@pytest.mark.asyncio
async def test_branch_fan_in_runs_join_once_with_the_taken_branch_only(tmp_path: Path) -> None:
    rec = _Recorder(structured={"classify": {"route": "x"}})
    result = await _run(_branch_fan_in(), rec, tmp_path)
    assert rec.counts() == {"classify": 1, "a": 1, "join": 1}  # b never runs (rule 2/4)
    join_ctx = rec.contexts("join")[0] or ""
    assert '<upstream_agent name="a">' in join_ctx
    assert '<upstream_agent name="b">' not in join_ctx
    assert result.ok


@pytest.mark.asyncio
async def test_branch_fan_in_default_case_takes_the_other_branch(tmp_path: Path) -> None:
    rec = _Recorder(structured={"classify": {"route": "nonsense"}})
    await _run(_branch_fan_in(), rec, tmp_path)
    assert rec.counts() == {"classify": 1, "b": 1, "join": 1}


@pytest.mark.asyncio
async def test_no_structured_output_falls_back_to_default(tmp_path: Path) -> None:
    rec = _Recorder()  # classify produces structured=None
    await _run(_branch_fan_in(), rec, tmp_path)
    assert rec.counts() == {"classify": 1, "b": 1, "join": 1}


@pytest.mark.asyncio
async def test_dead_propagates_through_a_multi_node_dead_branch(tmp_path: Path) -> None:
    """Rule 4 is transitive: a dead ``b`` kills ``b -> b2`` and then ``b2 -> join``."""
    workflow = _workflow(
        "deadchain",
        [
            ["START", "classify"],
            {"from": "classify", "when": "{{ output.route }}", "cases": {"x": "a", "y": "b"}, "default": "b"},
            ["a", "join"],
            ["b", "b2"],
            ["b2", "join"],
            ["join", "END"],
        ],
    )
    rec = _Recorder(structured={"classify": {"route": "x"}})
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"classify": 1, "a": 1, "join": 1}


@pytest.mark.asyncio
async def test_operator_conditions_are_first_match_wins(tmp_path: Path) -> None:
    workflow = _workflow(
        "firstmatch",
        [
            ["START", "detect"],
            {
                "from": "detect",
                "conditions": [
                    {"field": "severity", "op": "eq", "value": "high", "to": "page"},
                    {"field": "severity", "op": "ne", "value": "nope", "to": "second"},
                ],
                "default": "log",
            },
            ["page", "END"],
            ["second", "END"],
            ["log", "END"],
        ],
    )
    rec = _Recorder(structured={"detect": {"severity": "high"}})
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"detect": 1, "page": 1}


# --------------------------------------------------------------------------- #
# Rule 3: parallel fan-out / fan-in barrier
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_parallel_fan_in_waits_for_both_predecessors(tmp_path: Path) -> None:
    workflow = _workflow(
        "diamond",
        [
            ["START", "plan"],
            ["plan", "left"],
            ["plan", "right"],
            ["left", "join"],
            ["right", "join"],
            ["join", "END"],
        ],
    )
    rec = _Recorder()
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"plan": 1, "left": 1, "right": 1, "join": 1}
    assert rec.order[0] == "plan"
    assert rec.order[-1] == "join"  # join never ran before both branches finished
    join_ctx = rec.contexts("join")[0] or ""
    assert '<upstream_agent name="left">' in join_ctx
    assert '<upstream_agent name="right">' in join_ctx


# --------------------------------------------------------------------------- #
# Rule 5: END is a per-path sink, never a global kill switch
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_end_on_one_path_does_not_stop_a_sibling_path(tmp_path: Path) -> None:
    workflow = _workflow(
        "siblings",
        [
            ["START", "fast"],
            ["START", "slow"],
            ["fast", "END"],
            ["slow", "tail"],
            ["tail", "END"],
        ],
    )
    rec = _Recorder()
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"fast": 1, "slow": 1, "tail": 1}
    # `fast` reached END in the first frontier; `tail` still ran afterwards.
    assert rec.order.index("fast") < rec.order.index("tail")


# --------------------------------------------------------------------------- #
# Rules 7/8: cycle re-entry and the max_iterations boundary
# --------------------------------------------------------------------------- #


def _cycle_workflow(max_iterations: int | None) -> WorkflowResource:
    return _workflow(
        "loop",
        [
            ["START", "plan"],
            ["plan", "left"],
            ["plan", "right"],
            ["left", "join"],
            ["right", "join"],
            {
                "from": "join",
                "conditions": [{"field": "done", "op": "eq", "value": False, "to": "plan"}],
                "default": "END",
            },
        ],
        max_iterations=max_iterations,
    )


@pytest.mark.asyncio
async def test_cycle_re_entry_reruns_the_loop_head(tmp_path: Path) -> None:
    """``join`` says ``done: false`` twice then ``true`` — plan runs 3 times, no error."""
    rec = _Recorder(structured={"join": [{"done": False}, {"done": False}, {"done": True}]})
    result = await _run(_cycle_workflow(5), rec, tmp_path)
    assert rec.counts() == {"plan": 3, "left": 3, "right": 3, "join": 3}
    assert result.ok
    assert "plan×3" in result.footnote


@pytest.mark.asyncio
async def test_cycle_head_sees_the_loop_back_predecessor_on_re_entry(tmp_path: Path) -> None:
    rec = _Recorder(structured={"join": [{"done": False}, {"done": True}]})
    await _run(_cycle_workflow(5), rec, tmp_path)
    first, second = rec.contexts("plan")
    assert first is None  # entered from START — no predecessor output
    assert '<upstream_agent name="join">' in (second or "")


@pytest.mark.asyncio
async def test_max_iterations_stops_at_exactly_the_budget(tmp_path: Path) -> None:
    """Rule 8: checked BEFORE the attempt that would exceed it — 3 runs, not 4."""
    rec = _Recorder(structured={"join": {"done": False}})  # never terminates on its own
    with pytest.raises(WorkflowExecutionError) as excinfo:
        await _run(_cycle_workflow(3), rec, tmp_path)
    assert excinfo.value.code == "E_WORKFLOW_MAX_ITERATIONS"
    assert rec.counts() == {"plan": 3, "left": 3, "right": 3, "join": 3}
    assert "plan×3" in str(excinfo.value)


@pytest.mark.asyncio
async def test_max_iterations_of_one_runs_each_node_once(tmp_path: Path) -> None:
    rec = _Recorder(structured={"join": {"done": False}})
    with pytest.raises(WorkflowExecutionError):
        await _run(_cycle_workflow(1), rec, tmp_path)
    assert rec.counts() == {"plan": 1, "left": 1, "right": 1, "join": 1}


@pytest.mark.asyncio
async def test_cycle_terminates_via_default_end_without_touching_the_budget(tmp_path: Path) -> None:
    rec = _Recorder(structured={"join": {"done": True}})
    result = await _run(_cycle_workflow(3), rec, tmp_path)
    assert rec.counts() == {"plan": 1, "left": 1, "right": 1, "join": 1}
    assert result.ok


# --------------------------------------------------------------------------- #
# Terminals, failures, rollup
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_respond_literal_terminal_completes_the_path(tmp_path: Path) -> None:
    workflow = _workflow(
        "respond",
        [
            ["START", "classify"],
            {
                "from": "classify",
                "when": "{{ output.route }}",
                "cases": {"spam": {"respond": "ignored"}},
                "default": "handle",
            },
            ["handle", "END"],
        ],
    )
    rec = _Recorder(structured={"classify": {"route": "spam"}})
    result = await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"classify": 1}
    assert result.ok
    assert result.text == "ignored"


@pytest.mark.asyncio
async def test_failed_node_fails_the_workflow_and_keeps_the_chain(tmp_path: Path) -> None:
    rec = _Recorder(fail={"b"})
    result = await _run(_steps_workflow("linear", ["a", "b", "c"]), rec, tmp_path)
    assert rec.counts() == {"a": 1, "b": 1}  # c never runs
    assert not result.ok
    assert "Workflow node 'b' failed" in result.error
    assert [d.agent_name for d in result.dep_results] == ["a"]


@pytest.mark.asyncio
async def test_paused_node_halts_the_workflow_before_downstream_nodes_run(tmp_path: Path) -> None:
    """A node paused before producing any text returns ``ok=False`` with
    ``warning="paused_for_approval"`` — checking ``.ok`` before ``.warning`` misclassified
    this as a hard failure and let downstream nodes (a formatter, a Slack reply) run
    immediately on the un-approved output instead of the whole workflow halting until resumed.
    """
    rec = _Recorder(paused={"b"})
    result = await _run(_steps_workflow("linear", ["a", "b", "c"]), rec, tmp_path)
    assert rec.counts() == {"a": 1, "b": 1}  # c never runs
    assert not result.ok
    assert result.warning == "paused_for_approval"
    assert [d.agent_name for d in result.dep_results] == ["a"]


@pytest.mark.asyncio
async def test_every_node_execution_is_rolled_up_into_dep_results(tmp_path: Path) -> None:
    rec = _Recorder(structured={"join": [{"done": False}, {"done": True}]})
    result = await _run(_cycle_workflow(5), rec, tmp_path)
    # 8 executions total; the terminal `join` run is the head, the other 7 are deps.
    assert len(result.dep_results) == 7
    assert result.agent_name == "join"


# --------------------------------------------------------------------------- #
# Rule 3 (v2) — adversarial loop-back shapes.
#
# These three legal, validator-passing workflows are the cases that broke the first
# implementation of rule 3 (a reachability walk that merely excluded the candidate node): each
# one silently returned ``ok=True`` after executing only part of the graph. Reachability is
# OR-shaped; resolving a fan-in is AND-shaped, so the rule is a least fixed point instead
# (``_derivable_without``). Exact visit counts, not "didn't crash".
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_adv1_loop_back_re_enters_at_a_fan_out_branch_not_the_loop_head(tmp_path: Path) -> None:
    """``join`` loops back to ``left`` (a fan-out branch), not to the loop head ``plan``.

    Old rule: ``left`` was blocked because ``join`` was reachable from the frontier through
    ``right`` (a sibling of ``left``), so nothing was ever runnable → ``plan×1, right×1``, no
    ``left``, no ``join``, ``ok=True``.
    """
    workflow = _workflow(
        "adv1",
        [
            ["START", "plan"],
            ["plan", "left"],
            ["plan", "right"],
            ["left", "join"],
            ["right", "join"],
            {
                "from": "join",
                "conditions": [{"field": "done", "op": "eq", "value": False, "to": "left"}],
                "default": "END",
            },
        ],
        max_iterations=5,
    )
    rec = _Recorder(structured={"join": [{"done": False}, {"done": True}]})
    result = await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"plan": 1, "left": 2, "right": 1, "join": 2}
    # Second `left` ran on the loop-back and `join` re-ran on `left` alone — `right` cannot fire
    # again (its only inbound is `plan`, which is not re-entered), so `join` must not wait on it.
    assert rec.order == ["plan", "left", "right", "join", "left", "join"]
    assert '<upstream_agent name="join">' in (rec.contexts("left")[1] or "")
    assert result.ok


@pytest.mark.asyncio
async def test_adv2_loop_back_into_a_start_fed_node_with_a_sibling_path_into_the_same_join(
    tmp_path: Path,
) -> None:
    """``a`` is fed by ``START`` *and* by ``join``'s loop-back, and ``join`` also has a slower
    sibling path (``b -> slowmid -> join``).

    Old rule: ``a`` never ran at all — ``join`` was reachable from the frontier via
    ``b -> slowmid``, so ``a``'s pending loop-back edge was treated as blocking even though
    ``START -> a`` had already completed → ``b×1, slowmid×1``, ``ok=True``.
    """
    workflow = _workflow(
        "adv2",
        [
            ["START", "a"],
            ["START", "b"],
            ["a", "join"],
            ["b", "slowmid"],
            ["slowmid", "join"],
            {
                "from": "join",
                "conditions": [{"field": "done", "op": "eq", "value": False, "to": "a"}],
                "default": "END",
            },
        ],
        max_iterations=5,
    )
    rec = _Recorder(structured={"join": {"done": True}})
    result = await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"a": 1, "b": 1, "slowmid": 1, "join": 1}
    assert rec.order.index("a") == 0  # ran in the very first frontier, alongside `b`
    assert rec.order[-1] == "join"  # waited for both `a` and `slowmid`
    join_ctx = rec.contexts("join")[0] or ""
    assert '<upstream_agent name="a">' in join_ctx
    assert '<upstream_agent name="slowmid">' in join_ctx
    assert result.ok


@pytest.mark.asyncio
async def test_adv2_loop_back_does_not_wait_on_a_sibling_path_that_can_never_fire_again(
    tmp_path: Path,
) -> None:
    """Same shape as ADV2, but ``join`` loops back once: the re-entered ``join`` must run on
    ``a`` alone, because ``b``/``slowmid`` hang off ``START`` and can never fire a second time."""
    workflow = _workflow(
        "adv2b",
        [
            ["START", "a"],
            ["START", "b"],
            ["a", "join"],
            ["b", "slowmid"],
            ["slowmid", "join"],
            {
                "from": "join",
                "conditions": [{"field": "done", "op": "eq", "value": False, "to": "a"}],
                "default": "END",
            },
        ],
        max_iterations=5,
    )
    rec = _Recorder(structured={"join": [{"done": False}, {"done": True}]})
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"a": 2, "b": 1, "slowmid": 1, "join": 2}
    second_join_ctx = rec.contexts("join")[1] or ""
    assert '<upstream_agent name="a">' in second_join_ctx
    assert '<upstream_agent name="slowmid">' not in second_join_ctx


@pytest.mark.asyncio
async def test_adv5_two_independent_loop_backs_sharing_one_join(tmp_path: Path) -> None:
    """``join`` loops back to two different upstream branches through two conditional groups.

    Old rule: ``u`` and ``v`` blocked each other via ``join`` forever (each was "reachable"
    from the other's frontier), so the run exited ``ok=True`` having executed neither.
    """
    edges = [
        ["START", "u"],
        ["START", "v"],
        ["u", "join"],
        ["v", "join"],
        {"from": "join", "conditions": [{"field": "again_u", "op": "eq", "value": True, "to": "u"}], "default": "END"},
        {"from": "join", "conditions": [{"field": "again_v", "op": "eq", "value": True, "to": "v"}], "default": "END"},
    ]
    rec = _Recorder(structured={"join": {"again_u": False, "again_v": False}})
    result = await _run(_workflow("adv5", edges, max_iterations=5), rec, tmp_path)
    assert rec.counts() == {"u": 1, "v": 1, "join": 1}
    assert result.ok

    # Both loop-backs taken once: each branch re-runs, then the shared join re-runs on both.
    rec2 = _Recorder(
        structured={
            "join": [{"again_u": True, "again_v": True}, {"again_u": False, "again_v": False}],
        }
    )
    await _run(_workflow("adv5", edges, max_iterations=5), rec2, tmp_path)
    assert rec2.counts() == {"u": 2, "v": 2, "join": 2}


# --------------------------------------------------------------------------- #
# Rule 6: "done" and "stuck" must not look alike
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stall_with_unexecuted_live_nodes_raises_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule-6 safety net: simulate a future rule-3 regression by making nothing ever runnable.

    A correct rule 3 should make this unreachable — the point is that if it ever *is* reached,
    the run fails loudly instead of returning a quietly-partial ``ok=True``.
    """
    from abt.core.orchestrator.workflow_executor import execute

    monkeypatch.setattr(execute, "_ready_nodes", lambda graph, state: [])
    rec = _Recorder()
    with pytest.raises(WorkflowExecutionError) as excinfo:
        await _run(_steps_workflow("linear", ["a", "b"]), rec, tmp_path)
    assert excinfo.value.code == "E_WORKFLOW_DEADLOCK"
    assert "['a', 'b']" in str(excinfo.value)
    assert rec.counts() == {}


@pytest.mark.asyncio
async def test_untaken_branch_is_not_reported_as_deadlock(tmp_path: Path) -> None:
    """A node skipped by a branch decision is dead, not stalled — no false deadlock."""
    rec = _Recorder(structured={"classify": {"route": "x"}})
    result = await _run(_branch_fan_in(), rec, tmp_path)
    assert rec.counts() == {"classify": 1, "a": 1, "join": 1}
    assert result.ok


def _adv6_workflow(*, with_loop_back: bool) -> WorkflowResource:
    """The design doc's "accumulative at distance" skip-level shape, with/without a loop-back.

    ``h`` feeds both a long chain (``h -> c1 -> c2 -> j``) and the join directly (``h -> j``);
    with ``with_loop_back``, ``j`` can send work back to ``c1``.
    """
    edges: list[Any] = [
        ["START", "h"],
        ["h", "c1"],
        ["c1", "c2"],
        ["c2", "j"],
        ["h", "j"],
    ]
    if with_loop_back:
        edges.append(
            {"from": "j", "conditions": [{"field": "again", "op": "eq", "value": True, "to": "c1"}], "default": "END"}
        )
    else:
        edges.append(["j", "END"])
    return _workflow("adv6", edges, max_iterations=9 if with_loop_back else None)


@pytest.mark.asyncio
async def test_adv6_baseline_without_the_loop_back_joins_on_both_predecessors(tmp_path: Path) -> None:
    """Control case: the same graph minus the loop-back edge. ``j`` runs once, seeing both."""
    rec = _Recorder()
    await _run(_adv6_workflow(with_loop_back=False), rec, tmp_path)
    assert rec.counts() == {"h": 1, "c1": 1, "c2": 1, "j": 1}
    join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c2">' in join_ctx
    assert '<upstream_agent name="h">' in join_ctx


@pytest.mark.asyncio
async def test_adv6_loop_back_target_also_feeding_a_longer_chain_into_the_same_join(tmp_path: Path) -> None:
    """Adding the loop-back must not change *when* ``j`` first becomes runnable.

    Before the guard on :func:`_derivable_without`, ``c1``'s pending loop-back inbound edge made
    ``c1`` — and therefore the downstream ``c2`` and the ``c2 -> j`` edge — look unresolvable from
    ``j``'s perspective, so ``j`` fired prematurely on ``h`` alone: census ``h×1, c1×1, c2×1,
    j×2``, order ``h, c1, j, c2, j``, and a silent ``ok=True`` with the wrong context on the first
    ``j`` run.
    """
    rec = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    result = await _run(_adv6_workflow(with_loop_back=True), rec, tmp_path)

    assert rec.counts() == {"h": 1, "c1": 2, "c2": 2, "j": 2}
    assert rec.order == ["h", "c1", "c2", "j", "c1", "c2", "j"]
    # First `j` run waited for the whole chain, exactly as it does without the loop-back.
    first_join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c2">' in first_join_ctx
    assert '<upstream_agent name="h">' in first_join_ctx
    # Second `j` run: `h` is START-fed and can never fire again, so `j` proceeds on `c2` alone
    # rather than waiting forever for `h`.
    second_join_ctx = rec.contexts("j")[1] or ""
    assert '<upstream_agent name="c2">' in second_join_ctx
    assert '<upstream_agent name="h">' not in second_join_ctx
    assert result.ok


# --------------------------------------------------------------------------- #
# Rule 3 — ADV7 / ADV12: the distinction is structural, so pin it structurally.
#
# Deriving "loop-back vs. forward dependency" per blocked node from run state is unsound. It is a
# property of the graph, so `classify_workflow_edges` decides it
# once and the tests below assert that classification *by name* — the intended semantics of each
# shape, stated directly instead of inferred from a visit census.
# --------------------------------------------------------------------------- #


def _adv7_workflow() -> WorkflowResource:
    """ADV6 with the loop-back routed through one extra node: ``j -> k -> c1``."""
    return _workflow(
        "adv7",
        [
            ["START", "h"],
            ["h", "c1"],
            ["c1", "c2"],
            ["c2", "j"],
            ["h", "j"],
            {"from": "j", "conditions": [{"field": "again", "op": "eq", "value": True, "to": "k"}], "default": "END"},
            ["k", "c1"],
        ],
        max_iterations=9,
    )


def _adv12_workflow() -> WorkflowResource:
    """ADV6 with the chain shrunk to one hop: ``c1 -> j`` is a genuine forward dependency."""
    return _workflow(
        "adv12",
        [
            ["START", "h"],
            ["h", "c1"],
            ["c1", "j"],
            ["h", "j"],
            {"from": "j", "conditions": [{"field": "again", "op": "eq", "value": True, "to": "c1"}], "default": "END"},
        ],
        max_iterations=9,
    )


@pytest.mark.asyncio
async def test_adv7_loop_back_through_an_intermediate_node_still_waits_for_the_chain(tmp_path: Path) -> None:
    """The loop-back source is ``k``, one hop behind ``c1`` — ``j`` must still wait for ``c2``.

    A guard keyed on "the pending edge's source is the candidate node" misses a source that is
    *transitively* gated behind the candidate, and the premature fire comes back one hop deeper.
    """
    rec = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    result = await _run(_adv7_workflow(), rec, tmp_path)

    assert rec.counts() == {"h": 1, "c1": 2, "c2": 2, "j": 2, "k": 1}
    assert rec.order == ["h", "c1", "c2", "j", "k", "c1", "c2", "j"]
    first_join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c2">' in first_join_ctx  # never fired on `h` alone
    assert '<upstream_agent name="h">' in first_join_ctx
    assert result.ok


@pytest.mark.asyncio
async def test_adv12_one_hop_forward_dependency_sharing_a_join_with_a_cycle(tmp_path: Path) -> None:
    """``c1 -> j`` is a genuine forward dependency even though ``j -> c1`` loops back.

    A guard that cannot tell this from ADV6's shape fires symmetrically for both nodes, deadlocking
    a legal graph. Both directions must hold at once: ``c1`` runnable from ``h``
    (ignoring the loop-back), and ``j`` waiting for ``c1``.
    """
    rec = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    result = await _run(_adv12_workflow(), rec, tmp_path)

    assert rec.counts() == {"h": 1, "c1": 2, "j": 2}
    assert rec.order == ["h", "c1", "j", "c1", "j"]
    first_join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c1">' in first_join_ctx
    assert '<upstream_agent name="h">' in first_join_ctx
    assert result.ok


@pytest.mark.asyncio
async def test_adv12_without_the_loop_back_is_unchanged(tmp_path: Path) -> None:
    """Control: removing the loop-back must not change when ``j`` fires, or how often."""
    workflow = _workflow("adv12ctl", [["START", "h"], ["h", "c1"], ["c1", "j"], ["h", "j"], ["j", "END"]])
    rec = _Recorder()
    await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"h": 1, "c1": 1, "j": 1}
    assert rec.order == ["h", "c1", "j"]


def test_edge_classification_of_every_adversarial_shape() -> None:
    """One table, eight shapes: exactly which edges are loop-backs, and which refresh each turn.

    This is the load-bearing decision the whole of rule 3 now rests on, so it is asserted directly.
    A ``recurrent`` forward edge is one whose source fires again on each turn of the cycle, i.e. a
    consumed one must be re-supplied before its target may re-run.
    """
    # Acyclic workflows: nothing is a loop-back, nothing refreshes.
    assert classify_workflow_edges(_steps_workflow("linear", ["a", "b", "c"])) == (frozenset(), frozenset())
    assert classify_workflow_edges(_branch_fan_in()) == (frozenset(), frozenset())
    assert classify_workflow_edges(_adv6_workflow(with_loop_back=False)) == (frozenset(), frozenset())

    # ADV1 — the loop-back re-enters at the fan-out branch `left`, so only `left -> join`
    # refreshes each turn; `right` hangs off `plan`, which is outside the cycle.
    back, recurrent = classify_workflow_edges(
        _workflow(
            "adv1",
            [
                ["START", "plan"],
                ["plan", "left"],
                ["plan", "right"],
                ["left", "join"],
                ["right", "join"],
                {
                    "from": "join",
                    "conditions": [{"field": "done", "op": "eq", "value": False, "to": "left"}],
                    "default": "END",
                },
            ],
            max_iterations=5,
        )
    )
    assert back == {("join", "left")}
    assert recurrent == {("left", "join")}

    # ADV2 — `a` is the cycle; `b`/`slowmid` feed the same join from outside it.
    back, recurrent = classify_workflow_edges(
        _workflow(
            "adv2",
            [
                ["START", "a"],
                ["START", "b"],
                ["a", "join"],
                ["b", "slowmid"],
                ["slowmid", "join"],
                {
                    "from": "join",
                    "conditions": [{"field": "done", "op": "eq", "value": False, "to": "a"}],
                    "default": "END",
                },
            ],
            max_iterations=5,
        )
    )
    assert back == {("join", "a")}
    assert recurrent == {("a", "join")}

    # ADV5 — two loop-backs out of one join. Both `join -> u` and `join -> v` are loop-backs;
    # crucially `u -> join` and `v -> join` are NOT (a DFS classifier mislabels one of them,
    # which is what makes `join` fire on one branch alone).
    back, recurrent = classify_workflow_edges(
        _workflow(
            "adv5",
            [
                ["START", "u"],
                ["START", "v"],
                ["u", "join"],
                ["v", "join"],
                {
                    "from": "join",
                    "conditions": [{"field": "again_u", "op": "eq", "value": True, "to": "u"}],
                    "default": "END",
                },
                {
                    "from": "join",
                    "conditions": [{"field": "again_v", "op": "eq", "value": True, "to": "v"}],
                    "default": "END",
                },
            ],
            max_iterations=5,
        )
    )
    assert back == {("join", "u"), ("join", "v")}
    assert recurrent == {("u", "join"), ("v", "join")}

    # ADV6 — `j -> c1` loops back; the skip-level `h -> j` does not refresh (h is outside the
    # cycle) while `c1 -> c2` and `c2 -> j` do. A BFS-level classifier mislabels `c2 -> j`.
    back, recurrent = classify_workflow_edges(_adv6_workflow(with_loop_back=True))
    assert back == {("j", "c1")}
    assert recurrent == {("c1", "c2"), ("c2", "j")}

    # ADV7 — same, one hop deeper: the loop-back is `k -> c1`, and `j -> k` is a forward edge
    # that refreshes each turn.
    back, recurrent = classify_workflow_edges(_adv7_workflow())
    assert back == {("k", "c1")}
    assert recurrent == {("c1", "c2"), ("c2", "j"), ("j", "k")}

    # ADV12 — the one-hop case: `j -> c1` is the loop-back, `c1 -> j` is a genuine dependency.
    back, recurrent = classify_workflow_edges(_adv12_workflow())
    assert back == {("j", "c1")}
    assert recurrent == {("c1", "j")}

    # The real tests/fixtures/workflow_project cycle fixture shape.
    back, recurrent = classify_workflow_edges(_cycle_workflow(3))
    assert back == {("join", "plan")}
    assert recurrent == {("plan", "left"), ("plan", "right"), ("left", "join"), ("right", "join")}


def test_start_fed_inputs_are_never_recurrent() -> None:
    """A ``START``-fed input can never deliver twice, so it must not block a cycle re-entry."""
    _back, recurrent = classify_workflow_edges(_cycle_workflow(3))
    assert ("START", "plan") not in recurrent
    _back, recurrent = classify_workflow_edges(_adv12_workflow())
    assert ("START", "h") not in recurrent
    assert ("h", "j") not in recurrent  # `h` is outside the cycle: fires once, never again


# --------------------------------------------------------------------------- #
# Rule 3 — "recurrent" is static, "will it refresh *this* turn" is not.
#
# The classification above is sound; using it bluntly at runtime is not. A `spent` recurrent edge
# treated as blocking until re-supplied, regardless of whether its source can still fire at all
# given what has already happened this run, silently returns a partial `ok=True` on both shapes
# below, which are legal, validator-passing workflows.
# --------------------------------------------------------------------------- #


def _adv5_workflow(max_iterations: int = 5) -> WorkflowResource:
    """Two independent conditional groups out of one join, looping back to two branches."""
    return _workflow(
        "adv5",
        [
            ["START", "u"],
            ["START", "v"],
            ["u", "join"],
            ["v", "join"],
            {
                "from": "join",
                "conditions": [{"field": "again_u", "op": "eq", "value": True, "to": "u"}],
                "default": "END",
            },
            {
                "from": "join",
                "conditions": [{"field": "again_v", "op": "eq", "value": True, "to": "v"}],
                "default": "END",
            },
        ],
        max_iterations=max_iterations,
    )


@pytest.mark.asyncio
async def test_adv5_asymmetric_conditions_do_not_let_a_dead_branch_block_the_live_one(
    tmp_path: Path,
) -> None:
    """ADV5 with its two loop-backs resolving *differently*.

    ``again_u`` is always true, ``again_v`` always false. After ``v``'s single pass, ``join -> v``
    is dead and ``START -> v`` is spent, so ``v`` can never fire again — therefore the spent,
    *recurrent* ``v -> join`` edge must stop blocking ``join``, which has ``u -> join`` arriving on
    every turn. Before the fix ``join`` waited on ``v`` forever: census ``u×2, v×1, join×1`` and a
    silent ``ok=True`` instead of ``u`` running out its own loop budget.

    Hand-derived expectation (frontier by frontier): ``u,v`` · ``join`` · ``u`` · ``join`` · ``u``
    · ``join`` · ``u`` · ``join`` · ``u`` · ``join`` · then ``u``'s 6th attempt exceeds the budget.
    """
    rec = _Recorder(structured={"join": {"again_u": True, "again_v": False}})
    with pytest.raises(WorkflowExecutionError) as excinfo:
        await _run(_adv5_workflow(), rec, tmp_path)

    assert excinfo.value.code == "E_WORKFLOW_MAX_ITERATIONS"
    assert rec.counts() == {"u": 5, "v": 1, "join": 5}
    assert rec.order == ["u", "v", "join", "u", "join", "u", "join", "u", "join", "u", "join"]
    # The first `join` waited for both branches; every later one proceeds on `u` alone.
    first_join_ctx = rec.contexts("join")[0] or ""
    assert '<upstream_agent name="u">' in first_join_ctx
    assert '<upstream_agent name="v">' in first_join_ctx
    for later in rec.contexts("join")[1:]:
        assert '<upstream_agent name="u">' in (later or "")
        assert '<upstream_agent name="v">' not in (later or "")
    assert "Workflow 'adv5' nodes: u×5, v×1, join×5" in str(excinfo.value)


def _nested_cycles_workflow() -> WorkflowResource:
    """A loop inside a loop: ``b -> c -> b`` (inner) nested in ``a -> ... -> d -> a`` (outer)."""
    return _workflow(
        "nested",
        [
            ["START", "a"],
            ["a", "b"],
            ["b", "c"],
            {"from": "c", "conditions": [{"field": "inner", "op": "eq", "value": True, "to": "b"}], "default": "d"},
            {"from": "d", "conditions": [{"field": "outer", "op": "eq", "value": True, "to": "a"}], "default": "END"},
        ],
        max_iterations=9,
    )


def test_nested_cycles_classification() -> None:
    """The inner loop-back and the outer loop-back are both back edges; the spine is recurrent."""
    back, recurrent = classify_workflow_edges(_nested_cycles_workflow())
    assert back == {("c", "b"), ("d", "a")}
    assert recurrent == {("a", "b"), ("b", "c"), ("c", "d")}


@pytest.mark.asyncio
async def test_nested_cycles_inner_loop_turns_without_the_outer_loop_firing(tmp_path: Path) -> None:
    """The inner loop must be able to cycle on a turn where the outer loop-back never fires.

    ``a -> b`` is recurrent (``a`` is reachable from ``b`` via the outer loop-back), but on a turn
    where ``c`` routes to ``b`` rather than to ``d``, ``d`` never runs, so ``d -> a`` never
    activates and ``a`` cannot re-fire — the spent ``a -> b`` edge therefore must not block ``b``.
    Before the fix nothing at all happened after ``c`` routed back: census ``a×1, b×1, c×1``,
    ``ok=True``, and ``d`` was not even flagged as stalled (its only forward inbound was dead).

    Hand-derived expectation: ``a`` · ``b`` · ``c``(inner) · ``b`` · ``c``(default) · ``d``(END).
    """
    rec = _Recorder(structured={"c": [{"inner": True}, {"inner": False}], "d": {"outer": False}})
    result = await _run(_nested_cycles_workflow(), rec, tmp_path)

    assert rec.counts() == {"a": 1, "b": 2, "c": 2, "d": 1}
    assert rec.order == ["a", "b", "c", "b", "c", "d"]
    assert result.ok
    # `b`'s re-entry ran on the inner loop-back alone (`a` cannot deliver again this turn).
    assert '<upstream_agent name="a">' in (rec.contexts("b")[0] or "")
    assert '<upstream_agent name="c">' in (rec.contexts("b")[1] or "")
    assert '<upstream_agent name="a">' not in (rec.contexts("b")[1] or "")


@pytest.mark.asyncio
async def test_nested_cycles_outer_loop_re_runs_the_whole_inner_loop(tmp_path: Path) -> None:
    """Control on the same shape: when the outer loop-back *does* fire, ``a`` re-runs and the
    inner loop is available again from scratch.

    Hand-derived: inner twice then out (``a,b,c,b,c,b,c,d``), outer fires → ``a,b,c,d`` with the
    inner condition now false. Census ``a×2, b×4, c×4, d×2``.
    """
    rec = _Recorder(
        structured={
            "c": [{"inner": True}, {"inner": True}, {"inner": False}, {"inner": False}],
            "d": [{"outer": True}, {"outer": False}],
        }
    )
    result = await _run(_nested_cycles_workflow(), rec, tmp_path)

    assert rec.counts() == {"a": 2, "b": 4, "c": 4, "d": 2}
    assert rec.order == ["a", "b", "c", "b", "c", "b", "c", "d", "a", "b", "c", "d"]
    assert result.ok


@pytest.mark.asyncio
async def test_a_node_holding_an_unconsumed_input_at_an_exhausted_frontier_is_a_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule 6, hardened: "never executed" is not the only stall — an *unconsumed* input is one too.

    The stall presents as a node that has already run once, is holding a ``completed`` inbound edge,
    and is never scheduled again. A guard that only looks at nodes with zero executions misses it and
    returns a quietly-partial ``ok=True``. This simulates that class of rule-3 regression directly:
    ``_edge_blocks`` is stubbed to block every ``spent`` edge unconditionally, which strands ``join``
    on ``v -> join``.
    """
    from abt.core.orchestrator.workflow_executor import state_machine

    real_blocks = state_machine._edge_blocks

    def _always_block_spent(graph: Any, state: Any, key: Any, deliverable: Any) -> bool:
        if key not in graph.back_edges and state.edge_state[key] == "spent":
            return key in graph.recurrent_edges
        return bool(real_blocks(graph, state, key, deliverable))

    monkeypatch.setattr(state_machine, "_edge_blocks", _always_block_spent)
    rec = _Recorder(structured={"join": {"again_u": True, "again_v": False}})
    with pytest.raises(WorkflowExecutionError) as excinfo:
        await _run(_adv5_workflow(), rec, tmp_path)

    assert excinfo.value.code == "E_WORKFLOW_DEADLOCK"
    assert "'join'" in str(excinfo.value)  # ran once, still holding `u -> join`
    assert rec.counts() == {"u": 2, "v": 1, "join": 1}


# --------------------------------------------------------------------------- #
# `classify_back_edges`: "has an independent way in" is necessary but not sufficient for being a
# cycle entry point. A node can hold an independent inbound edge while
# being mere downstream collateral of an unrelated, unbroken cycle, and exempting one of *its*
# forward edges breaks a genuine dependency. The exempted edge's source must additionally be
# reachable from the node itself — the node has to actually lie on the cycle it would close.
# --------------------------------------------------------------------------- #


def _two_cycles_shared_sink(*, sink_edges_late: bool = False) -> WorkflowResource:
    """Two independent cycles (``a1``/``j1`` and ``b1 -> b2``/``j2``) feeding one shared ``sink``.

    With ``sink_edges_late`` the identical graph is declared in a different order — the classifier
    must return the same (minimal) answer either way, since this shape has exactly one minimal
    exempt set and declaration order has nothing legitimate to break here.
    """
    spine: list[Any] = [["START", "a1"], ["a1", "j1"]]
    tail: list[Any] = [["START", "b1"], ["b1", "b2"], ["b2", "j2"]]
    joins: list[Any] = [["j1", "sink"], ["j2", "sink"]]
    edges = [*spine, *tail, *joins] if sink_edges_late else [*spine, joins[0], *tail, joins[1]]
    edges.append(["sink", "END"])
    edges.append(
        {"from": "j1", "conditions": [{"field": "x", "op": "eq", "value": True, "to": "a1"}], "default": "END"}
    )
    edges.append(
        {"from": "j2", "conditions": [{"field": "y", "op": "eq", "value": True, "to": "b1"}], "default": "END"}
    )
    return _workflow("twocyc", edges, max_iterations=5)


def test_two_cycles_sharing_a_sink_exempt_only_the_two_real_loop_backs() -> None:
    """The minimal exempt set is 2 edges, and it must not depend on declaration order.

    Before the fix the first ordering gave ``{j1->a1, j2->b1, j2->sink}``: after ``j1->a1`` was
    exempted, ``sink`` was stuck on ``j2->sink`` while holding ``j1->sink`` from the now-fireable
    ``j1``, so it passed the "independent way in" test and its genuine forward dependency
    ``j2->sink`` was exempted as a third loop-back. ``sink`` is not on either cycle.
    """
    for late in (False, True):
        back, recurrent = classify_workflow_edges(_two_cycles_shared_sink(sink_edges_late=late))
        assert back == {("j1", "a1"), ("j2", "b1")}, f"sink_edges_late={late}"
        # `j1 -> sink` / `j2 -> sink` are forward and NOT recurrent: `sink` reaches only END, so
        # neither source can fire again once `sink` has run.
        assert recurrent == {("a1", "j1"), ("b1", "b2"), ("b2", "j2")}, f"sink_edges_late={late}"


@pytest.mark.asyncio
async def test_two_cycles_sharing_a_sink_join_once_on_both_predecessors(tmp_path: Path) -> None:
    """Neither loop is taken: ``sink`` must run **once**, holding both ``j1`` and ``j2``.

    Before the fix the broken ``j2 -> sink`` exemption let ``sink`` fire as soon as ``j1`` arrived
    and again when ``j2`` did: ``sink×2`` with ``['j1']`` and ``['j2']`` separately — a silent wrong
    answer with ``ok=True``. Hand-derived frontiers: ``a1,b1`` · ``j1,b2`` · ``j2`` · ``sink``.
    """
    rec = _Recorder(structured={"j1": {"x": False}, "j2": {"y": False}})
    result = await _run(_two_cycles_shared_sink(), rec, tmp_path)

    assert rec.counts() == {"a1": 1, "b1": 1, "j1": 1, "b2": 1, "j2": 1, "sink": 1}
    assert rec.order == ["a1", "b1", "j1", "b2", "j2", "sink"]
    sink_ctx = rec.contexts("sink")[0] or ""
    assert '<upstream_agent name="j1">' in sink_ctx
    assert '<upstream_agent name="j2">' in sink_ctx
    assert result.ok


@pytest.mark.asyncio
async def test_two_cycles_sharing_a_sink_still_loop_independently(tmp_path: Path) -> None:
    """Control: both cycles take their loop once. Each turns on its own schedule, so the two
    branches desynchronize and ``sink`` legitimately runs three times.

    Hand-derived: ``a1,b1`` · ``j1,b2`` · ``a1,j2`` · ``j1,sink,b1`` · ``sink,b2`` · ``j2`` ·
    ``sink`` — ``sink``'s first run consumes both first deliveries (they are co-timed), then one
    run per later delivery. Every delivery is consumed, so rule 6 stays quiet.
    """
    rec = _Recorder(structured={"j1": [{"x": True}, {"x": False}], "j2": [{"y": True}, {"y": False}]})
    result = await _run(_two_cycles_shared_sink(), rec, tmp_path)

    assert rec.counts() == {"a1": 2, "b1": 2, "j1": 2, "b2": 2, "j2": 2, "sink": 3}
    assert rec.order == ["a1", "b1", "j1", "b2", "a1", "j2", "j1", "sink", "b1", "sink", "b2", "j2", "sink"]
    contexts = [sorted(_upstreams(c)) for c in rec.contexts("sink")]
    assert contexts == [["j1", "j2"], ["j1"], ["j2"]]
    assert result.ok


def test_three_cycles_sharing_a_sink_exempt_only_the_three_real_loop_backs() -> None:
    """The same defect scaled: one extra collateral exemption per extra cycle (5 edges, not 3)."""
    edges: list[Any] = []
    for name in ("a", "b", "c"):
        edges += [["START", f"{name}1"], [f"{name}1", f"j{name}"], [f"j{name}", "sink"]]
    edges.append(["sink", "END"])
    for name in ("a", "b", "c"):
        edges.append(
            {
                "from": f"j{name}",
                "conditions": [{"field": name, "op": "eq", "value": True, "to": f"{name}1"}],
                "default": "END",
            }
        )
    back, recurrent = classify_workflow_edges(_workflow("threecyc", edges, max_iterations=5))
    assert back == {("ja", "a1"), ("jb", "b1"), ("jc", "c1")}
    assert recurrent == {("a1", "ja"), ("b1", "jb"), ("c1", "jc")}


def test_a_self_loop_is_its_own_back_edge() -> None:
    """A self-loop's source is reachable from its own node, so condition (b) accepts it."""
    workflow = _workflow(
        "selfloop",
        [
            ["START", "a"],
            ["a", "sink"],
            ["START", "b"],
            ["b", "sink"],
            ["sink", "END"],
            {"from": "a", "conditions": [{"field": "x", "op": "eq", "value": True, "to": "a"}], "default": "END"},
        ],
        max_iterations=5,
    )
    back, recurrent = classify_workflow_edges(workflow)
    assert back == {("a", "a")}
    assert recurrent == frozenset()


@pytest.mark.asyncio
async def test_a_self_loop_does_not_starve_its_fan_in_sibling(tmp_path: Path) -> None:
    """The self-loop shape runs to completion with ``sink`` joining on both branches once."""
    rec = _Recorder(structured={"a": {"x": False}})
    workflow = _workflow(
        "selfloop",
        [
            ["START", "a"],
            ["a", "sink"],
            ["START", "b"],
            ["b", "sink"],
            ["sink", "END"],
            {"from": "a", "conditions": [{"field": "x", "op": "eq", "value": True, "to": "a"}], "default": "END"},
        ],
        max_iterations=5,
    )
    result = await _run(workflow, rec, tmp_path)
    assert rec.counts() == {"a": 1, "b": 1, "sink": 1}
    assert sorted(_upstreams(rec.contexts("sink")[0])) == ["a", "b"]
    assert result.ok


# --------------------------------------------------------------------------- #
# Rule 3, condition (c): a conditional case beats a plain edge in the tie-break.
#
# (a)+(b) can leave two structurally indistinguishable candidates in one pass — same minimal
# cardinality, both on the cycle, both independently entered — with only one correct. ADV6 and
# ADV12, two *required* shapes, are both in that class, and declaration order alone got them right
# only by luck of their canonical ordering. The tie is broken by what the author wrote: a loop-back
# can only ever be expressed as a conditional case, so when a conditional and a plain candidate are
# otherwise equal, the conditional one is the loop-back.
# --------------------------------------------------------------------------- #


def _adv6_reordered() -> WorkflowResource:
    """ADV6, identical graph, ``j``'s inbound edges declared first (node order ``h, j, c2, c1``)."""
    return _workflow(
        "adv6r",
        [
            ["h", "j"],
            ["c2", "j"],
            ["START", "h"],
            ["h", "c1"],
            ["c1", "c2"],
            {"from": "j", "conditions": [{"field": "again", "op": "eq", "value": True, "to": "c1"}], "default": "END"},
        ],
        max_iterations=9,
    )


def _adv12_reordered() -> WorkflowResource:
    """ADV12, identical graph, ``j`` declared before ``c1`` (node order ``h, j, c1``)."""
    return _workflow(
        "adv12r",
        [
            ["START", "h"],
            ["h", "j"],
            ["c1", "j"],
            ["h", "c1"],
            {"from": "j", "conditions": [{"field": "again", "op": "eq", "value": True, "to": "c1"}], "default": "END"},
        ],
        max_iterations=9,
    )


def test_classification_does_not_depend_on_declaration_order() -> None:
    """Re-declaring ADV6/ADV12 must not change the classification.

    Without condition (c), ``j`` is picked as the loop head in both reordered graphs and the plain
    forward dependency is exempted: ADV6 would give ``back={('c2','j')}`` and ADV12 ``back={('c1','j')}``.
    The expected result is ``{('j','c1')}`` — the conditional case — whatever the order.
    """
    assert classify_workflow_edges(_adv6_reordered()) == classify_workflow_edges(_adv6_workflow(with_loop_back=True))
    assert classify_workflow_edges(_adv6_reordered())[0] == {("j", "c1")}
    assert classify_workflow_edges(_adv12_reordered()) == classify_workflow_edges(_adv12_workflow())
    assert classify_workflow_edges(_adv12_reordered())[0] == {("j", "c1")}


@pytest.mark.asyncio
async def test_adv6_reordered_runs_identically_to_the_canonical_order(tmp_path: Path) -> None:
    """The reordered graph must execute exactly like canonical ADV6.

    Without condition (c) the run is ``h×1, j×2, c1×1, c2×1`` in order ``h, j, c1, c2, j``, with ``j``'s
    first run on ``h`` alone and ``ok=True`` (the premature-fire defect, triggered by edge order).
    Expected: ``h`` · ``c1`` · ``c2`` · ``j``(again) · ``c1`` · ``c2`` · ``j``.
    """
    rec = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    result = await _run(_adv6_reordered(), rec, tmp_path)

    assert rec.counts() == {"h": 1, "c1": 2, "c2": 2, "j": 2}
    assert rec.order == ["h", "c1", "c2", "j", "c1", "c2", "j"]
    first_join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c2">' in first_join_ctx  # never fires on `h` alone
    assert '<upstream_agent name="h">' in first_join_ctx
    assert '<upstream_agent name="h">' not in (rec.contexts("j")[1] or "")
    assert result.ok

    # …and identically to the canonical declaration order, node for node.
    canonical = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    await _run(_adv6_workflow(with_loop_back=True), canonical, tmp_path)
    assert rec.order == canonical.order
    assert rec.counts() == canonical.counts()


@pytest.mark.asyncio
async def test_adv12_reordered_runs_identically_to_the_canonical_order(tmp_path: Path) -> None:
    """Same for ADV12's one-hop shape.

    Before condition (c) the reordered graph exempted the genuine dependency ``c1 -> j``.
    Hand-derived expectation now: ``h`` · ``c1`` · ``j``(again) · ``c1`` · ``j``.
    """
    rec = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    result = await _run(_adv12_reordered(), rec, tmp_path)

    assert rec.counts() == {"h": 1, "c1": 2, "j": 2}
    assert rec.order == ["h", "c1", "j", "c1", "j"]
    first_join_ctx = rec.contexts("j")[0] or ""
    assert '<upstream_agent name="c1">' in first_join_ctx
    assert '<upstream_agent name="h">' in first_join_ctx
    assert result.ok

    canonical = _Recorder(structured={"j": [{"again": True}, {"again": False}]})
    await _run(_adv12_workflow(), canonical, tmp_path)
    assert rec.order == canonical.order
    assert rec.counts() == canonical.counts()


def test_a_plain_edge_is_never_preferred_over_a_conditional_case() -> None:
    """Condition (c) stated directly: every exempted edge is a conditional case, not a plain edge.

    Across every cyclic shape in this module, the loop-back set must consist only of edges the
    author wrote as ``cases:``/``conditions:`` targets — which is exactly why the preference is
    sound rather than a heuristic: a plain ``[a, b]`` edge is an unconditional declared dependency,
    so it can never legitimately be a loop-back.
    """
    conditional_sources = {
        "adv6": {"j"},
        "adv6r": {"j"},
        "adv12": {"j"},
        "adv12r": {"j"},
        "adv5": {"join"},
        "nested": {"c", "d"},
        "twocyc": {"j1", "j2"},
        "selfloop": {"a"},
        "loop": {"join"},
    }
    for workflow in (
        _adv6_workflow(with_loop_back=True),
        _adv6_reordered(),
        _adv12_workflow(),
        _adv12_reordered(),
        _adv5_workflow(),
        _nested_cycles_workflow(),
        _two_cycles_shared_sink(),
        _two_cycles_shared_sink(sink_edges_late=True),
        _cycle_workflow(3),
    ):
        back, _recurrent = classify_workflow_edges(workflow)
        allowed = conditional_sources[workflow.name]
        assert back, f"{workflow.name}: expected at least one loop-back"
        assert {source for source, _target in back} <= allowed, f"{workflow.name}: {sorted(back)}"


# --------------------------------------------------------------------------- #
# Workflow-level tags: merge into every node (tags_inherit)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_workflow_tags_merge_into_every_node_by_default(tmp_path: Path) -> None:
    rec = _Recorder(own_tags={"a": ["own-a"], "b": ["own-b"]})
    workflow = WorkflowResource(
        unique_id="workflow.test.p",
        name="p",
        edges=tuple(desugar_steps(["a", "b"], workflow_name="p")),
        tags=("finance",),
        source_path="workflows/flow.yaml",
    )
    await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
    )
    assert [c.tags for c in rec.configs] == [["own-a", "finance"], ["own-b", "finance"]]


@pytest.mark.asyncio
async def test_workflow_tags_deduplicate_order_preserving(tmp_path: Path) -> None:
    rec = _Recorder(own_tags={"a": ["finance", "tier-1"]})
    workflow = WorkflowResource(
        unique_id="workflow.test.p",
        name="p",
        edges=tuple(desugar_steps(["a"], workflow_name="p")),
        tags=("tier-1", "finance"),
        source_path="workflows/flow.yaml",
    )
    await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
    )
    assert rec.configs[0].tags == ["finance", "tier-1"]


@pytest.mark.asyncio
async def test_workflow_tags_not_merged_when_inherit_disabled(tmp_path: Path) -> None:
    rec = _Recorder(own_tags={"a": ["own-a"]})
    workflow = WorkflowResource(
        unique_id="workflow.test.p",
        name="p",
        edges=tuple(desugar_steps(["a"], workflow_name="p")),
        tags=("finance",),
        source_path="workflows/flow.yaml",
    )
    await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        tags_inherit=False,
    )
    assert rec.configs[0].tags == ["own-a"]


@pytest.mark.asyncio
async def test_workflow_tags_merge_does_not_accumulate_across_loop_iterations(tmp_path: Path) -> None:
    """A node re-entered by a cycle must not grow extra copies of the workflow's tags.

    Edge shape verified against this file's own ``_cycle_workflow`` helper (line 322):
    explicit ``conditions:``/``default:`` form, not ``steps:``/``when:``+``cases:`` sugar.
    """
    rec = _Recorder(
        own_tags={"head": ["own"]},
        structured={"head": [{"again": True}, {"again": False}]},
    )
    workflow = WorkflowResource(
        unique_id="workflow.test.p",
        name="p",
        edges=tuple(
            parse_edges(
                [
                    ["START", "head"],
                    {
                        "from": "head",
                        "conditions": [{"field": "again", "op": "eq", "value": True, "to": "head"}],
                        "default": "END",
                    },
                ],
                workflow_name="p",
            )
        ),
        tags=("finance",),
        source_path="workflows/flow.yaml",
    )
    await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
    )
    assert [c.tags for c in rec.configs] == [["own", "finance"], ["own", "finance"]]


async def test_a_source_node_fetches_and_flows_into_the_downstream_agent_via_upstream(tmp_path: Path) -> None:
    workflow = _workflow(
        "digest", [["START", "standup_notes"], ["standup_notes", "slack-digest"], ["slack-digest", "END"]]
    )
    rec = _Recorder()

    async def fetch_source_node(name: str) -> RunResult:
        assert name == "standup_notes"
        return RunResult(ok=True, text="Alice shipped X. Bob is blocked on Y.", agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"standup_notes": "source", "slack-digest": "agent"},
        fetch_source_node=fetch_source_node,
    )

    assert result.ok
    # The agent node must never be asked to "run" the source node.
    assert rec.order == ["slack-digest"]
    # And its thread context must carry the source's own fetched text as an upstream block.
    assert "Alice shipped X." in (rec.contexts("slack-digest")[0] or "")


async def test_a_failed_source_fetch_marks_the_source_node_as_a_failed_predecessor(tmp_path: Path) -> None:
    workflow = _workflow(
        "digest", [["START", "standup_notes"], ["standup_notes", "slack-digest"], ["slack-digest", "END"]]
    )
    rec = _Recorder()

    async def fetch_source_node(name: str) -> RunResult:
        return RunResult(ok=False, error="boom", agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"standup_notes": "source", "slack-digest": "agent"},
        fetch_source_node=fetch_source_node,
    )

    # Same dead-propagation contract a failed agent predecessor already gets (rule 4).
    assert rec.order == []
    assert not result.ok


async def test_a_prompt_node_renders_upstream_refs_and_feeds_the_agent(tmp_path: Path) -> None:
    workflow = _workflow(
        "resolve",
        [
            ["START", "jira_ticket"],
            ["jira_ticket", "jira_resolve_task"],
            ["jira_resolve_task", "jira-resolver"],
            ["jira-resolver", "END"],
        ],
    )
    rec = _Recorder()

    async def fetch_source_node(name: str) -> RunResult:
        return RunResult(ok=True, text="DATA-123: prod db down", agent_name=name)

    async def render_prompt_node(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        assert name == "jira_resolve_task"
        text = "Resolve this ticket:\n" + upstream_outputs.get("jira_ticket", "")
        return RunResult(ok=True, text=text, agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"jira_ticket": "source", "jira_resolve_task": "prompt", "jira-resolver": "agent"},
        fetch_source_node=fetch_source_node,
        render_prompt_node=render_prompt_node,
    )

    assert result.ok
    assert rec.order == ["jira-resolver"]
    assert rec.prompts_for("jira-resolver") == ["Resolve this ticket:\nDATA-123: prod db down"]
    # The prompt node's RunResult still belongs in the dep chain (run artifacts, footnotes)
    # even though its text was promoted to the task itself rather than a context block.
    assert rec.extra_dep_names_for("jira-resolver") == ["jira_resolve_task"]


async def test_images_from_a_source_reach_the_agent_across_a_prompt_node(tmp_path: Path) -> None:
    """source -> prompt -> agent (the documented pattern in docs/build/sources.md) must still
    deliver the source's images to the agent — the prompt node is a pure relay, not a sink."""
    workflow = _workflow(
        "resolve",
        [
            ["START", "jira_ticket"],
            ["jira_ticket", "jira_resolve_task"],
            ["jira_resolve_task", "jira-resolver"],
            ["jira-resolver", "END"],
        ],
    )
    rec = _Recorder()
    screenshot = ImageAttachment(data=b"x", media_type="image/png")

    async def fetch_source_node(name: str) -> RunResult:
        return RunResult(ok=True, text="DATA-123: prod db down", agent_name=name)

    async def render_prompt_node(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        return RunResult(ok=True, text="Resolve this ticket", agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"jira_ticket": "source", "jira_resolve_task": "prompt", "jira-resolver": "agent"},
        fetch_source_node=fetch_source_node,
        render_prompt_node=render_prompt_node,
        source_collected_images={"jira_ticket": [screenshot]},
    )

    assert result.ok
    assert rec.images_for("jira-resolver") == [screenshot]


async def test_images_populated_lazily_during_the_source_fetch_still_reach_the_agent(tmp_path: Path) -> None:
    """`source_collected_images` starts empty and is filled in by the fetcher *during* the
    awaited call (exactly how `build_source_node_fetcher` in compose_phase.py works: the dict
    is empty when `execute_workflow` is called, and only gets an entry once the source node's
    own fetch actually runs). The source branch must re-read the live dict after its fetch
    resolves, not rely on the snapshot taken before any node ran — pre-seeding the dict (as the
    sibling test above does) would pass even with that snapshot-only bug."""
    workflow = _workflow(
        "resolve",
        [
            ["START", "vision_check_thread"],
            ["vision_check_thread", "vision-check"],
            ["vision-check", "END"],
        ],
    )
    rec = _Recorder()
    screenshot = ImageAttachment(data=b"x", media_type="image/png")
    collected_images: dict[str, list[ImageAttachment]] = {}

    async def fetch_source_node(name: str) -> RunResult:
        collected_images[name] = [screenshot]
        return RunResult(ok=True, text="thread text", agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"vision_check_thread": "source", "vision-check": "agent"},
        fetch_source_node=fetch_source_node,
        source_collected_images=collected_images,
    )

    assert result.ok
    assert rec.images_for("vision-check") == [screenshot]


async def test_a_prompt_node_forwards_its_own_predecessors_telemetry_downstream(tmp_path: Path) -> None:
    """A prompt node must not be a dep-chain reset point: an agent-kind predecessor's
    tools/agents/tokens have to survive the prompt hop so a downstream agent's (and thus an
    exposure's) rolled-up footnote still reflects work done upstream of the prompt node."""
    workflow = _workflow(
        "resolve",
        [
            ["START", "investigator"],
            ["investigator", "format_task"],
            ["format_task", "formatter"],
            ["formatter", "END"],
        ],
    )
    rec = _Recorder()

    async def run_in_workspace(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        if config.name == "investigator":
            return RunResult(
                ok=True,
                text="investigation done",
                agent_name="investigator",
                tools_used=("genie",),
                agents_used=("governance", "junior"),
                input_tokens=1000,
                output_tokens=200,
            )
        return await rec.run(config, prompt, **kwargs)

    async def render_prompt_node(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        return RunResult(ok=True, text="Format:\n" + upstream_outputs.get("investigator", ""), agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=run_in_workspace,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"investigator": "agent", "format_task": "prompt", "formatter": "agent"},
        render_prompt_node=render_prompt_node,
    )

    assert result.ok
    formatter_deps = rec.extra_dep_results[-1]
    assert formatter_deps[0] == "formatter"
    (prompt_dep,) = formatter_deps[1]
    assert prompt_dep.agent_name == "format_task"
    assert prompt_dep.total_agents_used == ("governance", "junior")
    assert prompt_dep.total_tools_used == ("genie",)
    assert prompt_dep.total_input_tokens == 1000
    assert prompt_dep.total_output_tokens == 200


async def test_a_source_node_forwards_its_own_predecessors_telemetry_downstream(tmp_path: Path) -> None:
    """Same contract as the prompt-node case above, for a source node sitting mid-workflow."""
    workflow = _workflow(
        "resolve",
        [
            ["START", "investigator"],
            ["investigator", "extra_source"],
            ["extra_source", "formatter"],
            ["formatter", "END"],
        ],
    )
    rec = _Recorder()

    async def run_in_workspace(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        if config.name == "investigator":
            return RunResult(
                ok=True,
                text="investigation done",
                agent_name="investigator",
                tools_used=("genie",),
                agents_used=("governance", "junior"),
                input_tokens=1000,
                output_tokens=200,
            )
        return await rec.run(config, prompt, **kwargs)

    async def fetch_source_node(name: str) -> RunResult:
        return RunResult(ok=True, text="extra context", agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=run_in_workspace,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"investigator": "agent", "extra_source": "source", "formatter": "agent"},
        fetch_source_node=fetch_source_node,
    )

    assert result.ok
    formatter_deps = rec.extra_dep_results[-1]
    assert formatter_deps[0] == "formatter"
    (source_dep,) = formatter_deps[1]
    assert source_dep.agent_name == "extra_source"
    assert source_dep.total_agents_used == ("governance", "junior")
    assert source_dep.total_tools_used == ("genie",)
    assert source_dep.total_input_tokens == 1000
    assert source_dep.total_output_tokens == 200


async def test_workflow_totals_do_not_double_count_telemetry_nested_under_a_prompt_node(
    tmp_path: Path,
) -> None:
    """A node forwarded as ``dep_results`` by a prompt/source node (see the tests above) is
    *also* listed flatly in ``state.history``. The final workflow-level rollup must count it
    once, not once directly and once again nested under the prompt node's own dep chain."""
    workflow = _workflow(
        "resolve",
        [
            ["START", "investigator"],
            ["investigator", "format_task"],
            ["format_task", "formatter"],
            ["formatter", "END"],
        ],
    )

    async def get_config(name: str) -> Any:
        return _FakeConfig(name=name)

    async def run_in_workspace(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        if config.name == "investigator":
            return RunResult(
                ok=True, text="investigation done", agent_name="investigator", input_tokens=1000, output_tokens=200
            )
        assert config.name == "formatter"
        extra_deps = kwargs.get("extra_dep_results", ())
        base = RunResult(ok=True, text="formatted", agent_name="formatter", input_tokens=50, output_tokens=10)
        return attach_dep_chain_context(base, dep_results=extra_deps, agent_name="formatter")

    async def render_prompt_node(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        return RunResult(ok=True, text=upstream_outputs.get("investigator", ""), agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=get_config,
        run_in_workspace=run_in_workspace,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"investigator": "agent", "format_task": "prompt", "formatter": "agent"},
        render_prompt_node=render_prompt_node,
    )

    assert result.ok
    assert result.total_input_tokens == 1050
    assert result.total_output_tokens == 210


async def test_a_prompt_node_with_no_renderer_provided_fails_the_workflow(tmp_path: Path) -> None:
    """Same as a source node with no fetcher (rule 4): the raised WorkflowExecutionError is
    caught by the per-node safety wrapper and surfaces as a failed terminal result, not a raise."""
    workflow = _workflow(
        "resolve", [["START", "digest_task"], ["digest_task", "slack-digest"], ["slack-digest", "END"]]
    )
    rec = _Recorder()

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"digest_task": "prompt", "slack-digest": "agent"},
    )
    assert not result.ok
    assert "digest_task" in (result.error or "")
    assert "render_prompt_node" in (result.error or "")


async def test_an_exposure_node_dispatches_the_predecessors_result(tmp_path: Path) -> None:
    workflow = _workflow(
        "digest",
        [["START", "daily-digest"], ["daily-digest", "slack_digest_exposure"], ["slack_digest_exposure", "END"]],
    )
    rec = _Recorder()
    calls: list[tuple[str, str]] = []

    async def dispatch_exposure_node(name: str, upstream_result: RunResult) -> RunResult:
        calls.append((name, upstream_result.text))
        return RunResult(ok=True, text=upstream_result.text, agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"daily-digest": "agent", "slack_digest_exposure": "exposure"},
        dispatch_exposure_node=dispatch_exposure_node,
    )

    assert result.ok
    assert rec.order == ["daily-digest"]
    assert calls == [("slack_digest_exposure", "daily-digest output")]


async def test_workflow_totals_do_not_double_count_telemetry_nested_under_an_exposure_node(
    tmp_path: Path,
) -> None:
    """An exposure node fed by an agent must not double-count the agent's tokens in the
    workflow-level rollup. Mirrors ``build_exposure_node_dispatcher``'s real fix — the exposure's
    own result carries the upstream via ``dep_results``, not a field-clone of its tokens."""
    workflow = _workflow(
        "digest",
        [["START", "daily-digest"], ["daily-digest", "slack_digest_exposure"], ["slack_digest_exposure", "END"]],
    )

    async def get_config(name: str) -> Any:
        return _FakeConfig(name=name)

    async def run_in_workspace(config: Any, prompt: str, **kwargs: Any) -> RunResult:
        return RunResult(
            ok=True, text="daily-digest output", agent_name="daily-digest", input_tokens=1000, output_tokens=200
        )

    async def dispatch_exposure_node(name: str, upstream_result: RunResult) -> RunResult:
        return attach_dep_chain_context(
            RunResult(ok=True, text=upstream_result.text, agent_name=name),
            dep_results=(upstream_result,),
            agent_name=name,
        )

    result = await execute_workflow(
        workflow,
        "go",
        get_config=get_config,
        run_in_workspace=run_in_workspace,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"daily-digest": "agent", "slack_digest_exposure": "exposure"},
        dispatch_exposure_node=dispatch_exposure_node,
    )

    assert result.ok
    assert result.total_input_tokens == 1000
    assert result.total_output_tokens == 200


async def test_an_exposure_node_with_multiple_predecessors_fails_closed(tmp_path: Path) -> None:
    """Copilot finding on PR #303: an exposure fanned in from >1 predecessor must not silently
    dispatch whichever predecessor happens to be ``predecessors[0]``."""
    workflow = _workflow(
        "digest",
        [
            ["START", "a"],
            ["START", "b"],
            ["a", "slack_digest_exposure"],
            ["b", "slack_digest_exposure"],
            ["slack_digest_exposure", "END"],
        ],
    )
    rec = _Recorder()

    async def dispatch_exposure_node(name: str, upstream_result: RunResult) -> RunResult:
        return RunResult(ok=True, text=upstream_result.text, agent_name=name)

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"a": "agent", "b": "agent", "slack_digest_exposure": "exposure"},
        dispatch_exposure_node=dispatch_exposure_node,
    )
    assert not result.ok
    assert "slack_digest_exposure" in (result.error or "")
    assert "2 predecessors" in (result.error or "")


async def test_an_exposure_node_with_no_dispatcher_provided_fails_the_workflow(tmp_path: Path) -> None:
    workflow = _workflow(
        "digest",
        [["START", "daily-digest"], ["daily-digest", "slack_digest_exposure"], ["slack_digest_exposure", "END"]],
    )
    rec = _Recorder()

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        node_kinds={"daily-digest": "agent", "slack_digest_exposure": "exposure"},
    )
    assert not result.ok
    assert "slack_digest_exposure" in (result.error or "")
    assert "dispatch_exposure_node" in (result.error or "")


def _ok(node: str, text: str | None = None, structured: Any = None) -> tuple[str, RunResult]:
    return node, RunResult(ok=True, text=text or f"{node} output", structured=structured, agent_name=node)


async def test_seed_results_resume_does_not_rerun_the_already_ran_chain(tmp_path: Path) -> None:
    """A HITL resume replays every node the pre-pause dispatch completed plus the resumed gate;
    only what comes after them runs."""
    workflow = _workflow(
        "gated",
        [["START", "fetch"], ["fetch", "gate"], ["gate", "reply"], ["reply", "END"]],
    )
    rec = _Recorder()

    result = await execute_workflow(
        workflow,
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        seed_results=[_ok("fetch", "fetched"), _ok("gate", "approved")],
    )

    assert result.ok
    assert rec.order == ["reply"]


def _fan_out_workflow() -> WorkflowResource:
    # A -> [B (gated), C] -> D
    return _workflow(
        "fan_out",
        [["START", "a"], ["a", "b"], ["a", "c"], ["b", "d"], ["c", "d"], ["d", "END"]],
    )


@pytest.mark.asyncio
async def test_resume_seeds_a_completed_fan_out_sibling(tmp_path: Path) -> None:
    """B paused while its sibling C completed in the same frontier: on resume both are seeded,
    only D runs, and D still sees C's pre-pause output."""
    rec = _Recorder()
    result = await execute_workflow(
        _fan_out_workflow(),
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        seed_results=[_ok("a"), _ok("c"), _ok("b", "b approved")],
    )

    assert result.ok, result.error
    assert rec.order == ["d"]
    assert set(rec.extra_dep_names_for("d")) == {"b", "c"}


@pytest.mark.asyncio
async def test_resume_schedules_a_not_yet_run_fan_out_sibling(tmp_path: Path) -> None:
    """C never ran before the pause: it is scheduled in the replayed frontier (no deadlock), and
    neither A nor the resumed B runs again."""
    rec = _Recorder()
    result = await execute_workflow(
        _fan_out_workflow(),
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        seed_results=[_ok("a"), _ok("b", "b approved")],
    )

    assert result.ok, result.error
    assert rec.order == ["c", "d"]


@pytest.mark.asyncio
async def test_pause_reports_the_ordered_completion_log(tmp_path: Path) -> None:
    """The executor hands the caller every node execution completed before a pause, in order,
    so a later dispatch can replay the walk to exactly that frontier."""
    rec = _Recorder(paused={"b"})
    seen: list[tuple[str, list[tuple[str, RunResult]]]] = []

    async def _on_pause(node: str, completions: list[tuple[str, RunResult]]) -> None:
        seen.append((node, completions))

    result = await execute_workflow(
        _fan_out_workflow(),
        "go",
        get_config=rec.get_config,
        run_in_workspace=rec.run,
        run_results_dir=tmp_path,
        run_id="rid",
        on_pause=_on_pause,
    )

    assert result.warning == "paused_for_approval"
    assert [(node, [n for n, _ in log]) for node, log in seen] == [("b", ["a", "c"])]


@pytest.mark.asyncio
async def test_resume_inside_a_loop_continues_from_the_paused_iteration(tmp_path: Path) -> None:
    """``left`` pauses on the loop's 2nd turn. Resuming replays turn 1 and the completed part of
    turn 2, then continues with ``join``'s 2nd execution — nothing that already ran runs again,
    and ``join`` sees the *approved* ``left`` result, not turn 1's."""
    paused_log: list[tuple[str, RunResult]] = []
    first = _Recorder(structured={"join": [{"done": False}, {"done": True}]}, pause_on={"left": 2})

    async def _on_pause(node: str, completions: list[tuple[str, RunResult]]) -> None:
        assert node == "left"
        paused_log.extend(completions)

    paused = await execute_workflow(
        _cycle_workflow(5),
        "go",
        get_config=first.get_config,
        run_in_workspace=first.run,
        run_results_dir=tmp_path,
        run_id="rid",
        on_pause=_on_pause,
    )
    assert paused.warning == "paused_for_approval"
    assert first.order == ["plan", "left", "right", "join", "plan", "left", "right"]
    assert [n for n, _ in paused_log] == ["plan", "left", "right", "join", "plan", "right"]

    resumed = _Recorder(structured={"join": {"done": True}})
    result = await execute_workflow(
        _cycle_workflow(5),
        "go",
        get_config=resumed.get_config,
        run_in_workspace=resumed.run,
        run_results_dir=tmp_path,
        run_id="rid2",
        seed_results=[*paused_log, _ok("left", "left approved")],
    )

    assert result.ok, result.error
    assert resumed.order == ["join"]
    assert "left approved" in (resumed.contexts("join")[0] or "")
    assert "plan×2" in result.footnote and "join×2" in result.footnote


@pytest.mark.asyncio
async def test_unreplayed_seeds_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """A seeded node the walk never reaches (e.g. removed from the YAML between pause and
    resume) is reported instead of being dropped silently."""
    rec = _Recorder()
    with caplog.at_level("WARNING"):
        result = await execute_workflow(
            _fan_out_workflow(),
            "go",
            get_config=rec.get_config,
            run_in_workspace=rec.run,
            run_results_dir=tmp_path,
            run_id="rid",
            seed_results=[_ok("a"), _ok("gone", "approved")],
        )

    assert result.ok, result.error
    assert rec.order == ["b", "c", "d"]
    assert "gone" in caplog.text
    assert "never replayed" in caplog.text


# --------------------------------------------------------------------------- #
# Steering stages: which agents run after another agent
# --------------------------------------------------------------------------- #


def _downstream(raw_edges: list[Any], **kinds: str) -> set[str]:
    workflow = _workflow("stages", raw_edges, max_iterations=3)
    node_kinds = {name: kinds.get(name, "agent") for name in workflow_node_names(workflow)}
    return set(downstream_agent_nodes(workflow, node_kinds=node_kinds))


def test_only_the_agents_after_the_first_stage_are_downstream() -> None:
    assert _downstream([["START", "a"], ["a", "b"], ["b", "c"]]) == {"b", "c"}


def test_parallel_entry_agents_are_all_first_stage() -> None:
    assert _downstream([["START", "a"], ["START", "b"], ["a", "c"], ["b", "c"]]) == {"c"}


def test_a_source_before_the_first_agent_does_not_make_it_downstream() -> None:
    assert _downstream([["START", "src"], ["src", "a"], ["a", "b"]], src="source") == {"b"}


def test_an_agent_after_a_prompt_node_that_follows_an_agent_is_downstream() -> None:
    assert _downstream([["START", "a"], ["a", "p"], ["p", "b"]], p="prompt") == {"b"}


def test_a_node_that_only_has_a_source_next_to_an_agent_upstream_is_downstream() -> None:
    edges = [["START", "src"], ["START", "a"], ["src", "b"], ["a", "b"]]
    assert _downstream(edges, src="source") == {"b"}


def test_every_branch_of_a_router_is_downstream_of_it() -> None:
    edges = [
        ["START", "router"],
        {"from": "router", "conditions": [{"field": "route", "op": "eq", "value": "x", "to": "a"}], "default": "b"},
    ]
    assert _downstream(edges) == {"a", "b"}


def test_a_loop_back_edge_does_not_make_the_loop_head_downstream() -> None:
    assert _downstream(_cycle_edges()) == {"left", "right", "join"}


def _cycle_edges() -> list[Any]:
    return [
        ["START", "plan"],
        ["plan", "left"],
        ["plan", "right"],
        ["left", "join"],
        ["right", "join"],
        {"from": "join", "conditions": [{"field": "done", "op": "eq", "value": False, "to": "plan"}], "default": "END"},
    ]
