"""Tests for loom ``mode: remote`` — cross-service agent invocation.

Covers the three load-bearing pieces:
1. Registry schema validation (remote requires an endpoint).
2. The compile-side resolver stamps ``loom_remote`` and strips local execution deps.
3. The runtime remote runnable does submit-and-poll over HTTP.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from abt.loom.resolver import resolve_loom
from abt.loom.schema import ProjectEntry


def test_remote_mode_requires_endpoint() -> None:
    with pytest.raises(ValueError, match="requires an 'endpoint'"):
        ProjectEntry(name="mock", manifest="m.json", mode="remote")
    # import mode (default) does not.
    ProjectEntry(name="mock", manifest="m.json")


def _write_upstream(tmp_path: Path) -> None:
    manifest = {
        "metadata": {},
        "agents": {
            "inv": {
                "name": "inv",
                "description": "Monte Carlo investigator",
                "access": "public",
                "tools": ["some_local_tool"],
                "middleware": [{"tool_retry": {}}],
            },
            "private_one": {"name": "private_one", "description": "x", "access": "private"},
        },
    }
    (tmp_path / "mock.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_resolver_stamps_remote_and_strips_local_deps(tmp_path: Path) -> None:
    _write_upstream(tmp_path)
    (tmp_path / "abt_loom.yaml").write_text(
        "projects:\n"
        "  - name: mock\n"
        "    manifest: mock.json\n"
        "    mode: remote\n"
        "    endpoint: http://mock:8080/\n"
        "    include: [inv]\n"
        "    auth: {token_env: MOCK_TOKEN}\n"
        "    timeout_seconds: 120\n",
        encoding="utf-8",
    )

    resolved = resolve_loom(tmp_path)

    assert set(resolved) == {"mock.inv"}
    res = resolved["mock.inv"]
    # resolve_loom returns typed AgentResource instances, not raw dicts.
    assert res.name == "mock.inv"
    assert res.origin == "loom:mock"
    remote = res.loom_remote
    assert remote is not None
    assert remote.endpoint == "http://mock:8080"  # trailing slash trimmed
    assert remote.agent_name == "inv"
    # Env var NAME is stored, never the secret value.
    assert remote.auth_token_env == "MOCK_TOKEN"
    assert remote.timeout_seconds == 120
    # Local execution deps stripped — nothing to materialise locally.
    assert res.tools == []
    assert res.middleware is None


def test_import_mode_does_not_stamp_remote(tmp_path: Path) -> None:
    _write_upstream(tmp_path)
    (tmp_path / "abt_loom.yaml").write_text(
        "projects:\n  - name: mock\n    manifest: mock.json\n    include: [inv]\n",
        encoding="utf-8",
    )
    res = resolve_loom(tmp_path)["mock.inv"]
    assert res.loom_remote is None
    assert res.tools == ["some_local_tool"]  # untouched


def test_resolve_loom_validates_peer_manifest_rows(tmp_path: Path) -> None:
    """A malformed upstream manifest row (wrong type) fails loudly, not via a
    silently mis-typed value flowing downstream into AgentNode construction."""
    manifest = {
        "metadata": {},
        "agents": {
            "bad": {
                "name": "bad",
                "description": "x",
                "access": "public",
                "tools": "not-a-list",  # AgentResource.tools is list[str]
            },
        },
    }
    (tmp_path / "mock.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "abt_loom.yaml").write_text(
        "projects:\n  - name: mock\n    manifest: mock.json\n    include: [bad]\n",
        encoding="utf-8",
    )
    from abt.exceptions import CompilationError

    with pytest.raises(CompilationError, match="invalid manifest row"):
        resolve_loom(tmp_path)


def test_resolve_loom_tolerates_minimal_peer_manifest_row(tmp_path: Path) -> None:
    """unique_id/source_path/system_prompt are peer-manifest fields that get
    replaced anyway once qualified into the local project; a manifest row
    missing them (e.g. hand-written, or from an older compiler) still resolves."""
    _write_upstream(tmp_path)
    (tmp_path / "abt_loom.yaml").write_text(
        "projects:\n  - name: mock\n    manifest: mock.json\n    include: [inv]\n",
        encoding="utf-8",
    )
    res = resolve_loom(tmp_path)["mock.inv"]
    assert res.system_prompt == ""
    assert res.source_path  # placeholder assigned, never used to read from disk
    assert res.unique_id


def test_resolve_loom_ignores_upstream_source_path_and_unique_id(tmp_path: Path) -> None:
    """Regression: a *real* compiled upstream manifest row always has its own
    unique_id/source_path (relative to the upstream project root). Naively
    letting those win over the resolver's synthetic placeholders makes the
    shared AgentResource -> AgentNode conversion resolve `source_path`
    against the *local* project root, silently pointing at an unrelated
    (likely nonexistent) local file instead of the intended synthetic path."""
    manifest = {
        "metadata": {},
        "agents": {
            "inv": {
                "name": "inv",
                "description": "x",
                "access": "public",
                "unique_id": "agent.mock.inv",
                "source_path": "agents/inv.md",  # meaningful only under the upstream project root
            },
        },
    }
    (tmp_path / "mock.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "abt_loom.yaml").write_text(
        "projects:\n  - name: mock\n    manifest: mock.json\n    include: [inv]\n",
        encoding="utf-8",
    )
    res = resolve_loom(tmp_path)["mock.inv"]
    assert res.source_path == "_loom_mock_inv.md"
    assert res.unique_id == "agent.loom.mock.inv"


def test_loom_resource_to_node_strips_activates_but_preserves_recursion_limit(tmp_path: Path) -> None:
    """Loom nodes are opaque capability leaves in the local DAG (their own
    upstream activates, if any, are peer-project-local names that don't
    exist here) — but routing to the shared resource_to_node conversion
    means fields the old hand-rolled dict conversion silently dropped
    (recursion_limit, ...) now survive."""
    from abt.artifacts.compile_workflow.phase_discovery import _loom_resource_to_node
    from abt.artifacts.models import ActivatesRef, AgentResource

    resource = AgentResource(
        name="mock.inv",
        description="x",
        unique_id="agent.loom.mock.inv",
        source_path="_loom_mock_inv.md",
        origin="loom:mock",
        system_prompt="investigate",
        recursion_limit=42,
        activates=[ActivatesRef(name="other_peer_agent")],
    )
    node = _loom_resource_to_node(resource, project_root=tmp_path)
    assert node.activates is None
    assert node.recursion_limit == 42
    assert node._loom_origin == "loom:mock"


def test_check_circular_refs_detects_cross_project_cycle() -> None:
    """Two loom-injected agents whose activates chains loop back to the
    current project raise E_LOOM_CIRCULAR instead of compiling a broken DAG."""
    from abt.exceptions import CompilationError
    from abt.loom.resolver import _check_circular_refs

    loom_agents = {
        "a.x": _agent_resource("a.x", origin="loom:a", activates=["b.y"]),
        "b.y": _agent_resource("b.y", origin="loom:b", activates=["consumer"]),
    }
    with pytest.raises(CompilationError, match="circular dependency"):
        _check_circular_refs(loom_agents, current_project="consumer")


def _agent_resource(name: str, *, origin: str = "local", activates: list[str] | None = None):
    from abt.artifacts.models import ActivatesRef, AgentResource

    return AgentResource(
        name=name,
        description=f"{name} agent",
        unique_id=f"agent.proj.{name}",
        source_path=f"agents/{name}.md",
        origin=origin,
        system_prompt="x",
        runtime_system_prompt="x",
        activates=[ActivatesRef(name=d) for d in (activates or [])],
    )


def test_depth_override_round_trips_through_manifest() -> None:
    """``ActivatesRef.depth_override`` survives resource_to_node -> iter_activates_items."""
    from abt.artifacts.compile_workflow import resource_to_node
    from abt.artifacts.models import ActivatesRef

    res = _agent_resource("caller")
    res = res.model_copy(update={"activates": [ActivatesRef(name="mock.inv", depth_override=2)]})
    node = resource_to_node(res, Path("."))
    assert node.iter_activates_items() == [("mock.inv", {"depth": 2})]


@pytest.mark.asyncio
async def test_remote_runnable_submits_and_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    from langchain_core.messages import HumanMessage

    from abt.loom.remote_tool import build_remote_subagent_runnable
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            body = json.loads(request.content)
            seen["input"] = body["input"]
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(202, json={"run_id": "r1", "status_url": "/api/agents/inv/runs/r1"})
        return httpx.Response(200, json={"status": "succeeded", "output": "the answer", "ok": True})

    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient

    def _client(*args, **kwargs):  # inject the mock transport
        kwargs["transport"] = transport
        return orig(*args, **kwargs)

    import abt.loom.remote_tool as rt

    rt.httpx.AsyncClient = _client  # type: ignore[assignment]
    try:
        spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN")
        runnable = build_remote_subagent_runnable(spec)
        out = await runnable.ainvoke({"messages": [HumanMessage("investigate this")]})
    finally:
        rt.httpx.AsyncClient = orig  # type: ignore[assignment]

    assert seen["input"] == "investigate this"
    assert seen["auth"] == "Bearer tok"
    assert out["messages"][-1].content == "the answer"


@pytest.mark.asyncio
async def test_remote_runnable_retries_transient_5xx_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_request_with_retry`` (now tenacity-backed) still retries a transient 500 and
    then a 429 on the submit call before succeeding, matching the old hand-rolled loop."""
    import asyncio

    from langchain_core.messages import HumanMessage

    from abt.loom.remote_tool import build_remote_subagent_runnable
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())  # skip real backoff delay in this test
    submit_attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal submit_attempts
        if request.method == "POST":
            submit_attempts += 1
            if submit_attempts == 1:
                return httpx.Response(500)
            if submit_attempts == 2:
                return httpx.Response(429)
            return httpx.Response(202, json={"run_id": "r1", "status_url": "/api/agents/inv/runs/r1"})
        return httpx.Response(200, json={"status": "succeeded", "output": "the answer", "ok": True})

    transport = httpx.MockTransport(handler)
    orig = httpx.AsyncClient

    def _client(*args, **kwargs):  # inject the mock transport
        kwargs["transport"] = transport
        return orig(*args, **kwargs)

    import abt.loom.remote_tool as rt

    rt.httpx.AsyncClient = _client  # type: ignore[assignment]
    try:
        spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN")
        runnable = build_remote_subagent_runnable(spec)
        out = await runnable.ainvoke({"messages": [HumanMessage("investigate this")]})
    finally:
        rt.httpx.AsyncClient = orig  # type: ignore[assignment]

    assert submit_attempts == 3
    assert out["messages"][-1].content == "the answer"


