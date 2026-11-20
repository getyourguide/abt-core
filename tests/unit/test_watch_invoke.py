"""Agent invoke API on ``abt watch consume --serve-api``: wire, backend, worker side, and the HTTP app."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fakeredis.aioredis as fakeredis_aioredis
import httpx
import orjson
import pytest

from abt.exceptions import AbtError
from abt.watch import http_app
from abt.watch.dispatcher import RunDeferred
from abt.watch.invoke import (
    _FINISH_ATTEMPTS,
    AgentInvoker,
    InvokeBusy,
    InvokeOutcome,
    InvokeUnavailable,
    QueueInvokeBackend,
    RunTimedOut,
    execute_invocation,
)
from abt.watch.models import KIND_AGENT, DispatchRequest
from abt.watch.run_store import IdempotencyConflict, RedisRunStore

_AUTH = {"Authorization": "Bearer tok"}


class _FakeInvoker:
    """Stands in for AgentInvoker: ``pub`` is the only public agent; no compile, no LLM."""

    def __init__(self, outcome: InvokeOutcome | Exception | None = None) -> None:
        self.outcome = outcome or InvokeOutcome(ok=True, output="done", tokens_in=3, tokens_out=4)
        self.public = {"pub"}
        self.settable_vars = {"customer", "language"}
        self.not_ready = False
        self.runs: list[tuple[str, str]] = []
        self.run_vars: list[dict[str, str] | None] = []

    async def ensure_ready(self) -> None:
        if self.not_ready:
            raise RuntimeError("compile failed: /private/path/profiles.yaml missing")

    async def is_public(self, name: str) -> bool:
        return name in self.public

    def check_vars(self, name: str, template_vars: dict[str, str]) -> None:
        if set(template_vars) - self.settable_vars:
            raise AbtError("unknown vars", code="E_INVOKE_VARS_UNKNOWN")

    async def run(self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None) -> InvokeOutcome:
        self.runs.append((name, input_text))
        self.run_vars.append(template_vars)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _FakeQueue:
    def __init__(self) -> None:
        self.wires: list[dict[str, Any]] = []
        self.fail = False
        self.queue_lag: int | Exception | None = 0

    async def lag(self) -> int | None:
        if isinstance(self.queue_lag, Exception):
            raise self.queue_lag
        return self.queue_lag

    async def publish(self, wire: dict[str, Any]) -> str:
        if self.fail:
            raise ConnectionError("redis is down")
        self.wires.append(wire)
        return f"{len(self.wires)}-0"


def _manifest(*, agents: dict[str, Any] | None = None, on_start: tuple[str, ...] = (), on_end: tuple[str, ...] = ()):
    lifecycle = SimpleNamespace(on_start=list(on_start), on_end=list(on_end))
    return SimpleNamespace(
        agents=agents or {},
        tools={},
        project_config=SimpleNamespace(handlers=SimpleNamespace(run_lifecycle=lifecycle, fail_fast=False)),
    )


def _health() -> tuple[int, dict[str, Any]]:
    return 200, {"healthy": True}


@pytest.fixture
async def redis_client():
    client = fakeredis_aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def store(redis_client) -> RedisRunStore:
    return RedisRunStore(redis_client)


@pytest.fixture
def queue() -> _FakeQueue:
    return _FakeQueue()


@pytest.fixture
def invoker() -> _FakeInvoker:
    return _FakeInvoker()


@pytest.fixture
def backend(store: RedisRunStore, queue: _FakeQueue, invoker: _FakeInvoker) -> QueueInvokeBackend:
    return QueueInvokeBackend(store, queue, invoker)


def _client(backend: QueueInvokeBackend, *, auth_token: str | None = "tok", allow_unauthenticated: bool = False):
    app = http_app.create_watch_app(
        _health,
        backend=backend,
        auth_token=auth_token,
        allow_unauthenticated=allow_unauthenticated,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker")


# --- wire ------------------------------------------------------------------------------------


def test_agent_request_round_trips_without_a_selector() -> None:
    """A worker predating this kind rejects a request with no ``selector``; with one it would run the agent as a workflow."""
    request = DispatchRequest(selector="pub", kind=KIND_AGENT, run_id="r1", input_text="hello")

    wire = request.to_wire()
    parsed = DispatchRequest.from_wire(wire, entry_id="9-0", delivery_count=2)

    assert "selector" not in wire
    assert (parsed.kind, parsed.selector, parsed.run_id, parsed.input_text) == (KIND_AGENT, "pub", "r1", "hello")
    assert (parsed.dedup_key, parsed.entry_id, parsed.delivery_count) == ("r1", "9-0", 2)


def test_dispatch_wire_is_unchanged_by_the_agent_kind() -> None:
    wire = DispatchRequest(selector="wf", vars={"a": "b"}, dedup_key="d").to_wire()

    assert wire == {"v": 1, "selector": "wf", "vars": {"a": "b"}, "dedup_key": "d", "event": {}}
    assert DispatchRequest.from_wire(wire).kind == "dispatch"


@pytest.mark.parametrize(
    "wire",
    [
        {"kind": "agent", "run_id": "r1", "input": "x"},
        {"kind": "agent", "agent": "pub", "input": "x"},
        {"kind": "mystery", "selector": "wf"},
    ],
)
def test_malformed_or_unknown_kinds_are_rejected(wire: dict[str, Any]) -> None:
    with pytest.raises(AbtError):
        DispatchRequest.from_wire(wire)


# --- submit side -----------------------------------------------------------------------------


async def test_submit_records_the_run_and_enqueues_an_agent_request(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore
) -> None:
    run_id = await backend.submit("pub", "hello", None)

    assert run_id is not None
    assert (await store.get(run_id))["status"] == "queued"
    assert queue.wires == [{"v": 1, "kind": "agent", "agent": "pub", "run_id": run_id, "input": "hello"}]


async def test_submit_refuses_private_and_unknown_agents_without_touching_the_store(
    backend: QueueInvokeBackend, queue: _FakeQueue, redis_client
) -> None:
    assert await backend.submit("private", "x", None) is None

    assert queue.wires == []
    assert [k async for k in redis_client.scan_iter("abt:run:*")] == []


async def test_a_repeated_idempotency_key_enqueues_once(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    first = await backend.submit("pub", "hello", "k")
    second = await backend.submit("pub", "hello", "k")

    assert first == second
    assert len(queue.wires) == 1


async def test_a_failed_enqueue_keeps_the_run_so_the_retry_publishes_it_at_once(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore
) -> None:
    queue.fail = True
    with pytest.raises(InvokeUnavailable):
        await backend.submit("pub", "hello", "k")
    queue.fail = False

    run_id = await backend.submit("pub", "hello", "k")  # no waiting: the run was never published

    assert [w["run_id"] for w in queue.wires] == [run_id]
    assert (await store.get(run_id))["published_at"] is not None


async def test_a_concurrent_caller_handed_the_run_id_of_a_failed_enqueue_never_gets_a_404(
    store: RedisRunStore, invoker: _FakeInvoker
) -> None:
    """Replica A records the run and its publish fails; replica B, same key, is handed that run id in the meantime.
    A must not discard the run on failure, or B's caller would poll a run that no longer exists."""
    publish_started = asyncio.Event()
    release = asyncio.Event()
    published: list[dict[str, Any]] = []

    class _SlowThenFailingQueue(_FakeQueue):
        async def publish(self, wire: dict[str, Any]) -> str:
            if not published and not publish_started.is_set():
                publish_started.set()
                await release.wait()
                raise ConnectionError("redis blip")
            published.append(wire)
            return "1-0"

    queue = _SlowThenFailingQueue()
    replica_a = QueueInvokeBackend(store, queue, invoker)
    replica_b = QueueInvokeBackend(store, queue, invoker)

    task_a = asyncio.create_task(replica_a.submit("pub", "hello", "k"))
    await publish_started.wait()
    run_id_b = await replica_b.submit("pub", "hello", "k")  # same key, while A's publish is in flight
    release.set()
    with pytest.raises(InvokeUnavailable):
        await task_a

    assert await replica_b.get("pub", run_id_b) is not None  # the run B's caller was handed still exists
    assert await store.lookup("pub", "hello", "k") == run_id_b
    assert [w["run_id"] for w in published] == [run_id_b]  # and B's retry path got it onto the queue


