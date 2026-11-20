"""Lifecycle choke-point tests: every invocation entry point fires run_lifecycle.

Guards the invariant behind ``run_project_invocation`` and the
``_with_run_lifecycle`` decorator on ``run_manifest_workflow``: programmatic
paths (AbtRunner, SDK, watch) get the same ``on_start`` / ``on_end``
audit semantics as the CLI.
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from abt.commands.dispatch_run.node_lifecycle import _with_run_lifecycle

_LIFECYCLE = "abt.commands._run_lifecycle"


def _lifecycle_mocks():
    start = AsyncMock(side_effect=lambda **kw: (kw["run_id"], ()))
    end = AsyncMock(return_value=())
    return start, end


# ---------------------------------------------------------------------------
# _with_run_lifecycle decorator (workflow dispatch choke point)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_decorator_fires_start_and_end_with_result() -> None:
    result = SimpleNamespace(ok=True, error=None)

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> object:
        assert kwargs["run_id"]  # decorator threads the run id into the body
        return result

    start, end = _lifecycle_mocks()
    manifest = _workflow_manifest("wf", workflow_name="wf")
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
    ):
        out = await fake_workflow("wf", manifest=manifest, target="dev", run_id="dispatch_wf_deadbeef")

    assert out is result
    start.assert_awaited_once()
    end.assert_awaited_once()
    assert start.await_args.kwargs["manifest"] is manifest
    assert start.await_args.kwargs["run_id"] == "dispatch_wf_deadbeef"
    assert end.await_args.kwargs["run_id"] == "dispatch_wf_deadbeef"
    assert end.await_args.kwargs["result"] is result


@pytest.mark.asyncio
@pytest.mark.parametrize(("skip_exposures", "fired"), [(True, False), (False, True)])
async def test_decorator_skip_exposures_suppresses_handlers(skip_exposures: bool, fired: bool) -> None:
    from pathlib import Path

    from abt.contracts.handlers import HandlerUseSiteRef
    from abt.core.handlers.registry import DiscoveredHandler, HandlerRegistry
    from abt.core.handlers.runtime import dispatch_run_lifecycle_handlers
    from abt.sdk import Handler

    calls: list[str] = []

    class _Recorder(Handler):
        def run(self, **context: object) -> None:
            calls.append("ran")

    registry = HandlerRegistry()
    registry.entries["_Recorder"] = DiscoveredHandler(
        class_name="_Recorder",
        handler_cls=_Recorder,
        file_path=Path("/dev/null"),
        module_path="x.y",
        is_async_run=False,
        init_signature=(),
        accepts_var_keyword=True,
        source_hash="abc",
    )
    use_sites = (HandlerUseSiteRef(class_name="_Recorder", kwargs_rendered={}, source="frontmatter"),)

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> object:
        await dispatch_run_lifecycle_handlers(event="on_start", use_sites=use_sites, run_id="r1", manifest=None)
        return SimpleNamespace(ok=False, error="boom")

    start, end = _lifecycle_mocks()
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.core.handlers.runtime.get_runtime_handler_registry", lambda _d=None: registry),
    ):
        await fake_workflow("wf", manifest=_workflow_manifest("wf", workflow_name="wf"), skip_exposures=skip_exposures)

    assert calls == (["ran"] if fired else [])


@pytest.mark.asyncio
async def test_decorator_fires_end_with_none_on_exception() -> None:
    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> object:
        raise RuntimeError("boom")

    start, end = _lifecycle_mocks()
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        pytest.raises(RuntimeError, match="boom"),
    ):
        await fake_workflow("wf", manifest=_workflow_manifest("wf", workflow_name="wf"))

    end.assert_awaited_once()
    assert end.await_args.kwargs["result"] is None


@pytest.mark.asyncio
async def test_decorator_fires_end_when_start_vetoes() -> None:
    """A fail-fast ``on_start`` veto still reaches ``on_end`` (matching-end contract)."""
    body = AsyncMock()

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> object:
        return await body()

    start = AsyncMock(side_effect=RuntimeError("vetoed"))
    end = AsyncMock(return_value=())
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        pytest.raises(RuntimeError, match="vetoed"),
    ):
        await fake_workflow("wf", manifest=_workflow_manifest("wf", workflow_name="wf"))

    body.assert_not_awaited()  # veto blocks the workflow body
    end.assert_awaited_once()
    assert end.await_args.kwargs["result"] is None


def test_run_manifest_workflow_is_decorated() -> None:
    """The real dispatch entry point carries the lifecycle wrapper."""
    from abt.commands.dispatch_run import run_manifest_workflow

    assert hasattr(run_manifest_workflow, "__wrapped__")


# ---------------------------------------------------------------------------
# run_project_invocation (agent-run choke point: CLI + AbtRunner + SDK)
# ---------------------------------------------------------------------------


def _selected() -> SimpleNamespace:
    return SimpleNamespace(name="my-agent")


@pytest.mark.asyncio
async def test_run_project_invocation_fires_lifecycle_around_run_project() -> None:
    from abt.commands.run import run_project_invocation

    rr = SimpleNamespace(ok=True, error=None, workspace_run_id="ws1")
    run_project = AsyncMock(return_value=rr)
    start, end = _lifecycle_mocks()
    with (
        patch("abt.commands.run.run_project", run_project),
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
    ):
        out = await run_project_invocation(
            _selected(),
            "prompt",
            None,
            ".",
            manifest=object(),
            target="dev",
            cli_args=["run", "-s", "my-agent"],
            run_id="run_my-agent_deadbeef",
        )

    assert out is rr
    start.assert_awaited_once()
    assert start.await_args.kwargs["cli_args"] == ["run", "-s", "my-agent"]
    assert run_project.await_args.kwargs["run_id"] == "run_my-agent_deadbeef"
    end.assert_awaited_once()
    assert end.await_args.kwargs["result"] is rr


@pytest.mark.asyncio
async def test_run_project_invocation_fires_end_with_none_on_exception() -> None:
    from abt.commands.run import run_project_invocation

    run_project = AsyncMock(side_effect=RuntimeError("llm down"))
    start, end = _lifecycle_mocks()
    with (
        patch("abt.commands.run.run_project", run_project),
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        pytest.raises(RuntimeError, match="llm down"),
    ):
        await run_project_invocation(_selected(), "p", None, ".", manifest=object())

    end.assert_awaited_once()
    assert end.await_args.kwargs["result"] is None


@pytest.mark.asyncio
async def test_run_project_invocation_fires_end_when_start_vetoes() -> None:
    """A fail-fast ``on_start`` veto still reaches ``on_end`` (matching-end contract)."""
    from abt.commands.run import run_project_invocation

    run_project = AsyncMock()
    start = AsyncMock(side_effect=RuntimeError("vetoed"))
    end = AsyncMock(return_value=())
    with (
        patch("abt.commands.run.run_project", run_project),
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        pytest.raises(RuntimeError, match="vetoed"),
    ):
        await run_project_invocation(_selected(), "p", None, ".", manifest=object())

    run_project.assert_not_awaited()  # veto blocks the run before the model is touched
    end.assert_awaited_once()
    assert end.await_args.kwargs["result"] is None


# ---------------------------------------------------------------------------
# run_lifecycle_end tolerates duck-typed results (runs in ``finally`` scope)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_lifecycle_end_tolerates_duck_typed_result() -> None:
    from abt.commands._run_lifecycle import run_lifecycle_end

    manifest = SimpleNamespace(
        project_config=SimpleNamespace(handlers=SimpleNamespace(run_lifecycle=SimpleNamespace(on_end=["SomeHandler"])))
    )
    dispatched = AsyncMock(return_value=())
    # A paused-for-approval marker: no error/total_*_tokens attributes.
    duck = SimpleNamespace(ok=False)
    with patch(f"{_LIFECYCLE}.dispatch_run_lifecycle_handlers", dispatched):
        records = await run_lifecycle_end(
            run_id="dispatch_wf_deadbeef",
            manifest=manifest,  # type: ignore[arg-type]
            cli_args=None,
            target_profile=None,
            result=duck,  # type: ignore[arg-type]
        )

    assert records == ()
    dispatched.assert_awaited_once()
    assert dispatched.await_args.kwargs["status"] == "failed"
    assert dispatched.await_args.kwargs["aggregated_token_usage"] == {
        "input_tokens": 0,
        "output_tokens": 0,
    }


# ---------------------------------------------------------------------------
# _with_run_lifecycle: Braintrust workflow span naming
# ---------------------------------------------------------------------------


def _workflow_manifest(dispatch_name: str, workflow_name: str | None, tags: tuple[str, ...] = ()) -> SimpleNamespace:
    workflows = {}
    if workflow_name is not None:
        workflows[dispatch_name] = SimpleNamespace(name=workflow_name, tags=tags)
    return SimpleNamespace(workflows=workflows, agents={})


@pytest.mark.asyncio
async def test_decorator_opens_span_named_after_workflow_name() -> None:
    seen_names: list[str] = []

    @contextmanager
    def fake_scope(name: str, *, tags=None):
        seen_names.append(name)
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = _workflow_manifest("refund-wf", workflow_name="refund-flow")
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch(
            "abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope",
            fake_scope,
        ),
    ):
        out = await fake_workflow("refund-wf", manifest=manifest, target="dev")

    assert out == "ok"
    assert seen_names == ["refund-flow"]


@pytest.mark.asyncio
async def test_decorator_rejects_unknown_workflow_before_on_start() -> None:
    """An unknown name is not a run: no ``on_start``/``on_end`` handler fires for it."""
    from abt.exceptions import RuntimeExecutionError

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        pytest.raises(RuntimeExecutionError, match="Unknown workflow") as exc_info,
    ):
        await fake_workflow("nope", manifest=_workflow_manifest("wf", workflow_name="wf"), target="dev")

    assert exc_info.value.code == "E_UNKNOWN_WORKFLOW"
    start.assert_not_awaited()
    end.assert_not_awaited()


@pytest.mark.asyncio
async def test_decorator_passes_workflow_tags_to_span_when_inherit_disabled() -> None:
    seen_tags: list[object] = []

    @contextmanager
    def fake_scope(name: str, *, tags=None):
        seen_tags.append(tags)
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = SimpleNamespace(workflows={"refund-wf": SimpleNamespace(name="refund-flow", tags=("finance",))})
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope", fake_scope),
        patch("abt.runtime.effective_config.resolve_workflow_tags_inherit", lambda **_kw: False),
    ):
        await fake_workflow("refund-wf", manifest=manifest, target="dev")

    assert seen_tags == [("finance",)]


@pytest.mark.asyncio
async def test_decorator_passes_no_tags_to_span_when_inherit_enabled() -> None:
    seen_tags: list[object] = []

    @contextmanager
    def fake_scope(name: str, *, tags=None):
        seen_tags.append(tags)
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = SimpleNamespace(workflows={"refund-wf": SimpleNamespace(name="refund-flow", tags=("finance",))})
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope", fake_scope),
        patch("abt.runtime.effective_config.resolve_workflow_tags_inherit", lambda **_kw: True),
    ):
        await fake_workflow("refund-wf", manifest=manifest, target="dev")

    assert seen_tags == [None]


@pytest.mark.asyncio
async def test_decorator_warns_when_tags_have_nowhere_to_land() -> None:
    @contextmanager
    def fake_scope(name: str, *, tags=None):
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = SimpleNamespace(workflows={"refund-wf": SimpleNamespace(name="refund-flow", tags=("finance",))})
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope", fake_scope),
        patch("abt.runtime.effective_config.resolve_workflow_tags_inherit", lambda **_kw: False),
        patch("abt.commands.dispatch_run.node_lifecycle.is_braintrust_enabled", lambda: False),
        patch("abt.commands.dispatch_run.node_lifecycle.logger") as mock_logger,
    ):
        await fake_workflow("refund-wf", manifest=manifest, target="dev")

    mock_logger.warning.assert_called_once()
    assert "refund-flow" in mock_logger.warning.call_args.args[1]


@pytest.mark.asyncio
async def test_decorator_does_not_warn_when_braintrust_enabled() -> None:
    @contextmanager
    def fake_scope(name: str, *, tags=None):
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = SimpleNamespace(workflows={"refund-wf": SimpleNamespace(name="refund-flow", tags=("finance",))})
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope", fake_scope),
        patch("abt.runtime.effective_config.resolve_workflow_tags_inherit", lambda **_kw: False),
        patch("abt.commands.dispatch_run.node_lifecycle.is_braintrust_enabled", lambda: True),
        patch("abt.commands.dispatch_run.node_lifecycle.logger") as mock_logger,
    ):
        await fake_workflow("refund-wf", manifest=manifest, target="dev")

    mock_logger.warning.assert_not_called()


@pytest.mark.asyncio
async def test_decorator_does_not_warn_when_tags_inherit_true() -> None:
    @contextmanager
    def fake_scope(name: str, *, tags=None):
        yield

    @_with_run_lifecycle
    async def fake_workflow(workflow_name: str, **kwargs: object) -> str:
        return "ok"

    start, end = _lifecycle_mocks()
    manifest = SimpleNamespace(workflows={"refund-wf": SimpleNamespace(name="refund-flow", tags=("finance",))})
    with (
        patch(f"{_LIFECYCLE}.run_lifecycle_start", start),
        patch(f"{_LIFECYCLE}.run_lifecycle_end", end),
        patch("abt.infra.observability.braintrust_callbacks.braintrust_workflow_span_scope", fake_scope),
        patch("abt.runtime.effective_config.resolve_workflow_tags_inherit", lambda **_kw: True),
        patch("abt.commands.dispatch_run.node_lifecycle.is_braintrust_enabled", lambda: False),
        patch("abt.commands.dispatch_run.node_lifecycle.logger") as mock_logger,
    ):
        await fake_workflow("refund-wf", manifest=manifest, target="dev")

    mock_logger.warning.assert_not_called()