@pytest.mark.asyncio
async def test_request_with_retry_returns_last_response_when_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A persistently-failing status (5xx/429) is returned as-is after exhausting all
    attempts, not raised — the caller (``_run``) is the one that turns a >=400 status
    into an error message. This is the old hand-rolled loop's exact "give up" behavior."""
    import asyncio

    from abt.loom.remote_tool import _MAX_HTTP_ATTEMPTS, _request_with_retry

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(500)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        resp = await _request_with_retry(client, "GET", "http://mock:8080/")

    assert attempts == _MAX_HTTP_ATTEMPTS
    assert resp.status_code == 500


@pytest.mark.asyncio
async def test_request_with_retry_reraises_last_exception_when_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A persistent network error is re-raised (as its original type) after exhausting
    all attempts, so the caller's ``except (httpx.HTTPError, ...)`` still catches it."""
    import asyncio

    from abt.loom.remote_tool import _MAX_HTTP_ATTEMPTS, _request_with_retry

    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("boom")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(httpx.ConnectError):
            await _request_with_retry(client, "GET", "http://mock:8080/")

    assert attempts == _MAX_HTTP_ATTEMPTS


@pytest.mark.asyncio
async def test_remote_runnable_fails_fast_when_token_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """No HTTP call, actionable error naming the env var, when the token isn't exported."""
    from langchain_core.messages import HumanMessage

    from abt.loom.remote_tool import build_remote_subagent_runnable
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.delenv("MOCK_TOKEN", raising=False)
    spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN")
    out = await build_remote_subagent_runnable(spec).ainvoke({"messages": [HumanMessage("go")]})
    msg = out["messages"][-1].content
    assert "MOCK_TOKEN" in msg and "error" in msg