async def test_a_retry_after_the_enqueue_and_its_cleanup_both_failed_still_gets_published(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    """Redis down for the whole request: nothing could be undone, and nothing needs to be."""
    queue.fail = True
    with pytest.raises(InvokeUnavailable):
        await backend.submit("pub", "hello", "k")
    with pytest.raises(InvokeUnavailable):  # still down on the retry: the republish claim is released again
        await backend.submit("pub", "hello", "k")
    queue.fail = False

    run_id = await backend.submit("pub", "hello", "k")

    assert [w["run_id"] for w in queue.wires] == [run_id]


async def test_a_burst_of_retries_of_an_unpublished_run_publishes_it_once_per_window(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    queue.fail = True
    with pytest.raises(InvokeUnavailable):
        await backend.submit("pub", "hello", "k")
    queue.fail = False

    ids = await asyncio.gather(*(backend.submit("pub", "hello", "k") for _ in range(30)))

    assert len(set(ids)) == 1
    assert len(queue.wires) == 1


async def test_store_outage_is_reported_as_unavailable(
    store: RedisRunStore, queue: _FakeQueue, invoker: _FakeInvoker, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(store, "create", down)
    monkeypatch.setattr(store, "get", down)
    backend = QueueInvokeBackend(store, queue, invoker)

    with pytest.raises(InvokeUnavailable):
        await backend.submit("pub", "hello", None)
    with pytest.raises(InvokeUnavailable):
        await backend.get("pub", uuid.uuid4().hex)


async def test_get_hides_runs_of_other_agents_and_internal_fields(backend: QueueInvokeBackend) -> None:
    run_id = await backend.submit("pub", "hello", None)

    assert await backend.get("other", run_id) is None
    assert await backend.get("pub", "unknown") is None
    assert set(await backend.get("pub", run_id)) == {
        "run_id",
        "status",
        "output",
        "output_truncated",
        "cancel_requested",
        "ok",
        "tokens_in",
        "tokens_out",
        "error",
        "created_at",
        "updated_at",
        "stalled",
    }


# --- worker side -----------------------------------------------------------------------------


def _agent_request(run_id: str, *, delivery_count: int = 1, agent: str = "pub") -> DispatchRequest:
    return DispatchRequest(
        selector=agent, kind=KIND_AGENT, run_id=run_id, input_text="hello", delivery_count=delivery_count
    )


async def test_execute_records_a_successful_run(store: RedisRunStore, invoker: _FakeInvoker) -> None:
    run_id, _ = await store.create("pub", "hello", None)

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert invoker.runs == [("pub", "hello")]
    assert (record["status"], record["ok"], record["output"], record["tokens_in"], record["tokens_out"]) == (
        "succeeded",
        True,
        "done",
        3,
        4,
    )


async def test_an_agent_that_fails_is_a_recorded_failure_not_an_exception(store: RedisRunStore) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    invoker = _FakeInvoker(InvokeOutcome(ok=False, output="partial", error="budget exceeded"))

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert (record["status"], record["error"]) == ("failed", "budget exceeded")


async def test_an_exception_while_running_is_a_recorded_failure(store: RedisRunStore) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    invoker = _FakeInvoker(RuntimeError("model unreachable"))

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert record["status"] == "failed"
    assert "RuntimeError: model unreachable" in record["error"]


async def test_a_secret_in_the_exception_never_reaches_the_polled_error(store: RedisRunStore) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    leaked = "xoxb-1234567890-ABCDEFGHIJ"
    invoker = _FakeInvoker(RuntimeError(f"slack rejected {leaked}"))

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert record["status"] == "failed"
    assert leaked not in record["error"]
    assert "RuntimeError: slack rejected" in record["error"]


async def test_a_secret_in_a_returned_failure_never_reaches_the_polled_error(store: RedisRunStore) -> None:
    """A provider error comes back in the outcome, not as an exception."""
    run_id, _ = await store.create("pub", "hello", None)
    leaked = "xoxb-1234567890-ABCDEFGHIJ"
    invoker = _FakeInvoker(InvokeOutcome(ok=False, error=f"slack rejected {leaked}"))

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert record["status"] == "failed"
    assert leaked not in record["error"]
    assert "slack rejected" in record["error"]


async def test_the_store_redacts_an_error_whoever_records_it(store: RedisRunStore) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    leaked = "xoxb-1234567890-ABCDEFGHIJ"

    await store.finish(run_id, ok=False, output=None, tokens_in=0, tokens_out=0, error=f"slack rejected {leaked}")

    record = await store.get(run_id)
    assert leaked not in record["error"]


async def test_access_is_rechecked_at_execute_time(store: RedisRunStore, invoker: _FakeInvoker) -> None:
    """The request crossed a queue; the agent may have stopped being public in a newer deploy."""
    run_id, _ = await store.create("secret", "hello", None)

    await execute_invocation(store, invoker, _agent_request(run_id, agent="secret"))

    record = await store.get(run_id)
    assert invoker.runs == []
    assert (record["status"], "access: public" in record["error"]) == ("failed", True)


async def test_a_run_another_worker_is_executing_is_deferred_not_run_twice(
    store: RedisRunStore, invoker: _FakeInvoker
) -> None:
    """--acks-late redelivers an entry whose first worker is still alive: the entry must stay pending, not run again."""
    run_id, _ = await store.create("pub", "hello", None)
    await store.claim(run_id, "the-other-worker", agent="pub")

    with pytest.raises(RunDeferred):
        await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert invoker.runs == []
    assert (await store.get(run_id))["status"] == "running"


async def test_a_redelivery_after_a_worker_died_runs_the_agent(
    store: RedisRunStore, invoker: _FakeInvoker, redis_client
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    await store.claim(run_id, "the-dead-worker", agent="pub")
    await redis_client.delete(f"abt:runlease:{run_id}")  # its lease lapsed: nobody is renewing it

    await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert invoker.runs == [("pub", "hello")]
    assert (await store.get(run_id))["status"] == "succeeded"


async def test_a_finished_run_is_not_rerun_even_on_redelivery(store: RedisRunStore, invoker: _FakeInvoker) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    await execute_invocation(store, invoker, _agent_request(run_id))

    await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=3))

    assert len(invoker.runs) == 1


async def test_agent_invoker_activates_only_the_invoked_agents_scope(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrelated agent elsewhere in the manifest with a broken credential must not block this invoke."""
    scope_calls: list[list[str] | None] = []
    activations: list[dict[str, Any]] = []

    def fake_scope(manifest: object, root: object, *, agent_names: list[str] | None = None) -> SimpleNamespace:
        scope_calls.append(list(agent_names) if agent_names is not None else None)
        return SimpleNamespace(credential_namespaces=frozenset({"only-what-x-needs"}), env_var_names=frozenset())

    monkeypatch.setattr("abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest", fake_scope)
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: activations.append(kw))

    async def run_by_name(name: str, text: str, *, final_response: bool = False, **_kw: Any) -> SimpleNamespace:
        return SimpleNamespace(text="ok", ok=True, input_tokens=1, output_tokens=2, error=None)

    invoker = AgentInvoker(tmp_path)
    invoker._tool = SimpleNamespace(run_by_name=run_by_name)
    invoker._manifest = _manifest()

    outcome = await invoker.run("x", "hello")

    assert scope_calls == [["x"]]
    assert [(a["required_namespaces"], a["required_env_vars"]) for a in activations] == [
        (frozenset({"only-what-x-needs"}), frozenset())
    ]
    assert outcome == InvokeOutcome(ok=True, output="ok", tokens_in=1, tokens_out=2, error=None)


async def test_agent_invoker_runs_inside_the_agents_guardrail_context(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`abt.yaml` `agents.<name>.config` overrides only apply when the guardrail context names the agent."""
    from abt.runtime.effective_config import get_guardrail_context

    seen: list[Any] = []

    async def run_by_name(name: str, text: str, *, final_response: bool = False, **_kw: Any) -> SimpleNamespace:
        seen.append(get_guardrail_context())
        return SimpleNamespace(text="ok", ok=True, input_tokens=0, output_tokens=0, error=None)

    monkeypatch.setattr(
        "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
        lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
    )
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: None)
    invoker = AgentInvoker(tmp_path)
    invoker._tool = SimpleNamespace(run_by_name=run_by_name)
    invoker._manifest = _manifest()

    await invoker.run("x", "hello")

    assert [c.agent_name for c in seen] == ["x"]
    assert get_guardrail_context() is None


async def test_agent_invoker_fires_run_lifecycle_handlers_once_around_the_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit handlers (`config.handlers.run_lifecycle`) see every agent run, including remote ones."""
    events: list[tuple[str, str]] = []
    run_ids: list[str] = []

    async def fake_dispatch(*, event: str, status: str, run_id: str, **_k: Any) -> tuple[()]:
        events.append((event, status))
        run_ids.append(run_id)
        return ()

    async def run_by_name(name: str, text: str, *, final_response: bool = False, run_id: str | None = None):
        run_ids.append(run_id or "")
        return SimpleNamespace(text="ok", ok=True, input_tokens=0, output_tokens=0, error=None)

    monkeypatch.setattr("abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers", fake_dispatch)
    monkeypatch.setattr(
        "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
        lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
    )
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: None)
    invoker = AgentInvoker(tmp_path)
    invoker._tool = SimpleNamespace(run_by_name=run_by_name)
    invoker._manifest = _manifest(on_start=("audit",), on_end=("audit",))

    await invoker.run("x", "hello")

    assert events == [("on_start", "ok"), ("on_end", "ok")]
    assert len(set(run_ids)) == 1 and run_ids[0].startswith("run_x_")


async def test_a_cancelled_run_still_gets_its_run_lifecycle_end_handler(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Audit handlers pair every start with an end, a cancel included (reported as failed: there is no result)."""
    events: list[tuple[str, str]] = []
    started = asyncio.Event()

    async def fake_dispatch(*, event: str, status: str, **_k: Any) -> tuple[()]:
        events.append((event, status))
        return ()

    async def run_by_name(name: str, text: str, **_k: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("abt.commands._run_lifecycle.dispatch_run_lifecycle_handlers", fake_dispatch)
    monkeypatch.setattr(
        "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
        lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
    )
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: None)
    invoker = AgentInvoker(tmp_path)
    invoker._tool = SimpleNamespace(run_by_name=run_by_name)
    invoker._manifest = _manifest(on_start=("audit",), on_end=("audit",))
    task = asyncio.create_task(invoker.run("x", "hello"))
    await asyncio.wait_for(started.wait(), timeout=5)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert events == [("on_start", "ok"), ("on_end", "failed")]


async def test_agent_invoker_public_gate_reads_the_manifest(tmp_path: Any) -> None:
    invoker = AgentInvoker(tmp_path)
    invoker._tool = object()
    invoker._manifest = _manifest(
        agents={"open": SimpleNamespace(access="public"), "closed": SimpleNamespace(access="private")}
    )

    assert [await invoker.is_public(n) for n in ("open", "closed", "missing")] == [True, False, False]


class _ToolSpy:
    """Records how AgentInvoker builds and activates the project, without compiling or calling a model."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tool_kwargs: dict[str, Any] = {}
        self.activations: list[dict[str, Any]] = []
        spy = self

        class _Tool:
            def __init__(self, root: Any, **kwargs: Any) -> None:
                spy.tool_kwargs = kwargs

            async def run_by_name(
                self, name: str, text: str, *, final_response: bool = False, **_kw: Any
            ) -> SimpleNamespace:
                return SimpleNamespace(text="ok", ok=True, input_tokens=0, output_tokens=0, error=None)

        manifest = _manifest()
        monkeypatch.setattr("abt.AgentBuildTool", _Tool)
        monkeypatch.setattr("abt.artifacts.compile_manifest", lambda *a, **k: manifest)
        monkeypatch.setattr(
            "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
            lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
        )
        monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: spy.activations.append(kw))


async def test_agent_invoker_runs_under_the_workers_target_and_profiles_dir(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`consume --target prod` must not be silently ignored by invoked runs (they would use the default target)."""
    from abt.watch.runner import ProfileSelection

    spy = _ToolSpy(monkeypatch)
    invoker = AgentInvoker(tmp_path, ProfileSelection(target="prod", profiles_dir="cfg"))

    await invoker.run("x", "hello")

    assert (spy.tool_kwargs["target"], spy.tool_kwargs["profiles_dir"]) == ("prod", "cfg")
    assert (spy.activations[0]["target"], spy.activations[0]["profiles_dir"]) == ("prod", "cfg")


async def test_agent_invoker_reuses_an_inline_profile_when_no_profiles_yaml_exists(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SDK deployments activate an inline profile and have no profiles.yaml on disk; re-activating from disk fails."""
    from abt.profiles import _context as profile_context
    from abt.watch.runner import ProfileSelection

    spy = _ToolSpy(monkeypatch)
    inline = object()
    token = profile_context._active_profile.set(inline)
    try:
        await AgentInvoker(tmp_path, ProfileSelection()).run("x", "hello")
    finally:
        profile_context._active_profile.reset(token)

    assert spy.tool_kwargs["profile"] is inline
    assert spy.activations[0]["profile"] is inline


async def test_a_source_reference_in_the_input_is_400_and_creates_no_run(
    backend: QueueInvokeBackend, queue: _FakeQueue, redis_client
) -> None:
    """Sources only resolve inside a workflow; sending the raw template to the model would be a silent mistake."""
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "alert: {{ source('slack_thread') }}"}, headers=_AUTH
    )

    assert r.status_code == 400
    assert r.json()["code"] == "E_PROMPT_UNRESOLVED_WORKFLOW_REF"
    assert queue.wires == []
    assert [k async for k in redis_client.scan_iter("abt:run:*")] == []


async def test_plain_text_and_var_like_text_are_passed_through_literally(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    """The input is literal text: nothing in it is rendered or looked up."""
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "team={{ var('team') }} table=fact_booking"}, headers=_AUTH
    )

    assert r.status_code == 202
    assert queue.wires[0]["input"] == "team={{ var('team') }} table=fact_booking"


async def test_an_oversized_input_is_413(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "x" * (http_app.MAX_INPUT_CHARS + 1)}, headers=_AUTH
    )

    assert r.status_code == 413
    assert queue.wires == []


async def test_unavailable_errors_do_not_leak_internals(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("Error connecting to redis.internal.example:6379")

    monkeypatch.setattr(store, "create", down)

    r = await _client(backend).post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)

    assert r.status_code == 503
    assert "redis.internal" not in r.text


# --- HTTP app: two replicas over one Redis -----------------------------------------------------


async def test_a_run_submitted_on_one_replica_is_readable_on_another(redis_client, queue: _FakeQueue) -> None:
    """The reason this exists: POST through one pod, a different pod executes, GET through a third."""
    invoker = _FakeInvoker()
    replica_a = _client(QueueInvokeBackend(RedisRunStore(redis_client), queue, invoker))
    replica_b = _client(QueueInvokeBackend(RedisRunStore(redis_client), queue, invoker))

    posted = await replica_a.post("/api/agents/pub/invoke", json={"input": "hello"}, headers=_AUTH)
    assert posted.status_code == 202
    url = posted.json()["status_url"]
    assert (await replica_b.get(url, headers=_AUTH)).json()["status"] == "queued"

    worker_store = RedisRunStore(redis_client)
    request = DispatchRequest.from_wire(queue.wires[0])
    await execute_invocation(worker_store, invoker, request)

    final = (await replica_b.get(url, headers=_AUTH)).json()
    assert (final["status"], final["output"], final["ok"], final["tokens_in"], final["tokens_out"]) == (
        "succeeded",
        "done",
        True,
        3,
        4,
    )


async def test_the_same_idempotency_key_returns_the_same_run_across_replicas(redis_client, queue: _FakeQueue) -> None:
    invoker = _FakeInvoker()
    replica_a = _client(QueueInvokeBackend(RedisRunStore(redis_client), queue, invoker))
    replica_b = _client(QueueInvokeBackend(RedisRunStore(redis_client), queue, invoker))
    body = {"input": "hello", "idempotency_key": "k"}

    first = await replica_a.post("/api/agents/pub/invoke", json=body, headers=_AUTH)
    second = await replica_b.post("/api/agents/pub/invoke", json=body, headers=_AUTH)

    assert first.json() == second.json()
    assert len(queue.wires) == 1


async def test_reusing_a_key_with_another_input_is_422(backend: QueueInvokeBackend) -> None:
    client = _client(backend)
    await client.post("/api/agents/pub/invoke", json={"input": "a", "idempotency_key": "k"}, headers=_AUTH)

    r = await client.post("/api/agents/pub/invoke", json={"input": "b", "idempotency_key": "k"}, headers=_AUTH)

    assert r.status_code == 422
    assert r.json()["code"] == "E_IDEMPOTENCY_KEY_REUSED"


async def test_private_or_unknown_agent_is_403(backend: QueueInvokeBackend) -> None:
    r = await _client(backend).post("/api/agents/private/invoke", json={"input": "x"}, headers=_AUTH)

    assert r.status_code == 403
    assert r.json()["code"] == "E_LOOM_ACCESS_DENIED"


async def test_backend_outage_is_503_with_retry_after(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    queue.fail = True

    r = await _client(backend).post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)

    assert r.status_code == 503
    assert r.headers["retry-after"] == "5"


async def test_requests_without_the_bearer_token_are_401(backend: QueueInvokeBackend) -> None:
    client = _client(backend)

    assert (await client.post("/api/agents/pub/invoke", json={"input": "x"})).status_code == 401
    assert (await client.get("/api/agents/pub/runs/r1", headers={"Authorization": "Bearer WRONG"})).status_code == 401


async def test_polling_an_unknown_run_or_another_agents_run_is_404(backend: QueueInvokeBackend) -> None:
    client = _client(backend)
    posted = await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)
    run_id = posted.json()["run_id"]

    assert (await client.get("/api/agents/pub/runs/nope", headers=_AUTH)).status_code == 404
    assert (await client.get(f"/api/agents/other/runs/{run_id}", headers=_AUTH)).status_code == 404


async def test_bad_bodies_are_400(backend: QueueInvokeBackend) -> None:
    client = _client(backend)

    assert (await client.post("/api/agents/pub/invoke", json={"input": 123}, headers=_AUTH)).status_code == 400
    assert (
        await client.post("/api/agents/pub/invoke", json={"input": "ok", "idempotency_key": ["x"]}, headers=_AUTH)
    ).status_code == 400
    too_long = {"input": "ok", "idempotency_key": "k" * 257}
    assert (await client.post("/api/agents/pub/invoke", json=too_long, headers=_AUTH)).status_code == 400


async def test_health_is_served_on_health_and_root_only(backend: QueueInvokeBackend) -> None:
    client = _client(backend)

    assert (await client.get("/health")).json() == {"healthy": True}
    assert (await client.get("/")).json() == {"healthy": True}
    assert (await client.get("/elsewhere")).status_code == 404


async def test_the_app_refuses_to_start_without_a_token_unless_explicitly_waived(backend: QueueInvokeBackend) -> None:
    with pytest.raises(ValueError, match="token"):
        _client(backend, auth_token=None)

    open_client = _client(backend, auth_token=None, allow_unauthenticated=True)
    assert (await open_client.post("/api/agents/pub/invoke", json={"input": "x"})).status_code == 202


async def test_serving_leaves_the_services_signal_handlers_alone(backend: QueueInvokeBackend) -> None:
    """uvicorn would otherwise take SIGTERM and close the port before in-flight runs drain."""
    import signal

    before = signal.getsignal(signal.SIGTERM)
    app = http_app.create_watch_app(_health, backend=backend, auth_token="tok")
    server = http_app.AsgiServer(app, 0)
    await asyncio.wait_for(server.start(), timeout=10)
    try:
        assert signal.getsignal(signal.SIGTERM) is before
    finally:
        await server.stop(timeout=10)


async def test_the_server_reports_the_port_it_bound_and_stops_cleanly(backend: QueueInvokeBackend) -> None:
    app = http_app.create_watch_app(_health, backend=backend, auth_token="tok")
    server = http_app.AsgiServer(app, 0)
    await asyncio.wait_for(server.start(), timeout=10)

    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as c:
        assert (await c.get("/health")).json() == {"healthy": True}
    await server.stop(timeout=10)

    with pytest.raises(httpx.ConnectError):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.port}") as c:
            await c.get("/health")


async def test_a_taken_port_is_a_startup_error_from_the_server_itself(backend: QueueInvokeBackend) -> None:
    import socket

    app = http_app.create_watch_app(_health, backend=backend, auth_token="tok")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        server = http_app.AsgiServer(app, taken.getsockname()[1], host="127.0.0.1")

        with pytest.raises(RuntimeError, match="could not start the HTTP server"):
            await asyncio.wait_for(server.start(), timeout=10)


# --- review hardening ------------------------------------------------------------------------


async def test_a_non_ascii_authorization_header_is_401_not_500(backend: QueueInvokeBackend) -> None:
    """compare_digest raises TypeError on non-ASCII str: an unauthenticated 500 for anyone who can reach the port."""
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "x"}, headers={"Authorization": b"Bearer t\xffk"}
    )

    assert r.status_code == 401


async def test_text_with_stray_template_braces_is_accepted_verbatim(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    """Alert text, logs and Helm/Go templates are common inputs and are not Jinja to resolve."""
    for text in ("Error in template: {{ foo", "{% if x", "{# note", "call source( with {{ broken"):
        r = await _client(backend).post("/api/agents/pub/invoke", json={"input": text}, headers=_AUTH)

        assert r.status_code == 202, text
    assert [w["input"] for w in queue.wires][-1] == "call source( with {{ broken"


async def test_a_run_id_that_this_api_did_not_mint_is_404_even_if_it_names_another_key(
    backend: QueueInvokeBackend,
) -> None:
    client = _client(backend)
    await client.post("/api/agents/pub/invoke", json={"input": "x", "idempotency_key": "k"}, headers=_AUTH)

    for bad in ("idem:pub:" + "a" * 64, "not-hex", "A" * 32, "a" * 31):
        r = await client.get(f"/api/agents/pub/runs/{bad}", headers=_AUTH)

        assert r.status_code == 404, bad


async def test_a_non_json_content_type_is_415(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    """A text/plain POST needs no CORS preflight, so a web page could fire it at an unauthenticated API."""
    r = await _client(backend).post(
        "/api/agents/pub/invoke", content=b'{"input": "x"}', headers={**_AUTH, "Content-Type": "text/plain"}
    )

    assert r.status_code == 415
    assert queue.wires == []


async def test_an_oversized_body_is_413_before_it_is_read(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke",
        content=b"x" * (http_app.MAX_BODY_BYTES + 1),
        headers={**_AUTH, "Content-Type": "application/json"},
    )

    assert r.status_code == 413
    assert queue.wires == []


async def test_a_deep_queue_refuses_new_runs_with_429(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    queue.queue_lag = 5000

    r = await _client(backend).post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)

    assert r.status_code == 429
    assert r.headers["retry-after"] == "30"
    assert queue.wires == []


async def test_an_unknown_queue_depth_does_not_block_callers(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    for unknown in (None, ConnectionError("redis is down")):
        queue.queue_lag = unknown

        assert await backend.submit("pub", "x", None) is not None


async def test_busy_is_raised_at_the_limit(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    from abt.watch.invoke_config import DEFAULT_MAX_QUEUE_LAG

    queue.queue_lag = DEFAULT_MAX_QUEUE_LAG - 1
    assert await backend.submit("pub", "x", None) is not None
    queue.queue_lag = DEFAULT_MAX_QUEUE_LAG
    with pytest.raises(InvokeBusy):
        await backend.submit("pub", "x", None)


async def test_a_retry_republishes_a_run_whose_first_publish_was_lost(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore, redis_client
) -> None:
    """Record then publish is two writes; the pod can die between them. The retry must not get a run id nobody runs."""
    run_id = await backend.submit("pub", "hello", "k")
    record = await store.get(run_id)
    record["created_at"] -= 120  # the first publish happened a while ago and nothing ever picked it up
    import orjson

    await redis_client.set(f"abt:run:{run_id}", orjson.dumps(record).decode())

    again = await backend.submit("pub", "hello", "k")

    assert again == run_id
    assert [w["run_id"] for w in queue.wires] == [run_id, run_id]


async def test_a_retry_of_a_fresh_or_started_run_does_not_republish(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore
) -> None:
    run_id = await backend.submit("pub", "hello", "k")
    await backend.submit("pub", "hello", "k")  # fresh: a worker is probably about to pick it up
    await store.claim(run_id, "w1", agent="pub")
    record = await store.get(run_id)

    assert len(queue.wires) == 1
    assert record["status"] == "running"


class _FlakyFinishStore:
    """A real RedisRunStore whose finish() fails a set number of times first (a Redis blip)."""

    def __init__(self, store: RedisRunStore, failures: int, result: bool = True) -> None:
        self._store = store
        self.failures = failures
        self.result = result
        self.finish_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def finish(self, run_id: str, **kwargs: Any) -> bool:
        self.finish_calls += 1
        if self.finish_calls <= self.failures:
            raise ConnectionError("redis blip")
        if not self.result:
            return False
        return await self._store.finish(run_id, **kwargs)


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr("abt.watch.invoke.watch_metric", lambda event, **fields: seen.append((event, fields)))
    monkeypatch.setattr("abt.watch.invoke._FINISH_RETRY_DELAY_SECONDS", 0)
    return seen


async def test_a_redis_blip_while_recording_the_result_is_retried_not_rerun(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    flaky = _FlakyFinishStore(store, failures=2)

    await execute_invocation(flaky, invoker, _agent_request(run_id))

    assert (flaky.finish_calls, len(invoker.runs)) == (3, 1)
    assert (await store.get(run_id))["status"] == "succeeded"
    assert [e for e, _ in metrics] == ["invoke_started", "invoke_completed"]


async def test_a_sustained_outage_while_recording_raises_and_frees_the_lease(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list, redis_client
) -> None:
    """Raising leaves the entry unacked for redelivery (the result would otherwise be lost); the lease must not block it."""
    run_id, _ = await store.create("pub", "hello", None)
    flaky = _FlakyFinishStore(store, failures=99)

    with pytest.raises(ConnectionError):
        await execute_invocation(flaky, invoker, _agent_request(run_id))

    assert flaky.finish_calls == _FINISH_ATTEMPTS
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0


async def test_a_result_that_cannot_be_recorded_is_not_reported_as_completed(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list
) -> None:
    run_id, _ = await store.create("pub", "hello", None)

    await execute_invocation(_FlakyFinishStore(store, failures=0, result=False), invoker, _agent_request(run_id))

    assert [e for e, _ in metrics] == ["invoke_started", "invoke_finish_failed"]


async def test_skipped_deliveries_are_counted_with_a_reason(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list
) -> None:
    done, _ = await store.create("pub", "a", None)
    await execute_invocation(store, invoker, _agent_request(done))
    held, _ = await store.create("pub", "b", None)
    await store.claim(held, "other", agent="pub")
    metrics.clear()

    await execute_invocation(store, invoker, _agent_request(done, delivery_count=2))
    with pytest.raises(RunDeferred):
        await execute_invocation(store, invoker, _agent_request(held, delivery_count=2))

    assert [(e, f["reason"]) for e, f in metrics] == [("invoke_skipped", "finished"), ("invoke_skipped", "in_flight")]


async def test_a_running_worker_renews_its_lease_and_releases_it_at_the_end(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, redis_client
) -> None:
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    renewals: list[bool] = []
    real_renew = store.renew_lease

    async def spy(run_id: str, owner: str) -> bool:
        renewals.append(await real_renew(run_id, owner))
        return renewals[-1]

    monkeypatch.setattr(store, "renew_lease", spy)

    class _Slow(_FakeInvoker):
        async def run(
            self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None
        ) -> InvokeOutcome:
            await asyncio.sleep(0.15)
            return await super().run(name, input_text)

    run_id, _ = await store.create("pub", "hello", None)
    await execute_invocation(store, _Slow(), _agent_request(run_id))

    assert len(renewals) >= 3 and all(renewals)
    seen = len(renewals)
    await asyncio.sleep(0.05)
    assert len(renewals) == seen  # the heartbeat stopped with the run
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0


async def test_the_poll_payload_carries_timestamps_for_debugging_stuck_runs(backend: QueueInvokeBackend) -> None:
    run_id = await backend.submit("pub", "hello", None)

    payload = (await _client(backend).get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()

    assert payload["created_at"] <= payload["updated_at"]


# --- failure scenarios -----------------------------------------------------------------------


def _hanging_invoker(tmp_path: Any, monkeypatch: pytest.MonkeyPatch, *, max_run_seconds: float, tool: Any):
    """An AgentInvoker over a stub tool, with nothing real behind it (no compile, profile or model)."""
    monkeypatch.setattr(
        "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
        lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
    )
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: None)
    invoker = AgentInvoker(tmp_path, max_run_seconds=max_run_seconds)
    invoker._tool = tool
    invoker._manifest = _manifest(agents={"pub": SimpleNamespace(access="public")})
    return invoker


async def test_an_agent_that_never_returns_is_cancelled_at_the_ceiling_and_recorded_failed(
    store: RedisRunStore, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, redis_client
) -> None:
    """No run_timeout on the agent, or a tool call that hangs: without a ceiling it holds its slot and lease forever."""
    cancelled = asyncio.Event()

    async def run_by_name(name: str, text: str, **_kw: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    invoker = _hanging_invoker(
        tmp_path, monkeypatch, max_run_seconds=0.05, tool=SimpleNamespace(run_by_name=run_by_name)
    )
    run_id, _ = await store.create("pub", "hello", None)

    await asyncio.wait_for(execute_invocation(store, invoker, _agent_request(run_id)), timeout=5)

    record = await store.get(run_id)
    assert cancelled.is_set()
    assert (record["status"], "exceeded" in record["error"]) == ("failed", True)
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0


async def test_a_timeout_the_agent_raised_itself_is_not_reported_as_hitting_the_ceiling(
    store: RedisRunStore, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run_by_name(name: str, text: str, **_kw: Any) -> None:
        raise TimeoutError("upstream socket timed out")

    invoker = _hanging_invoker(tmp_path, monkeypatch, max_run_seconds=60, tool=SimpleNamespace(run_by_name=run_by_name))
    run_id, _ = await store.create("pub", "hello", None)

    await execute_invocation(store, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert record["status"] == "failed"
    assert "upstream socket timed out" in record["error"] and "exceeded" not in record["error"]


async def test_a_hung_run_does_not_hold_the_executor_slot_past_the_ceiling(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, store: RedisRunStore
) -> None:
    from pathlib import Path

    from abt.watch.dispatcher import LocalExecutor

    async def run_by_name(name: str, text: str, **_kw: Any) -> None:
        await asyncio.Event().wait()

    invoker = _hanging_invoker(
        tmp_path, monkeypatch, max_run_seconds=0.05, tool=SimpleNamespace(run_by_name=run_by_name)
    )

    async def invoke_runner(request: DispatchRequest) -> None:
        await execute_invocation(store, invoker, request)

    executor = LocalExecutor(Path("/tmp"), max_concurrent=1, invoke_runner=invoke_runner)
    first, _ = await store.create("pub", "a", None)
    second, _ = await store.create("pub", "b", None)

    await executor.submit(_agent_request(first))
    await asyncio.wait_for(executor.submit(_agent_request(second)), timeout=5)  # the only slot is free again
    await asyncio.wait_for(executor.drain(), timeout=5)

    assert [(await store.get(r))["status"] for r in (first, second)] == ["failed", "failed"]


class _UnstorableStore:
    """finish() raises TypeError for any real output (what orjson does on data it cannot serialize)."""

    def __init__(self, store: RedisRunStore) -> None:
        self._store = store
        self.finish_calls = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    async def finish(self, run_id: str, **kwargs: Any) -> bool:
        self.finish_calls += 1
        if kwargs["output"] is not None:
            raise TypeError("Type is not JSON serializable")
        return await self._store.finish(run_id, **kwargs)


async def test_a_result_that_can_never_be_stored_fails_the_run_instead_of_retrying_and_leaving_it_running(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    unstorable = _UnstorableStore(store)

    await execute_invocation(unstorable, invoker, _agent_request(run_id))

    record = await store.get(run_id)
    assert (record["status"], record["error"]) == ("failed", "the result could not be stored")
    assert unstorable.finish_calls == 2  # the real attempt, then the failure record: no retry storm


async def test_a_lone_surrogate_in_an_agents_output_still_completes_the_run(store: RedisRunStore) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    invoker = _FakeInvoker(InvokeOutcome(ok=True, output="partial \ud83d answer"))

    await execute_invocation(store, invoker, _agent_request(run_id))

    assert (await store.get(run_id))["status"] == "succeeded"


async def test_a_worker_whose_project_is_not_ready_leaves_the_run_pending_instead_of_failing_it(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list, redis_client
) -> None:
    invoker.not_ready = True
    run_id, _ = await store.create("pub", "hello", None)

    with pytest.raises(RunDeferred):
        await execute_invocation(store, invoker, _agent_request(run_id))

    assert (await store.get(run_id))["status"] == "queued"
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0
    assert metrics[-1][1]["reason"] == "not_ready"


@pytest.mark.parametrize("crash_after", ["claim", "agent_finished"])
async def test_a_worker_that_dies_mid_run_is_replaced_by_a_redelivery_that_runs_the_agent_once(
    store: RedisRunStore, invoker: _FakeInvoker, redis_client, crash_after: str
) -> None:
    """Dies after taking the run, or after the agent finished but before the result was stored."""
    run_id, _ = await store.create("pub", "hello", None)
    await store.claim(run_id, "the-dead-worker", agent="pub")
    await redis_client.delete(f"abt:runlease:{run_id}")  # nobody renews it any more

    await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert invoker.runs == [("pub", "hello")]
    assert (await store.get(run_id))["status"] == "succeeded"


async def test_a_worker_that_dies_after_storing_the_result_does_not_cause_a_second_run(
    store: RedisRunStore, invoker: _FakeInvoker
) -> None:
    """Crash between finish() and the queue ack: the redelivery must find the run final."""
    run_id, _ = await store.create("pub", "hello", None)
    await execute_invocation(store, invoker, _agent_request(run_id))

    await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert len(invoker.runs) == 1


async def test_a_retry_storm_for_a_stuck_run_republishes_once_per_window(
    backend: QueueInvokeBackend, queue: _FakeQueue, store: RedisRunStore, redis_client
) -> None:
    """Each republished entry is lag that trips the capacity limit for everyone."""
    import orjson

    run_id = await backend.submit("pub", "hello", "k")
    record = await store.get(run_id)
    record["created_at"] -= 120
    await redis_client.set(f"abt:run:{run_id}", orjson.dumps(record).decode())

    for _ in range(20):
        assert await backend.submit("pub", "hello", "k") == run_id

    assert len(queue.wires) == 2  # the original publish, and one republish


async def test_a_retry_of_an_existing_run_gets_its_id_even_when_the_queue_is_deep(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    run_id = await backend.submit("pub", "hello", "k")
    queue.queue_lag = 5000

    assert await backend.submit("pub", "hello", "k") == run_id


async def test_a_new_run_refused_for_a_deep_queue_leaves_no_record_behind(
    backend: QueueInvokeBackend, queue: _FakeQueue, redis_client
) -> None:
    queue.queue_lag = 5000

    with pytest.raises(InvokeBusy):
        await backend.submit("pub", "hello", "k")

    assert [k async for k in redis_client.scan_iter("abt:run*")] == []
    queue.queue_lag = 0
    assert await backend.submit("pub", "hello", "k") is not None  # and the key is not poisoned


async def test_a_running_run_nobody_holds_is_reported_as_stalled(
    backend: QueueInvokeBackend, store: RedisRunStore, redis_client
) -> None:
    """`updated_at` cannot tell a long healthy run from a dead one; the lease can."""
    run_id = await backend.submit("pub", "hello", None)
    assert (await backend.get("pub", run_id))["stalled"] is False  # queued

    await store.claim(run_id, "w1", agent="pub")
    assert (await backend.get("pub", run_id))["stalled"] is False  # running, held

    await redis_client.delete(f"abt:runlease:{run_id}")
    assert (await backend.get("pub", run_id))["stalled"] is True  # running, worker gone


async def test_the_ready_probe_defaults_to_health_and_can_be_overridden(backend: QueueInvokeBackend) -> None:
    default_app = http_app.create_watch_app(_health, backend=backend, auth_token="tok")
    ready_app = http_app.create_watch_app(
        _health, backend=backend, auth_token="tok", ready_status=lambda: (503, {"ready": False})
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=default_app), base_url="http://w") as c:
        assert (await c.get("/ready")).status_code == 200
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ready_app), base_url="http://w") as c:
        r = await c.get("/ready")
        assert (r.status_code, r.json()) == (503, {"ready": False})


async def test_a_failed_compile_is_not_retried_by_every_request_but_does_recover(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise every POST on a broken project re-runs, and queues behind, a multi-second compile."""
    calls: list[int] = []

    def compile_fails(*_a: Any, **_k: Any) -> None:
        calls.append(1)
        raise RuntimeError("remote skill fetch failed")

    monkeypatch.setattr("abt.artifacts.compile_manifest", compile_fails)
    invoker = AgentInvoker(tmp_path)

    for _ in range(3):
        with pytest.raises(RuntimeError, match="remote skill"):
            await invoker.ensure_ready()
    assert (len(calls), invoker.ready) == (1, False)

    monkeypatch.setattr("abt.watch.invoke._COMPILE_RETRY_SECONDS", 0)
    with pytest.raises(RuntimeError):
        await invoker.ensure_ready()
    assert len(calls) == 2

    monkeypatch.setattr("abt.artifacts.compile_manifest", lambda *a, **k: _manifest())
    monkeypatch.setattr("abt.AgentBuildTool", lambda root, **kw: object())
    await invoker.ensure_ready()
    assert invoker.ready is True


class _Checkouts:
    """A git-sync style layout: ``live`` is a symlink repointed between ``rev1`` and ``rev2`` directories.

    Compiling is faked: the manifest it returns records which checkout it came from, and ``fail`` makes that
    checkout's compile raise.
    """

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = root
        self.live = root / "live"
        self.compiled: list[str] = []
        self.fail: set[str] = set()
        #: Checkouts the link is repointed to, one per compile, right after that compile has read its checkout.
        self.flip_after: list[str] = []
        for name in ("rev1", "rev2", "rev3"):
            (root / name).mkdir()
        self.flip("rev1")
        checkouts = self

        def compile_manifest(project_root: Any, **_k: Any) -> Any:
            name = os.path.realpath(project_root).rsplit("/", 1)[-1]
            checkouts.compiled.append(name)
            if name in checkouts.fail:
                raise RuntimeError(f"{name} does not compile")
            manifest = _manifest()
            manifest.checkout = name
            if checkouts.flip_after:
                checkouts.flip(checkouts.flip_after.pop(0))
            return manifest

        monkeypatch.setattr("abt.artifacts.compile_manifest", compile_manifest)
        monkeypatch.setattr("abt.AgentBuildTool", lambda root, **kw: object())
        monkeypatch.setattr(
            "abt.artifacts.partial_parse.source_revision", lambda root: os.path.realpath(root).rsplit("/", 1)[-1]
        )

    def flip(self, name: str) -> None:
        tmp = self.root / "live.tmp"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(name)
        os.replace(tmp, self.live)  # atomic, like git-sync


async def test_a_repointed_project_root_is_recompiled_on_the_next_request(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deploy swaps the checkout under a stable path: new agents must be served without restarting the worker."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    await invoker.ensure_ready()
    assert (checkouts.compiled, invoker.revision) == (["rev1"], "rev1")

    checkouts.flip("rev2")
    await invoker.ensure_ready()

    assert (checkouts.compiled, invoker.revision, invoker._manifest.checkout) == (["rev1", "rev2"], "rev2", "rev2")


async def test_a_new_checkout_that_fails_to_compile_leaves_the_previous_one_serving(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad deploy must not take invoke down: the failure is reported, retried after a back-off, and clears."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    checkouts.fail.add("rev2")
    checkouts.flip("rev2")

    for _ in range(3):
        await invoker.ensure_ready()  # does not raise: rev1 still serves
    assert (invoker.ready, invoker.revision, invoker._manifest.checkout) == (True, "rev1", "rev1")
    assert invoker.refresh_error == "RuntimeError"
    assert checkouts.compiled == ["rev1", "rev2"]  # one attempt, not one per request

    monkeypatch.setattr("abt.watch.invoke._COMPILE_RETRY_SECONDS", 0)
    checkouts.fail.clear()
    await invoker.ensure_ready()

    assert (invoker.revision, invoker.refresh_error) == ("rev2", None)


async def test_rolling_back_to_the_served_checkout_clears_the_refresh_error(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    checkouts.fail.add("rev2")
    checkouts.flip("rev2")
    await invoker.ensure_ready()
    assert invoker.refresh_error is not None

    checkouts.flip("rev1")
    await invoker.ensure_ready()

    assert (invoker.refresh_error, checkouts.compiled) == (None, ["rev1", "rev2"])


async def test_a_swap_to_identical_sources_is_not_reported_as_a_revision_change(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkouts = _Checkouts(tmp_path, monkeypatch)
    monkeypatch.setattr("abt.artifacts.partial_parse.source_revision", lambda root: "same-sources")
    events: list[str] = []
    monkeypatch.setattr("abt.watch.invoke.watch_metric", lambda event, **_f: events.append(event))
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()

    checkouts.flip("rev2")
    await invoker.ensure_ready()

    assert (checkouts.compiled, events) == (["rev1", "rev2"], [])


async def test_a_compile_that_straddles_a_repoint_is_discarded_and_redone(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It may have read files from both checkouts, and must not be served under either one's revision."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    checkouts.flip_after = ["rev2"]
    invoker = AgentInvoker(checkouts.live)

    with caplog.at_level(logging.INFO, logger="abt.watch.invoke"):
        await invoker.ensure_ready()

    assert "repointed while compiling rev1; compiling again" in caplog.text

    assert (checkouts.compiled, invoker.revision, invoker._manifest.checkout) == (["rev1", "rev2"], "rev2", "rev2")


async def test_a_root_that_keeps_being_repointed_never_publishes_a_manifest(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkouts = _Checkouts(tmp_path, monkeypatch)
    checkouts.flip_after = ["rev2", "rev3", "rev1"]
    invoker = AgentInvoker(checkouts.live)

    with pytest.raises(RuntimeError, match="repointed while compiling"):
        await invoker.ensure_ready()

    assert (invoker.ready, invoker._manifest) == (False, None)


async def test_a_failed_first_compile_does_not_hold_off_a_checkout_deployed_since(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The back-off is for the checkout that failed: a fix deployed within it is served at once."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    checkouts.fail.add("rev1")
    invoker = AgentInvoker(checkouts.live)
    with pytest.raises(RuntimeError, match="rev1 does not compile"):
        await invoker.ensure_ready()

    checkouts.flip("rev2")
    await invoker.ensure_ready()

    assert (invoker.ready, invoker.revision) == (True, "rev2")


async def test_a_refresh_error_is_only_reported_while_the_failed_checkout_is_live(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/ready` is polled by probes, not requests: it must not keep reporting a checkout that is no longer live."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    checkouts.fail.add("rev2")
    checkouts.flip("rev2")
    await invoker.ensure_ready()
    assert invoker.refresh_error is not None

    checkouts.flip("rev3")
    assert invoker.refresh_error is None
    checkouts.flip("rev1")
    assert invoker.refresh_error is None


async def test_vars_for_an_agent_a_newer_checkout_dropped_are_refused_not_a_keyerror(tmp_path: Any) -> None:
    invoker = AgentInvoker(tmp_path)
    invoker._tool = object()
    invoker._manifest = _manifest(agents={})

    with pytest.raises(AbtError) as excinfo:
        invoker.check_vars("gone", {"x": "1"})

    assert excinfo.value.code == "E_LOOM_ACCESS_DENIED"


async def test_requests_keep_being_served_while_a_new_checkout_compiles(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the request that noticed the new checkout pays for its compile; the rest run on the current one."""
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    entered, release = threading.Event(), threading.Event()
    import abt.artifacts

    fast_compile = abt.artifacts.compile_manifest

    def slow_compile(*a: Any, **k: Any) -> Any:
        entered.set()
        assert release.wait(timeout=10)
        return fast_compile(*a, **k)

    monkeypatch.setattr("abt.artifacts.compile_manifest", slow_compile)
    checkouts.flip("rev2")
    refreshing = asyncio.create_task(invoker.ensure_ready())
    await asyncio.to_thread(entered.wait, 10)

    await asyncio.wait_for(invoker.ensure_ready(), timeout=2)
    assert invoker._manifest.checkout == "rev1"

    release.set()
    await refreshing
    assert invoker._manifest.checkout == "rev2"


async def test_a_swap_drops_the_vars_the_previous_manifests_prompts_accepted(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkouts = _Checkouts(tmp_path, monkeypatch)
    invoker = AgentInvoker(checkouts.live)
    await invoker.ensure_ready()
    invoker._manifest.agents = {"x": SimpleNamespace(raw_system_prompt="{{ var('old') }}")}
    invoker.check_vars("x", {"old": "v"})

    def compile_manifest(*_a: Any, **_k: Any) -> Any:
        return _manifest(agents={"x": SimpleNamespace(raw_system_prompt="{{ var('new') }}")})

    monkeypatch.setattr("abt.artifacts.compile_manifest", compile_manifest)
    checkouts.flip("rev2")
    await invoker.ensure_ready()

    invoker.check_vars("x", {"new": "v"})
    with pytest.raises(AbtError, match="old"):
        invoker.check_vars("x", {"old": "v"})


async def test_a_run_activates_the_project_with_the_manifests_own_config(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-reading abt.yaml per run would apply a newer checkout's settings to a run on an older manifest."""
    spy = _ToolSpy(monkeypatch)
    invoker = AgentInvoker(tmp_path)

    await invoker.run("x", "hello")

    assert spy.activations[0]["project_config"] is invoker._manifest.project_config


@pytest.mark.parametrize(
    "content_type", ["application/json", "Application/JSON; charset=utf-8", "application/json ;x=y"]
)
async def test_a_json_content_type_is_accepted_however_it_is_spelled(
    backend: QueueInvokeBackend, content_type: str
) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke", content=b'{"input": "x"}', headers={**_AUTH, "Content-Type": content_type}
    )

    assert r.status_code == 202


@pytest.mark.parametrize("content_type", ["application/jsonx", "application/x-www-form-urlencoded", "json", ""])
async def test_anything_else_is_415(backend: QueueInvokeBackend, content_type: str) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke", content=b'{"input": "x"}', headers={**_AUTH, "Content-Type": content_type}
    )

    assert r.status_code == 415


async def test_a_chunked_body_over_the_limit_is_413_even_without_a_content_length(
    backend: QueueInvokeBackend, queue: _FakeQueue
) -> None:
    async def chunks():
        for _ in range(4):
            yield b"x" * (http_app.MAX_BODY_BYTES // 2)

    r = await _client(backend).post(
        "/api/agents/pub/invoke", content=chunks(), headers={**_AUTH, "Content-Type": "application/json"}
    )

    assert r.status_code == 413
    assert queue.wires == []


@pytest.mark.parametrize(
    "text",
    [
        "{{ source('slack_thread') }}",
        "{{ source ('slack_thread') }}",  # whitespace before the parenthesis is valid Jinja
        "{{source(  'slack_thread' ) }}",
        "{% set thread = source('slack_thread') %}{{ thread }}",
        "{{ upstream ('triage') }}",
    ],
)
async def test_every_spelling_of_a_workflow_reference_is_rejected(backend: QueueInvokeBackend, text: str) -> None:
    r = await _client(backend).post("/api/agents/pub/invoke", json={"input": text}, headers=_AUTH)

    assert r.status_code == 400, text
    assert r.json()["code"] == "E_PROMPT_UNRESOLVED_WORKFLOW_REF"


async def test_the_queue_limit_is_the_configured_one(
    store: RedisRunStore, queue: _FakeQueue, invoker: _FakeInvoker
) -> None:
    backend = QueueInvokeBackend(store, queue, invoker, max_queue_lag=5)
    queue.queue_lag = 4
    assert await backend.submit("pub", "x", None) is not None

    queue.queue_lag = 5
    with pytest.raises(InvokeBusy):
        await backend.submit("pub", "y", None)


async def test_a_burst_of_submits_is_all_accepted_once_each(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    """Hundreds of concurrent callers: every run is recorded and enqueued exactly once, none lost or duplicated."""
    ids = await asyncio.gather(*(backend.submit("pub", f"run {i}", f"key-{i}") for i in range(300)))

    assert len(set(ids)) == 300
    assert sorted(w["run_id"] for w in queue.wires) == sorted(ids)


async def test_a_burst_of_retries_with_one_key_yields_one_run(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    ids = await asyncio.gather(*(backend.submit("pub", "same", "one-key") for _ in range(200)))

    assert len(set(ids)) == 1
    assert len(queue.wires) == 1


async def test_a_client_that_disconnects_mid_body_is_a_400_not_a_server_error(backend: QueueInvokeBackend) -> None:
    app = http_app.create_watch_app(_health, backend=backend, auth_token="tok")
    sent: list[dict[str, Any]] = []
    events = iter([{"type": "http.request", "body": b'{"input": "par', "more_body": True}, {"type": "http.disconnect"}])

    async def receive() -> dict[str, Any]:
        return next(events)

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/agents/pub/invoke",
        "raw_path": b"/api/agents/pub/invoke",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer tok"), (b"content-type", b"application/json")],
        "http_version": "1.1",
        "scheme": "http",
        "server": ("worker", 80),
        "client": ("c", 1),
        "root_path": "",
    }

    await app(scope, receive, send)

    assert sent[0]["status"] == 400


# --- cancel ----------------------------------------------------------------------------------


class _BlockingInvoker(_FakeInvoker):
    """An agent that runs until it is cancelled."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()

    async def run(self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None) -> InvokeOutcome:
        self.runs.append((name, input_text))
        self.run_vars.append(template_vars)
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.stopped.set()
        raise AssertionError("unreachable")


async def test_a_running_run_is_cancelled_within_a_renew_interval_and_its_lease_is_released(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, redis_client, metrics: list
) -> None:
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    invoker = _BlockingInvoker()
    run_id, _ = await store.create("pub", "hello", None)
    worker = asyncio.create_task(execute_invocation(store, invoker, _agent_request(run_id)))
    await asyncio.wait_for(invoker.started.wait(), timeout=5)

    assert await store.cancel(run_id, agent="pub") == ("running", True)
    await asyncio.wait_for(worker, timeout=5)

    record = await store.get(run_id)
    assert invoker.stopped.is_set()
    assert (record["status"], record["ok"], record["error"]) == ("cancelled", False, "cancelled")
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0
    assert [e for e, _ in metrics] == ["invoke_started", "invoke_cancelled"]


async def test_a_run_cancelled_directly_while_its_worker_is_alive_still_stops(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel can be applied straight to the record (the lease looked expired a moment before the worker took
    it back); the worker must notice the final status and stop rather than run to the end."""
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    invoker = _BlockingInvoker()
    run_id, _ = await store.create("pub", "hello", None)
    worker = asyncio.create_task(execute_invocation(store, invoker, _agent_request(run_id)))
    await asyncio.wait_for(invoker.started.wait(), timeout=5)

    assert await store.finish_cancelled(run_id) is True
    await asyncio.wait_for(worker, timeout=5)

    assert invoker.stopped.is_set()
    assert (await store.get(run_id))["status"] == "cancelled"


async def test_a_delivery_of_a_run_cancelled_while_queued_is_skipped_not_executed(
    store: RedisRunStore, invoker: _FakeInvoker, metrics: list
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    await store.cancel(run_id, agent="pub")

    await execute_invocation(store, invoker, _agent_request(run_id))

    assert invoker.runs == []
    assert [(e, f["reason"]) for e, f in metrics] == [("invoke_skipped", "finished")]
    assert (await store.get(run_id))["status"] == "cancelled"


async def test_a_worker_that_is_shutting_down_is_not_mistaken_for_a_cancel(store: RedisRunStore) -> None:
    """Shutdown cancels the executing task; that must propagate (the entry stays pending for redelivery) and must
    not be recorded as a cancelled run."""
    invoker = _BlockingInvoker()
    run_id, _ = await store.create("pub", "hello", None)
    worker = asyncio.create_task(execute_invocation(store, invoker, _agent_request(run_id)))
    await asyncio.wait_for(invoker.started.wait(), timeout=5)

    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker

    assert invoker.stopped.is_set()
    assert (await store.get(run_id))["status"] == "running"


async def test_a_cancel_noticed_while_the_result_is_being_recorded_keeps_the_lease_until_it_is(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, redis_client
) -> None:
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    monkeypatch.setattr("abt.watch.invoke._FINISH_RETRY_DELAY_SECONDS", 0.1)
    invoker = _BlockingInvoker()
    run_id, _ = await store.create("pub", "hello", None)
    flaky = _FlakyFinishStore(store, failures=0)
    real = store.finish_cancelled
    lease_while_recording: list[bool] = []

    async def finish_cancelled(rid: str) -> bool:
        lease_while_recording.append(bool(await redis_client.exists(f"abt:runlease:{rid}")))
        return await real(rid)

    flaky.finish_cancelled = finish_cancelled  # type: ignore[method-assign]  # test double
    worker = asyncio.create_task(execute_invocation(flaky, invoker, _agent_request(run_id)))
    await asyncio.wait_for(invoker.started.wait(), timeout=5)
    await store.cancel(run_id, agent="pub")
    await asyncio.wait_for(worker, timeout=5)

    assert lease_while_recording == [True]
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0


async def _post_cancel(client: httpx.AsyncClient, name: str, run_id: str, **kwargs: Any) -> httpx.Response:
    return await client.post(f"/api/agents/{name}/runs/{run_id}/cancel", **kwargs)


async def test_cancel_without_the_bearer_token_is_401_and_changes_nothing(
    backend: QueueInvokeBackend, store: RedisRunStore
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]

    assert (await _post_cancel(client, "pub", run_id)).status_code == 401
    assert (await _post_cancel(client, "pub", run_id, headers={"Authorization": "Bearer WRONG"})).status_code == 401

    assert (await store.get(run_id))["status"] == "queued"


async def test_cancelling_an_unknown_run_another_agents_run_or_a_private_agent_is_404(
    backend: QueueInvokeBackend, store: RedisRunStore
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]

    assert (await _post_cancel(client, "pub", "nope", headers=_AUTH)).status_code == 404
    assert (await _post_cancel(client, "pub", uuid.uuid4().hex, headers=_AUTH)).status_code == 404
    assert (await _post_cancel(client, "other", run_id, headers=_AUTH)).status_code == 404
    assert (await _post_cancel(client, "private", run_id, headers=_AUTH)).status_code == 404

    assert (await store.get(run_id))["status"] == "queued"


async def test_cancelling_a_queued_run_is_200_cancelled_and_the_poll_agrees(
    backend: QueueInvokeBackend, metrics: list
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]

    r = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (r.status_code, r.json()) == (200, {"run_id": run_id, "status": "cancelled"})
    polled = (await client.get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()
    assert (polled["status"], polled["ok"], polled["error"]) == ("cancelled", False, "cancelled")
    assert [e for e, _ in metrics if e.startswith("invoke_cancel")] == ["invoke_cancel_requested", "invoke_cancelled"]


async def test_cancelling_a_run_a_worker_holds_is_202_running_until_the_worker_stops_it(
    backend: QueueInvokeBackend, store: RedisRunStore, metrics: list
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]
    await store.claim(run_id, "w1", agent="pub")

    r = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (r.status_code, r.json()) == (202, {"run_id": run_id, "status": "running"})
    assert (await client.get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()["status"] == "running"
    # What the worker's lease renewer does on its next beat:
    await store.finish_cancelled(run_id)
    assert (await client.get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()["status"] == "cancelled"
    assert [e for e, _ in metrics if e.startswith("invoke_cancel")] == ["invoke_cancel_requested"]


async def test_cancelling_a_run_whose_worker_died_is_200_cancelled(
    backend: QueueInvokeBackend, store: RedisRunStore, redis_client
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]
    await store.claim(run_id, "w1", agent="pub")
    await redis_client.delete(f"abt:runlease:{run_id}")

    r = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (r.status_code, r.json()["status"]) == (200, "cancelled")


@pytest.mark.parametrize("ok", [True, False])
async def test_cancelling_a_finished_run_is_200_with_its_status_and_keeps_its_result(
    backend: QueueInvokeBackend, store: RedisRunStore, metrics: list, ok: bool
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]
    await store.claim(run_id, "w1", agent="pub")
    await store.finish(run_id, ok=ok, output="the answer", tokens_in=1, tokens_out=2, error=None if ok else "boom")
    metrics.clear()

    r = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (r.status_code, r.json()) == (200, {"run_id": run_id, "status": "succeeded" if ok else "failed"})
    assert (await store.get(run_id))["output"] == "the answer"
    assert metrics == []


async def test_cancelling_twice_is_idempotent(backend: QueueInvokeBackend, metrics: list) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]

    first = await _post_cancel(client, "pub", run_id, headers=_AUTH)
    second = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (first.status_code, first.json()) == (second.status_code, second.json())
    assert [e for e, _ in metrics].count("invoke_cancel_requested") == 1


async def test_a_run_store_outage_while_cancelling_is_503_with_retry_after(
    backend: QueueInvokeBackend, store: RedisRunStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]

    async def down(*_a: Any, **_k: Any) -> None:
        raise ConnectionError("redis is down")

    monkeypatch.setattr(store, "cancel", down)

    r = await _post_cancel(client, "pub", run_id, headers=_AUTH)

    assert (r.status_code, r.headers["retry-after"]) == (503, "5")
    assert "redis" not in r.text


async def test_a_run_submitted_on_one_replica_is_cancelled_through_another(redis_client, queue: _FakeQueue) -> None:
    def replica() -> QueueInvokeBackend:
        return QueueInvokeBackend(RedisRunStore(redis_client), queue, _FakeInvoker())

    run_id = await replica().submit("pub", "hello", None)

    r = await _post_cancel(_client(replica()), "pub", run_id, headers=_AUTH)

    assert r.json()["status"] == "cancelled"
    assert (await RedisRunStore(redis_client).get(run_id))["status"] == "cancelled"


async def test_a_redelivery_of_a_run_cancelled_just_before_its_worker_died_never_starts_the_agent(
    store: RedisRunStore, invoker: _FakeInvoker, redis_client, metrics: list
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    await store.claim(run_id, "dead-worker", agent="pub")
    await store.cancel(run_id, agent="pub")
    await redis_client.delete(f"abt:runlease:{run_id}")  # its lease lapsed: the entry is redelivered

    await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert invoker.runs == []
    assert (await store.get(run_id))["status"] == "cancelled"
    assert await redis_client.exists(f"abt:runlease:{run_id}") == 0
    assert [e for e, _ in metrics] == ["invoke_cancelled"]


async def test_a_cancel_requested_while_another_worker_still_holds_the_run_is_left_to_that_worker(
    store: RedisRunStore, invoker: _FakeInvoker
) -> None:
    run_id, _ = await store.create("pub", "hello", None)
    await store.claim(run_id, "live-worker", agent="pub")
    await store.cancel(run_id, agent="pub")

    with pytest.raises(RunDeferred):
        await execute_invocation(store, invoker, _agent_request(run_id, delivery_count=2))

    assert (await store.get(run_id))["status"] == "running"  # its worker records the stop, and is counted for it


async def test_the_poll_payload_says_when_a_cancel_is_pending(
    backend: QueueInvokeBackend, store: RedisRunStore
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]
    await store.claim(run_id, "w1", agent="pub")

    async def polled() -> dict[str, Any]:
        return (await client.get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()

    assert (await polled())["cancel_requested"] is False
    await _post_cancel(client, "pub", run_id, headers=_AUTH)
    assert ((await polled())["status"], (await polled())["cancel_requested"]) == ("running", True)


async def test_a_run_record_from_before_cancel_existed_still_polls(
    backend: QueueInvokeBackend, store: RedisRunStore, redis_client
) -> None:
    client = _client(backend)
    run_id = (await client.post("/api/agents/pub/invoke", json={"input": "x"}, headers=_AUTH)).json()["run_id"]
    raw = orjson.loads(await redis_client.get(f"abt:run:{run_id}"))
    del raw["cancel_requested"]
    await redis_client.set(f"abt:run:{run_id}", orjson.dumps(raw).decode())

    assert (await client.get(f"/api/agents/pub/runs/{run_id}", headers=_AUTH)).json()["cancel_requested"] is False
    assert (await _post_cancel(client, "pub", run_id, headers=_AUTH)).json()["status"] == "cancelled"


async def test_a_cancel_landing_at_any_moment_of_a_run_leaves_one_consistent_final_state(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, redis_client
) -> None:
    """Cancel timing is swept across the run's whole lifetime, with the worker checking for it almost
    continuously: a run is either finished with its result or cancelled with none, never both, never stuck."""
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.001)
    outcomes: set[str] = set()

    class _Run(_FakeInvoker):
        async def run(
            self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None
        ) -> InvokeOutcome:
            await asyncio.sleep(0.03)
            return await super().run(name, input_text)

    for step in range(40):
        run_id, _ = await store.create("pub", f"hello {step}", None)
        worker = asyncio.create_task(execute_invocation(store, _Run(), _agent_request(run_id)))
        await asyncio.sleep(step * 0.001)  # 0ms .. 39ms: before, during and after the run
        await store.cancel(run_id, agent="pub")
        await asyncio.wait_for(worker, timeout=5)

        record = await store.get(run_id)
        outcomes.add(record["status"])
        if record["status"] == "succeeded":
            assert (record["ok"], record["output"], record["error"]) == (True, "done", None)
        else:
            assert (record["status"], record["ok"], record["output"], record["error"]) == (
                "cancelled",
                False,
                None,
                "cancelled",
            )
        assert await redis_client.exists(f"abt:runlease:{run_id}") == 0

    assert outcomes == {"succeeded", "cancelled"}  # the sweep really straddled the run's end


async def test_a_run_that_ignores_the_first_cancel_is_cancelled_again_and_the_operator_is_told(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    started = asyncio.Event()

    class _Stubborn(_FakeInvoker):
        async def run(
            self, name: str, input_text: str, *, template_vars: dict[str, str] | None = None
        ) -> InvokeOutcome:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(30)  # a tool that swallows the first cancellation
            raise AssertionError("unreachable")

    run_id, _ = await store.create("pub", "hello", None)
    worker = asyncio.create_task(execute_invocation(store, _Stubborn(), _agent_request(run_id)))
    await asyncio.wait_for(started.wait(), timeout=5)

    with caplog.at_level(logging.INFO, logger="abt.watch.invoke"):
        await store.cancel(run_id, agent="pub")
        await asyncio.wait_for(worker, timeout=5)

    assert (await store.get(run_id))["status"] == "cancelled"
    messages = [
        (r.levelno, r.getMessage()) for r in caplog.records if r.name == "abt.watch.invoke" and run_id in r.getMessage()
    ]
    assert (logging.INFO, f"Invoke run {run_id}: cancel requested, stopping the run") in messages
    assert any(level == logging.WARNING and "cancelling it again" in text for level, text in messages)


async def test_a_run_that_honours_the_cancel_logs_it_once_without_warnings(
    store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("abt.watch.invoke.LEASE_RENEW_SECONDS", 0.01)
    invoker = _BlockingInvoker()
    run_id, _ = await store.create("pub", "hello", None)
    worker = asyncio.create_task(execute_invocation(store, invoker, _agent_request(run_id)))
    await asyncio.wait_for(invoker.started.wait(), timeout=5)

    with caplog.at_level(logging.INFO, logger="abt.watch.invoke"):
        await store.cancel(run_id, agent="pub")
        await asyncio.wait_for(worker, timeout=5)

    mine = [r for r in caplog.records if r.name == "abt.watch.invoke" and run_id in r.getMessage()]
    assert [r.getMessage() for r in mine if "cancel requested" in r.getMessage()] == [
        f"Invoke run {run_id}: cancel requested, stopping the run"
    ]
    assert any("stopped and recorded cancelled" in r.getMessage() for r in mine)
    assert not [r for r in mine if r.levelno >= logging.WARNING]


async def test_a_shutdown_that_arrives_after_a_cancel_still_propagates() -> None:
    """The cancel flag is already set when the worker is told to stop: that stop must not be read as the caller's."""
    from abt.watch.invoke import _await_run

    never = asyncio.Event()

    async def hang() -> InvokeOutcome:
        await never.wait()
        raise AssertionError("unreachable")

    run = asyncio.create_task(hang())
    cancelled = asyncio.Event()
    cancelled.set()
    waiter = asyncio.create_task(_await_run(run, cancelled))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter


async def test_a_cancel_the_caller_asked_for_is_an_outcome_not_an_exception() -> None:
    from abt.watch.invoke import _await_run, _stop_run

    async def hang() -> InvokeOutcome:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    run = asyncio.create_task(hang())
    cancelled = asyncio.Event()
    waiter = asyncio.create_task(_await_run(run, cancelled))
    await asyncio.sleep(0)

    assert _stop_run(run, cancelled) is True
    outcome = await waiter

    assert outcome.cancelled is True
    assert _stop_run(run, cancelled) is False  # nothing left to stop


async def test_a_cancel_is_logged_with_the_run_id_and_a_store_failure_names_the_run(
    backend: QueueInvokeBackend, store: RedisRunStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_id = await backend.submit("pub", "hello", None)

    with caplog.at_level(logging.INFO, logger="abt.watch.invoke"):
        await backend.cancel("pub", run_id)
        await backend.cancel("pub", run_id)  # repeating it adds no line

    assert [r.getMessage() for r in caplog.records if r.name == "abt.watch.invoke" and run_id in r.getMessage()] == [
        f"Invoke run {run_id} (pub): cancel requested, run is now cancelled"
    ]

    async def contended(*_a: Any, **_k: Any) -> None:
        raise RuntimeError(f"could not cancel run {run_id}: its record kept changing")

    monkeypatch.setattr(store, "cancel", contended)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="abt.watch.invoke"):
        with pytest.raises(InvokeUnavailable):
            await backend.cancel("pub", run_id)

    assert any(
        r.name == "abt.watch.invoke" and run_id in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


# --- vars ------------------------------------------------------------------------------------


def test_agent_request_carries_vars_only_when_there_are_some() -> None:
    plain = DispatchRequest(selector="pub", kind=KIND_AGENT, run_id="r1", input_text="x")
    with_vars = DispatchRequest(selector="pub", kind=KIND_AGENT, run_id="r1", input_text="x", vars={"customer": "Ada"})

    assert "vars" not in plain.to_wire()
    assert with_vars.to_wire()["vars"] == {"customer": "Ada"}
    # A different kind, so a worker that predates vars rejects the entry instead of running it on the defaults.
    assert (plain.to_wire()["kind"], with_vars.to_wire()["kind"]) == ("agent", "agent_vars")
    assert DispatchRequest.from_wire(with_vars.to_wire()).vars == {"customer": "Ada"}
    assert DispatchRequest.from_wire(plain.to_wire()).vars == {}


@pytest.mark.parametrize(
    "bad", [["customer"], {"customer": 1}, {"customer": None}, "customer=Ada", [], "", 0, False, None]
)
def test_an_agent_request_with_malformed_vars_is_rejected_not_run_without_them(bad: Any) -> None:
    """Dropping the vars would run the agent on its defaults and answer a different question."""
    wire = {"kind": "agent_vars", "agent": "pub", "run_id": "r1", "input": "x", "vars": bad}

    with pytest.raises(AbtError) as exc:
        DispatchRequest.from_wire(wire)

    assert exc.value.code == "E_DISPATCH_REQUEST_INVALID"


async def test_submit_enqueues_the_vars_with_the_run(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    run_id = await backend.submit("pub", "hello", None, template_vars={"customer": "Ada"})

    assert queue.wires == [
        {
            "v": 1,
            "kind": "agent_vars",
            "agent": "pub",
            "run_id": run_id,
            "input": "hello",
            "vars": {"customer": "Ada"},
        }
    ]


async def test_submit_refuses_vars_the_agent_does_not_use_and_creates_no_run(
    backend: QueueInvokeBackend, queue: _FakeQueue, redis_client
) -> None:
    with pytest.raises(AbtError) as exc:
        await backend.submit("pub", "hello", None, template_vars={"custmer": "Ada"})

    assert exc.value.code == "E_INVOKE_VARS_UNKNOWN"
    assert queue.wires == []
    assert [k async for k in redis_client.scan_iter("abt:run:*")] == []


async def test_an_idempotency_key_is_bound_to_its_vars(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    first = await backend.submit("pub", "hello", "k", template_vars={"customer": "Ada"})
    again = await backend.submit("pub", "hello", "k", template_vars={"customer": "Ada"})

    assert again == first
    assert len(queue.wires) == 1
    with pytest.raises(IdempotencyConflict):
        await backend.submit("pub", "hello", "k", template_vars={"customer": "Grace"})
    with pytest.raises(IdempotencyConflict):
        await backend.submit("pub", "hello", "k")


async def test_a_worker_runs_the_agent_with_the_requests_vars(store: RedisRunStore, invoker: _FakeInvoker) -> None:
    run_id, _ = await store.create("pub", "hello", None, template_vars={"customer": "Ada"})
    request = DispatchRequest(
        selector="pub", kind=KIND_AGENT, run_id=run_id, input_text="hello", vars={"customer": "Ada"}
    )

    await execute_invocation(store, invoker, request)

    assert invoker.run_vars == [{"customer": "Ada"}]


async def test_a_request_without_vars_runs_with_none(store: RedisRunStore, invoker: _FakeInvoker) -> None:
    run_id, _ = await store.create("pub", "hello", None)

    await execute_invocation(store, invoker, _agent_request(run_id))

    assert invoker.run_vars == [None]


def _vars_invoker(tmp_path: Any) -> AgentInvoker:
    invoker = AgentInvoker(tmp_path)
    invoker._tool = object()
    invoker._manifest = _manifest(
        agents={
            "greeter": SimpleNamespace(
                access="public", raw_system_prompt="Hi {{ var('customer') }} in {{ var('language', 'English') }}"
            ),
            "plain": SimpleNamespace(access="public", raw_system_prompt="No templating here."),
            "scripted": SimpleNamespace(access="public", raw_system_prompt=""),
        }
    )
    return invoker


def test_check_vars_accepts_required_and_defaulted_names_the_prompt_references(tmp_path: Any) -> None:
    _vars_invoker(tmp_path).check_vars("greeter", {"customer": "Ada", "language": "German"})


def test_check_vars_names_what_the_agent_accepts(tmp_path: Any) -> None:
    with pytest.raises(AbtError, match=r"custmer\. It accepts: customer, language") as exc:
        _vars_invoker(tmp_path).check_vars("greeter", {"custmer": "Ada"})

    assert exc.value.code == "E_INVOKE_VARS_UNKNOWN"


@pytest.mark.parametrize("agent", ["plain", "scripted"])
def test_check_vars_refuses_vars_for_an_agent_that_takes_none(tmp_path: Any, agent: str) -> None:
    with pytest.raises(AbtError, match="It takes no vars"):
        _vars_invoker(tmp_path).check_vars(agent, {"customer": "Ada"})


async def test_agent_invoker_compiles_the_callers_vars_for_that_run_only(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``{{ var() }}`` resolves at compile time: the manifest compiled at startup cannot carry a caller's vars."""
    startup = _manifest(agents={"x": SimpleNamespace(raw_system_prompt="Hi {{ var('customer') }}")})
    per_run = _manifest()
    compiles: list[dict[str, Any]] = []
    ran_on: list[Any] = []

    class _Tool:
        def __init__(self, root: Any, *, manifest: Any, **_kw: Any) -> None:
            self.manifest = manifest

        async def run_by_name(self, name: str, text: str, **_kw: Any) -> SimpleNamespace:
            ran_on.append(self.manifest)
            return SimpleNamespace(text="ok", ok=True, input_tokens=0, output_tokens=0, error=None)

    def compile_manifest(root: Any, **kwargs: Any) -> Any:
        compiles.append(kwargs)
        return per_run if kwargs.get("cli_vars") else startup

    monkeypatch.setattr("abt.AgentBuildTool", _Tool)
    monkeypatch.setattr("abt.artifacts.compile_manifest", compile_manifest)
    monkeypatch.setattr(
        "abt.artifacts.compile_workflow.required_scope.safe_required_scope_from_manifest",
        lambda *a, **k: SimpleNamespace(credential_namespaces=frozenset(), env_var_names=frozenset()),
    )
    monkeypatch.setattr("abt.runtime_context.activate_project", lambda root, **kw: None)
    invoker = AgentInvoker(tmp_path)

    await invoker.run("x", "hi", template_vars={"customer": "Ada"})
    await invoker.run("x", "hi")

    assert compiles[1] == {
        "cli_vars": {"customer": "Ada"},
        "compile_selector": "x",
        "live": False,
        "use_partial_parse": False,
    }
    assert len(compiles) == 2  # the run without vars reuses the startup manifest
    assert ran_on == [per_run, startup]


@pytest.mark.parametrize(
    "vars_body",
    [
        ["customer"],
        "customer=Ada",
        {"customer": 1},
        {"customer": True},
        {"customer": None},
        {"customer": ["Ada"]},
        {f"v{i}": "x" for i in range(http_app.MAX_VARS + 1)},
        {"customer": "x" * (http_app.MAX_INPUT_CHARS + 1)},
    ],
    ids=["list", "string", "int", "bool", "null", "list-value", "too-many", "too-long"],
)
async def test_malformed_vars_are_400_and_create_no_run(
    backend: QueueInvokeBackend, queue: _FakeQueue, vars_body: Any
) -> None:
    r = await _client(backend).post("/api/agents/pub/invoke", json={"input": "x", "vars": vars_body}, headers=_AUTH)

    assert r.status_code == 400
    assert "'vars'" in r.json()["error"]
    assert queue.wires == []


async def test_vars_reach_the_queue_through_the_http_api(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "x", "vars": {"customer": "Ada", "language": "German"}}, headers=_AUTH
    )

    assert r.status_code == 202
    assert queue.wires[0]["vars"] == {"customer": "Ada", "language": "German"}


async def test_an_empty_or_absent_vars_object_is_a_plain_run(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    client = _client(backend)

    assert (
        await client.post("/api/agents/pub/invoke", json={"input": "x", "vars": {}}, headers=_AUTH)
    ).status_code == 202
    assert (await client.post("/api/agents/pub/invoke", json={"input": "y"}, headers=_AUTH)).status_code == 202
    assert all("vars" not in wire for wire in queue.wires)


async def test_vars_the_agent_does_not_use_are_400_with_a_code(backend: QueueInvokeBackend, queue: _FakeQueue) -> None:
    r = await _client(backend).post(
        "/api/agents/pub/invoke", json={"input": "x", "vars": {"custmer": "Ada"}}, headers=_AUTH
    )

    assert r.status_code == 400
    assert r.json()["code"] == "E_INVOKE_VARS_UNKNOWN"
    assert queue.wires == []


async def test_reusing_a_key_with_other_vars_is_422(backend: QueueInvokeBackend) -> None:
    client = _client(backend)
    body = {"input": "x", "idempotency_key": "k", "vars": {"customer": "Ada"}}
    await client.post("/api/agents/pub/invoke", json=body, headers=_AUTH)

    r = await client.post("/api/agents/pub/invoke", json={**body, "vars": {"customer": "Grace"}}, headers=_AUTH)

    assert r.status_code == 422
    assert r.json()["code"] == "E_IDEMPOTENCY_KEY_REUSED"


@pytest.mark.parametrize(
    "value",
    ["{{ env_var('HOME') }}", "{% raw %}", "{# note #}", "a\x00b", "\x000\x00" * 50],
    ids=["expression", "statement", "comment", "nul", "forged-placeholders"],
)
def test_check_vars_refuses_values_that_are_not_inert_text(tmp_path: Any, value: str) -> None:
    """A caller's value is never template syntax; NUL forges the compiler's code-span placeholders."""
    with pytest.raises(AbtError) as exc:
        _vars_invoker(tmp_path).check_vars("greeter", {"customer": value})

    assert exc.value.code == "E_INVOKE_VARS_INVALID"
    assert "customer" in str(exc.value)
    assert value not in str(exc.value)


@pytest.mark.parametrize("value", ["Ada Lovelace", "{curly} and }{ and #hash", "100%", "{ {", "line\nbreak", "ünï"])
def test_check_vars_accepts_ordinary_text_with_single_braces(tmp_path: Any, value: str) -> None:
    _vars_invoker(tmp_path).check_vars("greeter", {"customer": value})


async def test_the_http_api_rejects_a_templated_value_and_creates_no_run(
    store: RedisRunStore, queue: _FakeQueue, redis_client, tmp_path: Any
) -> None:
    backend = QueueInvokeBackend(store, queue, _vars_invoker(tmp_path))

    r = await _client(backend).post(
        "/api/agents/greeter/invoke",
        json={"input": "x", "vars": {"customer": "{{ env_var('SECRET') }}"}},
        headers=_AUTH,
    )

    assert r.status_code == 400
    assert r.json()["code"] == "E_INVOKE_VARS_INVALID"
    assert queue.wires == []
    assert [k async for k in redis_client.scan_iter("abt:run:*")] == []


async def test_the_worker_rechecks_the_vars_of_a_request_that_crossed_the_queue(tmp_path: Any) -> None:
    """Vars the agent no longer takes (a deploy changed its prompt) or a forged entry never reach a compile."""
    invoker = _vars_invoker(tmp_path)

    with pytest.raises(AbtError) as unknown:
        await invoker.run("greeter", "hi", template_vars={"gateway": "x"})
    with pytest.raises(AbtError) as templated:
        await invoker.run("greeter", "hi", template_vars={"customer": "{{ 7*7 }}"})

    assert (unknown.value.code, templated.value.code) == ("E_INVOKE_VARS_UNKNOWN", "E_INVOKE_VARS_INVALID")


async def test_a_run_whose_vars_do_not_compile_is_a_recorded_failure(
    store: RedisRunStore, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A value the template cannot use (here: not an int) fails that run with the reason, not the worker."""
    invoker = _vars_invoker(tmp_path)

    def compile_manifest(root: Any, **_kw: Any) -> Any:
        raise ValueError("invalid literal for int() with base 10: 'abc'")

    monkeypatch.setattr("abt.artifacts.compile_manifest", compile_manifest)
    run_id, _ = await store.create("greeter", "hi", None, template_vars={"customer": "abc"})
    request = DispatchRequest(
        selector="greeter", kind=KIND_AGENT, run_id=run_id, input_text="hi", vars={"customer": "abc"}
    )

    await execute_invocation(store, invoker, request)

    record = await store.get(run_id)
    assert (record["status"], record["ok"]) == ("failed", False)
    assert record["error"] == "ValueError: invalid literal for int() with base 10: 'abc'"


async def test_the_per_run_build_counts_against_the_run_deadline(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compiling can fetch remote context and skills: a hang there must not outlive --invoke-max-run-seconds."""
    import time

    invoker = _vars_invoker(tmp_path)
    invoker._max_run_seconds = 0.05
    monkeypatch.setattr("abt.artifacts.compile_manifest", lambda *a, **k: time.sleep(0.5))

    with pytest.raises(RunTimedOut, match="exceeded"):
        await invoker.run("greeter", "hi", template_vars={"customer": "Ada"})
