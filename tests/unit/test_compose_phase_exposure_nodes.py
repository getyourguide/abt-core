"""Tests for build_exposure_node_dispatcher — the real exposure-sink-node executor wired into dispatch."""

from __future__ import annotations

from abt.artifacts.models import ManifestMetadata, WritableManifest
from abt.commands.dispatch_run.compose_phase import build_exposure_node_dispatcher
from abt.contracts.types import FrozenRunGuardrailSummary, RunResult, RunStop
from abt.exposures import ExposureResource


def _exposure(name: str) -> ExposureResource:
    return ExposureResource(
        unique_id=f"exposure.p.{name}",
        name=name,
        type="webhook",
        credentials_ns="webhook",
        source_path=f"exposures/{name}.yaml",
        adhoc_only=True,
    )


def _fake_manifest_with_exposures(exposures: dict[str, ExposureResource]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="uuid",
            project_name="p",
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        exposures=exposures,
    )


async def test_exposure_node_dispatcher_calls_dispatch_exposure_with_the_upstream_result() -> None:
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})
    calls = []

    async def fake_dispatch_exposure(exposure, *, result, **kwargs):
        calls.append((exposure.name, result.text))

    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=fake_dispatch_exposure,
    )
    rr = RunResult(ok=True, text="the digest text", agent_name="daily-digest")
    result = await dispatcher("slack_digest", rr)
    assert result.ok
    assert calls == [("slack_digest", "the digest text")]


async def test_exposure_node_dispatcher_fails_closed_on_an_unknown_exposure_name() -> None:
    dispatcher = build_exposure_node_dispatcher(
        manifest=_fake_manifest_with_exposures({}),
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=None,
    )
    result = await dispatcher("nonexistent", RunResult(ok=True, text="x", agent_name="a"))
    assert not result.ok


async def test_exposure_node_dispatcher_preserves_upstream_result_metadata_on_success() -> None:
    """Copilot finding on PR #304: a fresh, metadata-poor RunResult on success would silently
    degrade the workflow's terminal result (structured output, run_id, token counts, elapsed
    time) whenever an exposure sink node is that workflow's last node.

    The upstream's tokens must be reachable only via ``dep_results`` nesting,
    not also cloned onto the exposure node's own ``input_tokens``/``output_tokens`` — otherwise
    ``scheduling._finalize``'s rollup (which re-adds any history entry not reachable via nesting)
    double-counts the upstream run's tokens in the dispatch footer."""
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})

    async def fake_dispatch_exposure(exposure, *, result, **kwargs):
        return None

    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=fake_dispatch_exposure,
    )
    guardrails = FrozenRunGuardrailSummary(middleware_warning="thread near limit")
    rr = RunResult(
        ok=True,
        text="the digest text",
        agent_name="daily-digest",
        run_id="run-123",
        workspace_run_id="run-123__daily-digest_i1",
        structured={"score": 9},
        input_tokens=42,
        output_tokens=7,
        elapsed_seconds=1.5,
        warning="upstream guardrail warning",
        stop=RunStop(kind="loop_detected", detector="ping_pong"),
        guardrails=guardrails,
    )
    result = await dispatcher("slack_digest", rr)
    assert result.ok
    assert result.run_id == "run-123"
    assert result.stop == rr.stop
    # Not rolled up by dep_results nesting (only tools/skills/agents/tokens are) — must be
    # copied explicitly, or AbtRunner's stateless artifact export (keyed on this field) picks
    # the wrong run, or none, when an exposure node is the workflow's terminal node.
    assert result.workspace_run_id == "run-123__daily-digest_i1"
    assert result.structured == {"score": 9}
    assert result.input_tokens == 0
    assert result.output_tokens == 0
    assert result.total_input_tokens == 42
    assert result.total_output_tokens == 7
    assert result.elapsed_seconds == 1.5
    assert result.agent_name == "slack_digest"
    assert result.dep_results == (rr,)
    # Also not rolled up by dep_results nesting — an upstream ok=True result with a guardrail
    # warning must still surface on the workflow's terminal result (Copilot review on PR #379).
    assert result.warning == "upstream guardrail warning"
    assert result.guardrails == guardrails


async def test_exposure_node_dispatcher_preserves_upstream_result_metadata_on_failure() -> None:
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})

    async def fake_dispatch_exposure(exposure, *, result, **kwargs):
        raise RuntimeError("boom")

    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=fake_dispatch_exposure,
    )
    rr = RunResult(
        ok=True,
        text="the digest text",
        agent_name="daily-digest",
        run_id="run-456",
        workspace_run_id="run-456__daily-digest_i1",
        structured={"a": 1},
    )
    result = await dispatcher("slack_digest", rr)
    assert not result.ok
    assert result.error == "boom"
    assert result.run_id == "run-456"
    assert result.workspace_run_id == "run-456__daily-digest_i1"
    assert result.structured == {"a": 1}
    assert result.agent_name == "slack_digest"


async def test_exposure_node_dispatcher_does_not_dispatch_a_failed_upstream_result() -> None:
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})
    calls = []

    async def fake_dispatch_exposure(exposure, *, result, **kwargs):
        calls.append(exposure.name)

    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=fake_dispatch_exposure,
    )
    result = await dispatcher("slack_digest", RunResult(ok=False, error="upstream blew up", agent_name="a"))
    assert not result.ok
    assert calls == []


async def test_exposure_node_dispatcher_does_not_dispatch_when_upstream_exposures_are_withheld() -> None:
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})
    calls: list[str] = []

    async def fake_dispatch_exposure(exposure, *, result, **kwargs):
        calls.append(exposure.name)

    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
        dispatch_exposure=fake_dispatch_exposure,
    )
    upstream = RunResult(
        ok=True,
        text="raw",
        agent_name="judge",
        run_id="r1",
        workspace_run_id="w1",
        warning="near limit",
        exposures_withheld="gate failed",
    )
    result = await dispatcher("slack_digest", upstream)
    assert calls == []
    assert result.ok
    assert result.warning == "near limit; exposure not dispatched: gate failed"
    assert (result.text, result.run_id, result.workspace_run_id) == ("raw", "r1", "w1")
    assert result.exposures_withheld == "gate failed"


async def test_exposure_node_dispatcher_fails_closed_when_no_profile_and_using_the_real_dispatcher() -> None:
    """Copilot finding on PR #303: with no injected ``dispatch_exposure`` (the real one, which
    requires a non-optional ``ProfileTarget``), a ``None`` profile must fail with a clear error
    instead of surfacing as an AttributeError deep inside the dispatcher."""
    manifest = _fake_manifest_with_exposures({"slack_digest": _exposure("slack_digest")})
    dispatcher = build_exposure_node_dispatcher(
        manifest=manifest,
        profile=None,
        var_callable=lambda n, d="": d,
        providers_dir=None,
    )
    result = await dispatcher("slack_digest", RunResult(ok=True, text="the digest text", agent_name="daily-digest"))
    assert not result.ok
    assert "profile" in (result.error or "")


async def test_on_node_success_no_longer_reads_agent_exposures() -> None:
    import inspect

    from abt.exposures.firing import on_node_success

    assert "exposure_sink" not in inspect.signature(on_node_success).parameters
    assert "skip_exposures" not in inspect.signature(on_node_success).parameters