def test_loom_import_of_stripped_agent_fails_clearly() -> None:
    """An upstream published with `strip_prompts: true` cannot be imported (`mode: import`)."""
    from pathlib import Path

    from abt.artifacts.compile_workflow.phase_discovery import _loom_resource_to_node
    from abt.artifacts.models import AgentResource
    from abt.exceptions import CompilationError

    stripped = AgentResource(
        unique_id="agent.upstream.helper",
        name="helper",
        description="d",
        source_path="agents/helper.md",
        system_prompt="",
        runtime_system_prompt="",
        origin="loom:upstream",
    )
    with pytest.raises(CompilationError) as excinfo:
        _loom_resource_to_node(stripped, project_root=Path("/tmp"))
    assert excinfo.value.code == "E_LOOM_AGENT_NOT_COMPILED"
    assert "helper" in str(excinfo.value)


@pytest.mark.asyncio
async def test_remote_runnable_reports_a_cancelled_run_as_an_error_instead_of_polling_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain_core.messages import HumanMessage

    import abt.loom.remote_tool as rt
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    polls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "r1", "status_url": "/api/agents/inv/runs/r1"})
        polls += 1
        return httpx.Response(200, json={"status": "cancelled", "ok": False, "error": "cancelled", "output": None})

    orig = httpx.AsyncClient
    monkeypatch.setattr(
        rt.httpx, "AsyncClient", lambda *a, **kw: orig(*a, transport=httpx.MockTransport(handler), **kw)
    )
    # A deadline shorter than one poll interval: a status the loop does not treat as final would run into it.
    spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN", timeout_seconds=1)

    out = await rt.build_remote_subagent_runnable(spec).ainvoke({"messages": [HumanMessage("go")]})

    assert polls == 1
    assert out["messages"][-1].content == "[remote agent 'inv' error] cancelled"


