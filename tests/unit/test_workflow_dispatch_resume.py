"""``run_workflow_dispatch`` end to end with only the node runner faked.

Covers the approval pause → resume round trip (pause state saved to the checkpoint backend,
loaded and replayed by the next dispatch on the thread, cleared once it no longer pauses), the
missing-pause-state failure, and the ``--skip-transformers`` / ``--expose`` dispatch flags.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from abt.artifacts import compile_manifest
from abt.checkpoint import CheckpointSpec
from abt.commands.dispatch_run import resume, workflow_phase
from abt.commands.dispatch_run.pause_state import WorkflowPauseStore
from abt.contracts.sinks import current_agent_own_turn, current_node_success_sink
from abt.contracts.types import RunResult
from abt.exceptions import RuntimeExecutionError
from abt.infra.approvals.models import Approval, ApprovalDecision
from abt.infra.approvals.resume import ResumeOutcome, ResumePhaseResult
from abt.infra.approvals.store import get_approval_store
from abt.output.sink import NullRunOutputSink
from abt.profiles.models import ProfileTarget
from abt.runtime.effective_config import get_guardrail_context

_PROFILE = ProfileTarget(
    type="anthropic",
    model_id="anthropic:claude-haiku-4-5-20251001",
    region="",
    temperature=0.0,
    max_tokens=100,
    credentials={"anthropic": {"api_key": "sk-test-dummy-not-a-real-key"}},
)
_THREAD = "t-resume"
_LOCAL_FILE_APPROVALS = (
    Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "workflow_project" / "providers" / "approvals.py"
)


def _agent(root: Path, name: str, extra: str = "") -> None:
    (root / "agents" / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: {name} node\n{extra}---\n\nSay {name}.\n", encoding="utf-8"
    )


def _project(tmp_path: Path, checkpoint_db: Path) -> Path:
    root = tmp_path / "proj"
    (root / "agents").mkdir(parents=True)
    (root / "workflows").mkdir()
    (root / "providers").mkdir()
    shutil.copy(_LOCAL_FILE_APPROVALS, root / "providers" / "approvals.py")
    (root / "abt.yaml").write_text(
        "approvals:\n  enabled: true\n  resources:\n    gate_files:\n      type: local_file\n"
        "      config:\n        dir: target/local_approvals\n",
        encoding="utf-8",
    )
    gated = f"approvals:\n  use: gate_files\ncheckpoint:\n  backend: sqlite\n  config:\n    path: {checkpoint_db}\n"
    _agent(root, "entry", gated)
    _agent(root, "ops")
    _agent(root, "sibling")
    _agent(root, "join")
    (root / "workflows" / "fanout.yaml").write_text(
        "edges:\n  - [START, entry]\n  - [entry, ops]\n  - [entry, sibling]\n"
        "  - [ops, join]\n  - [sibling, join]\n  - [join, END]\n",
        encoding="utf-8",
    )
    return root


@dataclass
class _Runner:
    """Fake ``run_in_workspace``: records nodes, pauses the named ones, fires the node sink."""

    pause: set[str] = field(default_factory=set)
    order: list[str] = field(default_factory=list)
    contexts: dict[str, str | None] = field(default_factory=dict)
    prompts: list[str] = field(default_factory=list)
    #: Whether each node's agent was built with the steering middleware.
    steering: dict[str, bool] = field(default_factory=dict)

    async def __call__(self, config: Any, prompt: str, **kwargs: Any) -> RunResult:
        name = config.name
        self.order.append(name)
        self.prompts.append(prompt)
        self.contexts[name] = kwargs.get("thread_context")
        self.steering[name] = _reads_messages(config)
        if name in self.pause:
            return RunResult(ok=False, warning="paused_for_approval", agent_name=name)
        result = RunResult(ok=True, text=f"{name} output", agent_name=name, run_id=f"rid-{name}")
        sink = current_node_success_sink.get()
        if sink is not None:
            result = await sink(result) or result
        return result


def _reads_messages(config: Any) -> bool:
    return any("steering" in entry for entry in config.middleware_declarations)


async def _dispatch(root: Path, runner: _Runner, *, workflow: str = "fanout", **kwargs: Any) -> RunResult:
    real = workflow_phase.execute_workflow

    async def _execute(*args: Any, **kw: Any) -> RunResult:
        return await real(*args, run_in_workspace=runner, **kw)

    manifest = compile_manifest(root)
    with patch.object(workflow_phase, "execute_workflow", _execute):
        return await workflow_phase.run_workflow_dispatch(
            manifest.workflows[workflow],
            manifest=manifest,
            project_root=root,
            merged_template_vars={},
            providers_dir=root / "providers",
            run_id="rid",
            profile=_PROFILE,
            publish_profile_env=False,
            show_llm_output=False,
            checkpoint_thread_id=_THREAD,
            **kwargs,
        )


def _pending_row(root: Path) -> None:
    get_approval_store(root).create(
        Approval(approval_id="ap-1", thread_id=_THREAD, workflow_name="fanout", tool_name="restart", resource_name="x")
    )


def _pause_store(db: Path) -> WorkflowPauseStore:
    return WorkflowPauseStore(
        spec=CheckpointSpec(backend="sqlite", config={"path": str(db)}), workspace_dir=None, approval_thread_id=_THREAD
    )


@pytest.mark.asyncio
async def test_pause_then_resume_replays_the_frontier_and_clears_the_state(tmp_path: Path) -> None:
    db = tmp_path / "durable" / "checkpoints.sqlite"
    root = _project(tmp_path, db)

    with patch.object(resume, "post_pending_batch_after_pause"):
        paused = await _dispatch(root, _Runner(pause={"ops"}))
    assert paused.warning == "paused"
    saved = await _pause_store(db).load(workflow="fanout")
    assert saved is not None and saved.paused_node == "ops"
    assert sorted(n for n, _ in saved.completions) == ["entry", "sibling"]

    _pending_row(root)
    approved = ResumePhaseResult(outcome=ResumeOutcome.RESUMED, resumed_count=1, resumed_output_texts=["ops done"])
    second = _Runner()
    with patch.object(resume, "maybe_run_resume_phase", return_value=approved) as resumed:
        result = await _dispatch(root, second)

    assert result.ok, result.error
    assert resumed.await_args.kwargs["selected"].name == "ops"
    assert resumed.await_args.kwargs["checkpoint_spec"].thread_id == f"{_THREAD}::ops"
    assert second.order == ["join"]
    assert "ops done" in (second.contexts["join"] or "")
    assert "sibling output" in (second.contexts["join"] or "")
    assert await _pause_store(db).load(workflow="fanout") is None


@pytest.mark.asyncio
async def test_pending_approvals_without_pause_state_fail_instead_of_resuming_the_entry(tmp_path: Path) -> None:
    db = tmp_path / "durable" / "checkpoints.sqlite"
    root = _project(tmp_path, db)
    _pending_row(root)
    runner = _Runner()

    with (
        patch.object(resume, "maybe_run_resume_phase") as resumed,
        pytest.raises(RuntimeExecutionError) as exc_info,
    ):
        await _dispatch(root, runner)

    assert exc_info.value.code == "E_WORKFLOW_RESUME_STATE_MISSING"
    resumed.assert_not_called()
    assert runner.order == []


@pytest.mark.asyncio
async def test_prompt_sent_while_approval_pending_is_saved_and_nothing_runs(tmp_path: Path) -> None:
    root = _project(tmp_path, tmp_path / "durable" / "checkpoints.sqlite")
    await _pause_store(tmp_path / "durable" / "checkpoints.sqlite").save(
        workflow="fanout", paused_node="ops", completions=[]
    )
    _pending_row(root)
    runner = _Runner()
    still_pending = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)

    with patch.object(resume, "maybe_run_resume_phase", return_value=still_pending):
        result = await _dispatch(root, runner, prompt_override="restart the fake service too")

    assert result.warning == "paused"
    assert runner.order == []
    queued = get_approval_store(root).list_pending_prompts(_THREAD)
    assert [q.prompt for q in queued] == ["restart the fake service too"]


@pytest.mark.asyncio
async def test_queued_prompts_replay_in_order_once_the_approval_resolves(tmp_path: Path) -> None:
    db = tmp_path / "durable" / "checkpoints.sqlite"
    root = _project(tmp_path, db)
    store = get_approval_store(root)
    with patch.object(resume, "post_pending_batch_after_pause"):
        await _dispatch(root, _Runner(pause={"ops"}))
    _pending_row(root)
    still_pending = ResumePhaseResult(outcome=ResumeOutcome.STILL_PENDING)
    with patch.object(resume, "maybe_run_resume_phase", return_value=still_pending):
        await _dispatch(root, _Runner(), prompt_override="first follow-up")
        await _dispatch(root, _Runner(), prompt_override="second follow-up")
    assert len(store.list_pending_prompts(_THREAD)) == 2

    async def _approve(**_: Any) -> ResumePhaseResult:
        store.update_decision("ap-1", ApprovalDecision.approved, "fake-user")
        return ResumePhaseResult(outcome=ResumeOutcome.RESUMED, resumed_count=1, resumed_output_texts=["ops done"])

    runner = _Runner()
    with patch.object(resume, "maybe_run_resume_phase", side_effect=_approve):
        result = await _dispatch(root, runner)

    assert result.ok, result.error
    assert [p for p in runner.prompts if "follow-up" in p] == ["first follow-up", "second follow-up"]
    assert store.list_pending_prompts(_THREAD) == []


@pytest.mark.asyncio
async def test_replay_that_returns_a_failure_stays_queued_without_blocking_the_rest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = get_approval_store(_project(tmp_path, tmp_path / "c.sqlite"))
    for text in ("one", "two", "three"):
        store.enqueue_pending_prompt(_THREAD, text)
    seen: list[str] = []

    async def _redispatch(prompt: str) -> RunResult:
        seen.append(prompt)
        return RunResult(ok=prompt == "two", error="provider outage")

    await resume.replay_queued_prompts(store=store, approval_thread_id=_THREAD, redispatch=_redispatch)

    assert seen == ["one", "two", "three"]
    assert [q.prompt for q in store.list_pending_prompts(_THREAD)] == ["one", "three"]
    assert "2 queued prompt(s) failed to run" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_failed_replay_puts_the_unsent_prompts_back_on_the_queue(tmp_path: Path) -> None:
    store = get_approval_store(_project(tmp_path, tmp_path / "c.sqlite"))
    for text in ("one", "two"):
        store.enqueue_pending_prompt(_THREAD, text)
    seen: list[str] = []

    async def _redispatch(prompt: str) -> None:
        seen.append(prompt)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await resume.replay_queued_prompts(store=store, approval_thread_id=_THREAD, redispatch=_redispatch)

    assert seen == ["one"]
    assert [q.prompt for q in store.list_pending_prompts(_THREAD)] == ["one", "two"]


def test_backend_without_a_prompt_queue_tells_the_sender_it_was_not_saved(capsys: pytest.CaptureFixture[str]) -> None:
    class _NoQueueStore:
        def list_pending_for_thread(self, thread_id: str) -> list[Any]:
            return []

    resume.handle_paused_for_approval(
        store=_NoQueueStore(), approval_thread_id=_THREAD, resolved_resource=None, prompt="hello"
    )

    assert "not persisted" in capsys.readouterr().err


async def _upper(result: RunResult, **_: Any) -> RunResult:
    return RunResult(ok=True, text=(result.text or "").upper(), agent_name=result.agent_name, run_id=result.run_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("skip", [False, True])
async def test_skip_transformers_keeps_node_output_untransformed(tmp_path: Path, skip: bool) -> None:
    root = _project(tmp_path, tmp_path / "c.sqlite")
    with patch("abt.exposures.firing.on_node_success", _upper):
        result = await _dispatch(root, _Runner(), skip_transformers=skip)
    assert result.ok, result.error
    assert result.text == ("join output" if skip else "JOIN OUTPUT")


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_exposures", [False, True])
async def test_expose_dispatches_the_terminal_result(tmp_path: Path, skip_exposures: bool) -> None:
    root = _project(tmp_path, tmp_path / "c.sqlite")
    with patch("abt.commands.dispatch_run.exposure_dispatch.dispatch_exposures") as dispatched:
        result = await _dispatch(root, _Runner(), expose_raw="slack:C123", skip_exposures=skip_exposures)
    assert result.ok, result.error
    if skip_exposures:
        dispatched.assert_not_called()
    else:
        dispatched.assert_awaited_once()
        assert dispatched.await_args.args[1].text == "join output"


class _StopRecorder(NullRunOutputSink):
    def __init__(self) -> None:
        self.stops = 0

    def stop_stream(self, markdown_text: str | None = None) -> None:
        self.stops += 1


@pytest.mark.asyncio
async def test_dispatch_stops_the_progress_sink_it_created_before_returning(tmp_path: Path) -> None:
    """A live table left open prints its last rows after the answer and after any error."""
    root = _project(tmp_path, tmp_path / "durable" / "checkpoints.sqlite")
    created = _StopRecorder()
    with patch("abt.output.sink.create_default_run_output_sink", return_value=created):
        result = await _dispatch(root, _Runner())
    assert result.ok, result.error
    assert created.stops == 1


@pytest.mark.asyncio
async def test_dispatch_stops_its_progress_sink_when_a_node_fails(tmp_path: Path) -> None:
    root = _project(tmp_path, tmp_path / "durable" / "checkpoints.sqlite")
    created = _StopRecorder()

    class _Boom(_Runner):
        async def __call__(self, config: Any, prompt: str, **kwargs: Any) -> RunResult:
            raise RuntimeError("node blew up")

    with patch("abt.output.sink.create_default_run_output_sink", return_value=created):
        result = await _dispatch(root, _Boom())
    assert not result.ok and "node blew up" in (result.error or "")
    assert created.stops == 1


@pytest.mark.asyncio
async def test_dispatch_leaves_a_caller_owned_progress_sink_running(tmp_path: Path) -> None:
    root = _project(tmp_path, tmp_path / "durable" / "checkpoints.sqlite")
    theirs = _StopRecorder()
    result = await _dispatch(root, _Runner(), output_sink=theirs)
    assert result.ok, result.error
    assert theirs.stops == 0


@pytest.mark.asyncio
async def test_a_failure_resolving_the_steering_middleware_leaves_no_run_state_bound(tmp_path: Path) -> None:
    root = _project(tmp_path, tmp_path / "durable" / "checkpoints.sqlite")

    with (
        patch.object(workflow_phase, "_workflow_declares_steering", side_effect=ValueError("unset env var")),
        pytest.raises(ValueError, match="unset env var"),
    ):
        await _dispatch(root, _Runner())

    assert current_node_success_sink.get() is None
    assert current_agent_own_turn.get() is None


def test_an_agent_whose_middleware_cannot_be_resolved_does_not_stop_the_steering_check() -> None:
    manifest: Any = SimpleNamespace(
        agents={"broken": "broken", "steered": "steered"},
        project_config=SimpleNamespace(for_agent=lambda name: {}),
    )

    def declarations(node: str, _config: Any) -> list[dict[str, Any]]:
        if node == "broken":
            raise ValueError("unset env var")
        return [{"steering": {}}]

    with (
        patch("abt.artifacts.resource_to_node", side_effect=lambda resource, _root: resource),
        patch("abt.runtime.agent_build.agent_config._resolve_middleware_declarations", side_effect=declarations),
    ):
        assert workflow_phase._workflow_declares_steering(manifest, ["broken", "steered"], {}, Path("."))
        assert not workflow_phase._workflow_declares_steering(manifest, ["broken"], {}, Path("."))


def test_the_workflow_opens_for_steering_only_when_an_agent_that_reads_messages_runs() -> None:
    manifest: Any = SimpleNamespace(
        agents={"first": "first", "later": "later"},
        project_config=SimpleNamespace(for_agent=lambda name: {}),
    )
    seen: list[tuple[str, bool]] = []

    def declarations(node: str, _config: Any) -> list[dict[str, Any]]:
        ctx = get_guardrail_context()
        seen.append((node, bool(ctx and ctx.downstream_stage)))
        return [] if ctx and ctx.downstream_stage else [{"steering": {}}]

    with (
        patch("abt.artifacts.resource_to_node", side_effect=lambda resource, _root: resource),
        patch("abt.runtime.agent_build.agent_config._resolve_middleware_declarations", side_effect=declarations),
    ):
        assert workflow_phase._workflow_declares_steering(
            manifest, ["first", "later"], {}, Path("."), downstream=frozenset({"later"})
        )
        assert not workflow_phase._workflow_declares_steering(
            manifest, ["later"], {}, Path("."), downstream=frozenset({"later"})
        )
    assert ("later", True) in seen and ("first", False) in seen


@pytest.mark.asyncio
async def test_agents_that_run_after_another_agent_and_their_subagents_start_without_steering(tmp_path: Path) -> None:
    from abt.runtime.agent_build import delegation_graph

    root = tmp_path / "proj"
    (root / "agents").mkdir(parents=True)
    (root / "workflows").mkdir()
    delegates = "subagents: [helper]\n"
    _agent(root, "first", delegates)
    _agent(root, "later", delegates)
    _agent(root, "opted-in", "middleware:\n  - steering\n" + delegates)
    _agent(root, "helper")
    (root / "workflows" / "staged.yaml").write_text(
        "edges:\n  - [START, first]\n  - [first, later]\n  - [later, opted-in]\n  - [opted-in, END]\n",
        encoding="utf-8",
    )
    runner = _Runner()
    helper_steering: list[bool] = []
    real_resolve = delegation_graph._resolve_middleware_declarations

    def spy(node: Any, project_config: Any) -> Any:
        declarations = real_resolve(node, project_config)
        if node.name == "helper":
            helper_steering.append(any("steering" in entry for entry in declarations))
        return declarations

    with patch.object(delegation_graph, "_resolve_middleware_declarations", spy):
        result = await _dispatch(root, runner, workflow="staged")

    assert result.ok, result.error
    assert runner.steering == {"first": True, "later": False, "opted-in": True}
    # The same subagent follows the stage of the agent that delegates to it, including an opt-in.
    assert helper_steering == [True, False, True]