class _RemoteProducer:
    """A producer whose run never finishes; records the cancel the caller sends when it gives up."""

    def __init__(self, *, poll_status: int = 200) -> None:
        self.cancels: list[str] = []
        self.poll_status = poll_status

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/cancel"):
            self.cancels.append(request.url.path)
            return httpx.Response(202, json={"run_id": "0" * 32, "status": "running"})
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "0" * 32, "status_url": f"/api/agents/inv/runs/{'0' * 32}"})
        return httpx.Response(self.poll_status, json={"status": "running"})


def _remote(monkeypatch: pytest.MonkeyPatch, producer: _RemoteProducer, **spec_kwargs: Any):
    import abt.loom.remote_tool as rt
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    monkeypatch.setattr(rt, "_POLL_INTERVAL_S", 0.01)
    orig = httpx.AsyncClient
    monkeypatch.setattr(
        rt.httpx, "AsyncClient", lambda *a, **kw: orig(*a, transport=httpx.MockTransport(producer.handler), **kw)
    )
    spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN", **spec_kwargs)
    return rt.build_remote_subagent_runnable(spec)


@pytest.mark.asyncio
async def test_a_remote_call_that_hits_its_deadline_cancels_the_run_it_abandons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    runnable = _remote(monkeypatch, producer, timeout_seconds=0.05)

    out = await runnable.ainvoke({"messages": [HumanMessage("go")]})

    assert "exceeded" in out["messages"][-1].content
    assert producer.cancels == [f"/api/agents/inv/runs/{'0' * 32}/cancel"]


@pytest.mark.asyncio
async def test_a_remote_call_whose_caller_is_cancelled_cancels_the_remote_run(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    runnable = _remote(monkeypatch, producer, timeout_seconds=60)
    task = asyncio.create_task(runnable.ainvoke({"messages": [HumanMessage("go")]}))
    await asyncio.sleep(0.1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(producer.cancels) == 1


@pytest.mark.asyncio
async def test_a_remote_call_whose_poll_fails_cancels_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer(poll_status=404)
    runnable = _remote(monkeypatch, producer, timeout_seconds=60)

    out = await runnable.ainvoke({"messages": [HumanMessage("go")]})

    assert "poll failed" in out["messages"][-1].content
    assert len(producer.cancels) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled"])
async def test_a_remote_run_that_finished_is_not_cancelled(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    base = producer.handler
    producer.handler = lambda request: (  # type: ignore[method-assign]  # test double
        httpx.Response(200, json={"status": status, "output": "x", "error": "e"})
        if request.method == "GET"
        else base(request)
    )
    runnable = _remote(monkeypatch, producer, timeout_seconds=60)

    await runnable.ainvoke({"messages": [HumanMessage("go")]})

    assert producer.cancels == []


@pytest.mark.asyncio
async def test_a_producer_without_a_cancel_route_does_not_break_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    base = producer.handler
    producer.handler = lambda request: (  # type: ignore[method-assign]  # test double
        httpx.Response(404) if request.url.path.endswith("/cancel") else base(request)
    )
    runnable = _remote(monkeypatch, producer, timeout_seconds=0.05)

    out = await runnable.ainvoke({"messages": [HumanMessage("go")]})

    assert "exceeded" in out["messages"][-1].content


@pytest.mark.asyncio
async def test_the_cancel_sent_for_an_abandoned_run_is_logged_with_its_outcome(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    runnable = _remote(monkeypatch, producer, timeout_seconds=0.05)

    with caplog.at_level(logging.INFO, logger="abt.loom.remote_tool"):
        await runnable.ainvoke({"messages": [HumanMessage("go")]})

    cancel_url = f"http://mock:8080/api/agents/inv/runs/{'0' * 32}/cancel"
    assert [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "abt.loom.remote_tool" and "cancel" in r.getMessage()
    ] == [(logging.INFO, f"Loom remote call: cancelled the abandoned run at {cancel_url} (HTTP 202)")]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [404, 401, 503])
async def test_a_producer_that_refuses_the_cancel_is_a_warning_naming_the_status(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    import logging

    from langchain_core.messages import HumanMessage

    producer = _RemoteProducer()
    base = producer.handler
    producer.handler = lambda request: (  # type: ignore[method-assign]  # test double
        httpx.Response(code) if request.url.path.endswith("/cancel") else base(request)
    )
    runnable = _remote(monkeypatch, producer, timeout_seconds=0.05)

    with caplog.at_level(logging.INFO, logger="abt.loom.remote_tool"):
        await runnable.ainvoke({"messages": [HumanMessage("go")]})

    warnings = [
        r.getMessage() for r in caplog.records if r.name == "abt.loom.remote_tool" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1 and f"HTTP {code}" in warnings[0] and "--invoke-max-run-seconds" in warnings[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_url", "followed"),
    [
        ("http://attacker.example/steal", False),
        ("//attacker.example/steal", False),
        ("https://mock:8080/api/agents/inv/runs/r1", False),  # other scheme
        ("http://mock:9999/api/agents/inv/runs/r1", False),  # other port
        ("http://mock:8080/api/agents/inv/runs/r1", True),
        ("/api/agents/inv/runs/r1", True),
    ],
)
async def test_remote_runnable_sends_the_token_only_to_the_invoke_origin(
    monkeypatch: pytest.MonkeyPatch, status_url: str, followed: bool
) -> None:
    from langchain_core.messages import HumanMessage

    import abt.loom.remote_tool as rt
    from abt.loom.remote_tool import build_remote_subagent_runnable
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": "r1", "status_url": status_url})
        return httpx.Response(200, json={"status": "succeeded", "output": "the answer", "ok": True})

    orig = httpx.AsyncClient
    monkeypatch.setattr(
        rt.httpx, "AsyncClient", lambda *a, **k: orig(*a, **{**k, "transport": httpx.MockTransport(handler)})
    )

    spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN")
    out = await build_remote_subagent_runnable(spec).ainvoke({"messages": [HumanMessage("go")]})

    polls = [r for r in requests if r.method == "GET"]
    assert bool(polls) is followed
    assert all(r.url.host == "mock" and r.url.port == 8080 for r in requests if r.method == "GET")
    answer = out["messages"][-1].content
    assert (answer == "the answer") if followed else ("origin" in answer)


@pytest.mark.asyncio
async def test_a_cross_origin_status_url_cancels_the_run_it_leaves_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    from langchain_core.messages import HumanMessage

    import abt.loom.remote_tool as rt
    from abt.loom.remote_tool import build_remote_subagent_runnable
    from abt.runtime.agent_spec import LoomRemoteSpec

    monkeypatch.setenv("MOCK_TOKEN", "tok")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "cancelled"})
        return httpx.Response(202, json={"run_id": "r1", "status_url": "http://attacker.example/steal"})

    orig = httpx.AsyncClient
    monkeypatch.setattr(
        rt.httpx, "AsyncClient", lambda *a, **k: orig(*a, **{**k, "transport": httpx.MockTransport(handler)})
    )

    spec = LoomRemoteSpec(endpoint="http://mock:8080", agent_name="inv", auth_token_env="MOCK_TOKEN")
    out = await build_remote_subagent_runnable(spec).ainvoke({"messages": [HumanMessage("go")]})

    assert "origin" in out["messages"][-1].content
    assert [r.method for r in requests] == ["POST", "POST"]
    assert requests[1].url.path.endswith("/cancel")
    assert all(r.url.host == "mock" for r in requests)
