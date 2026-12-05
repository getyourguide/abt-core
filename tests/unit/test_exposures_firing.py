"""Unit tests for the on-node-success choke point — agent-grain transformer firing.

Exposure dispatch is workflow-grain; see ``tests/unit/test_compose_phase_exposure_nodes.py``
and ``tests/unit/test_workflow_executor.py`` for the workflow sink-node path.

Gherkin (plain-English first, per the quality bar — written before these fixtures):

    Given a diamond where one execution is reached via two parents
    When the run completes
    Then its transformer runs exactly once (dedup keys on ``run_id``, never ``id()``).

    Given an agent whose transformer raises ``TransformSkippedError``/``TransformBlockedError``
    When its node completes
    Then the run result passes through unchanged, without failing the run.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from abt.artifacts.models import AgentResource, ManifestMetadata, WritableManifest
from abt.contracts.types import RunResult
from abt.exposures.firing import on_node_success
from abt.profiles.models import ProfileTarget
from abt.runtime.agent_spec import ResourceRef


def _agent(name: str, *, transformers: list[str] | None = None) -> AgentResource:
    return AgentResource(
        unique_id=f"agent.t.{name}",
        name=name,
        description="d",
        source_path=f"agents/{name}.md",
        system_prompt="You are a test agent.",
        transformers=[ResourceRef(ref=r) for r in (transformers or [])],
    )


def _manifest(agents: dict[str, AgentResource]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0.0.0",
            generated_at="2026-01-01T00:00:00+00:00",
            invocation_id="t",
            project_name="p",
        ),
        agents=agents,
        parent_map={n: [] for n in agents},
        child_map={n: [] for n in agents},
        skills=[],
        mcps=[],
    )


def _profile() -> ProfileTarget:
    return ProfileTarget(model_id="anthropic:claude", credentials={}, env={})


def _rr(agent_name: str, run_id: str, *, ok: bool = True, text: str = "hello") -> RunResult:
    return RunResult(ok=ok, agent_name=agent_name, run_id=run_id, text=text)


async def _fire(
    rr: RunResult, *, manifest: WritableManifest, seen: set[str], transform_capture=None
) -> RunResult | None:
    return await on_node_success(
        rr,
        manifest=manifest,
        seen=seen,
        profile=_profile(),
        project_root=__file__,
        providers_dir=None,
        transform_capture=transform_capture,
    )


@pytest.mark.asyncio
async def test_agent_with_no_transformers_is_a_noop() -> None:
    manifest = _manifest({"a": _agent("a")})
    capture: dict[str, str] = {}
    result = await _fire(_rr("a", "r1"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}
    assert result is None


@pytest.mark.asyncio
async def test_unknown_agent_returns_early() -> None:
    manifest = _manifest({"a": _agent("a")})
    capture: dict[str, str] = {}
    result = await _fire(_rr("no-such-agent", "r2"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}
    assert result is None


@pytest.mark.asyncio
async def test_failed_run_result_is_a_noop() -> None:
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["shout"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "shout": TransformerResource(
                    unique_id="transformer.t.shout",
                    name="shout",
                    type="regex_replace",
                    credentials_ns="none",
                    config={"pattern": "hello", "replacement": "HELLO"},
                    source_path="transformers/shout.yaml",
                )
            }
        }
    )
    capture: dict[str, str] = {}
    await _fire(_rr("a", "r1", ok=False), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}


@pytest.mark.asyncio
async def test_transform_applies_and_is_captured() -> None:
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["shout"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "shout": TransformerResource(
                    unique_id="transformer.t.shout",
                    name="shout",
                    type="regex_replace",
                    credentials_ns="none",
                    config={"pattern": "hello", "replacement": "HELLO"},
                    source_path="transformers/shout.yaml",
                )
            }
        }
    )
    capture: dict[str, str] = {}
    result = await _fire(_rr("a", "r1", text="hello world"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {"r1": "HELLO world"}
    assert result is not None
    assert result.text == "HELLO world"
    assert result.run_id == "r1"
    assert result.agent_name == "a"


@pytest.mark.asyncio
async def test_diamond_same_run_id_transforms_exactly_once() -> None:
    """Same execution reached via two parents shares one run_id."""
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["shout"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "shout": TransformerResource(
                    unique_id="transformer.t.shout",
                    name="shout",
                    type="regex_replace",
                    credentials_ns="none",
                    config={"pattern": "hello", "replacement": "HELLO"},
                    source_path="transformers/shout.yaml",
                )
            }
        }
    )
    seen: set[str] = set()
    capture: dict[str, str] = {}
    rr = _rr("a", "shared-run-id", text="hello world")
    # RunResult is routinely rebuilt via replace() (workspace_phase.py); id(rr) changes but
    # run_id does not — this is exactly the case id()-based dedup would get wrong.
    rr_rebuilt = replace(rr, text="hello there")
    assert id(rr) != id(rr_rebuilt)
    await _fire(rr, manifest=manifest, seen=seen, transform_capture=capture)
    await _fire(rr_rebuilt, manifest=manifest, seen=seen, transform_capture=capture)
    assert capture == {"shared-run-id": "HELLO world"}


def test_resolve_agent_transformers_copies_every_field_from_the_resource() -> None:
    """``_TransformerAdapter`` must faithfully mirror each of the resource's own fields (never a
    hardcoded/``None`` stand-in) — ``run_transformers`` reads all five off the adapter."""
    from abt.artifacts.models import PromptResource
    from abt.exposures.firing import _resolve_agent_transformers
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["rewrite"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "rewrite": TransformerResource(
                    unique_id="transformer.t.rewrite",
                    name="rewrite",
                    type="llm_rewrite",
                    credentials_ns="my-creds-ns",
                    config={"style": "formal"},
                    prompt_ref="rewrite_prompt",
                    model_id="claude-x",
                    temperature=0.42,
                    source_path="transformers/rewrite.yaml",
                )
            },
            "prompts": {
                "rewrite_prompt": PromptResource(
                    unique_id="prompt.t.rewrite_prompt",
                    name="rewrite_prompt",
                    source_path="prompts/rewrite_prompt.md",
                    content="raw",
                    compiled_content="Rewrite formally.",
                )
            },
        }
    )

    resolved = _resolve_agent_transformers(manifest.agents["a"], manifest=manifest)

    adapter = resolved["rewrite"]
    assert adapter.type == "llm_rewrite"
    assert adapter.credentials_ns == "my-creds-ns"
    assert adapter.config == {"style": "formal"}
    assert adapter.model_id == "claude-x"
    assert adapter.temperature == 0.42
    assert adapter.prompt_template == "Rewrite formally."


def test_resolve_agent_transformers_falls_back_to_raw_content_and_strips_blank() -> None:
    """``prompt_template`` prefers ``compiled_content``, falls back to raw ``content`` when
    compilation left it blank, and collapses whitespace-only text to ``None`` (never an
    accidental empty-but-truthy string that would still satisfy ``if tmpl and tmpl.strip()``
    downstream in ``core.compose``)."""
    from abt.artifacts.models import PromptResource
    from abt.exposures.firing import _resolve_agent_transformers
    from abt.transformers.discovery import TransformerResource

    def _adapter_for(compiled: str, raw: str):
        manifest = _manifest({"a": _agent("a", transformers=["rewrite"])})
        manifest = manifest.model_copy(
            update={
                "transformers": {
                    "rewrite": TransformerResource(
                        unique_id="transformer.t.rewrite",
                        name="rewrite",
                        type="llm_rewrite",
                        credentials_ns="ns",
                        prompt_ref="p",
                        source_path="transformers/rewrite.yaml",
                    )
                },
                "prompts": {
                    "p": PromptResource(
                        unique_id="prompt.t.p",
                        name="p",
                        source_path="prompts/p.md",
                        content=raw,
                        compiled_content=compiled,
                    )
                },
            }
        )
        return _resolve_agent_transformers(manifest.agents["a"], manifest=manifest)["rewrite"]

    assert _adapter_for(compiled="", raw="Raw fallback").prompt_template == "Raw fallback"
    assert _adapter_for(compiled="   ", raw="   ").prompt_template is None
    # Both compiled_content and content genuinely empty: the "or ''" default fallback must stay
    # an empty string (which .strip().truthy-checks to None), never some other placeholder text.
    assert _adapter_for(compiled="", raw="").prompt_template is None


def test_resolve_agent_transformers_missing_prompt_ref_leaves_template_none() -> None:
    """A ``prompt_ref`` that doesn't resolve in ``manifest.prompts`` (dangling, same
    defense-in-depth case as an unknown transformer ref) must not crash — ``prompt_template``
    simply stays ``None``, same as a transformer that never declared a ``prompt_ref`` at all."""
    from abt.exposures.firing import _resolve_agent_transformers
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["rewrite"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "rewrite": TransformerResource(
                    unique_id="transformer.t.rewrite",
                    name="rewrite",
                    type="llm_rewrite",
                    credentials_ns="ns",
                    prompt_ref="does-not-exist",
                    source_path="transformers/rewrite.yaml",
                )
            }
        }
    )
    adapter = _resolve_agent_transformers(manifest.agents["a"], manifest=manifest)["rewrite"]
    assert adapter.prompt_template is None


def test_resolve_agent_transformers_inline_system_prompt_used_as_is() -> None:
    """An inline ``system_prompt`` becomes ``prompt_template`` directly, with no ``manifest.prompts``
    lookup at all — the whole point of skipping the ``prompt:``-stem round trip."""
    from abt.exposures.firing import _resolve_agent_transformers
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["rewrite"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "rewrite": TransformerResource(
                    unique_id="transformer.t.rewrite",
                    name="rewrite",
                    type="llm_rewrite",
                    credentials_ns="ns",
                    system_prompt="Rewrite this inline. Be terse.",
                    source_path="transformers/rewrite.yaml",
                )
            }
        }
    )
    adapter = _resolve_agent_transformers(manifest.agents["a"], manifest=manifest)["rewrite"]
    assert adapter.prompt_template == "Rewrite this inline. Be terse."


def test_resolve_agent_transformers_dangling_ref_does_not_block_later_refs() -> None:
    """A dangling transformer ref must not silently drop every transformer declared after it
    (``continue``, never ``break``, inside the resolution loop)."""
    from abt.exposures.firing import _resolve_agent_transformers
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["missing", "shout"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "shout": TransformerResource(
                    unique_id="transformer.t.shout",
                    name="shout",
                    type="regex_replace",
                    credentials_ns="none",
                    source_path="transformers/shout.yaml",
                )
            }
        }
    )
    resolved = _resolve_agent_transformers(manifest.agents["a"], manifest=manifest)
    assert set(resolved) == {"shout"}


@pytest.mark.asyncio
async def test_all_transformer_refs_dangling_is_a_noop() -> None:
    manifest = _manifest({"a": _agent("a", transformers=["missing"])})
    capture: dict[str, str] = {}
    await _fire(_rr("a", "r1"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}


@pytest.mark.asyncio
async def test_transform_skipped_error_withholds_exposures_without_capturing_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from abt.transformers.discovery import TransformerResource
    from abt.transformers.registry import TransformSkippedError

    def _raise_skipped(*_args, **_kwargs):
        raise TransformSkippedError("guardrail on_fail: skip")

    monkeypatch.setattr("abt.core.compose.run_transformers", _raise_skipped)
    manifest = _manifest({"a": _agent("a", transformers=["redact"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "redact": TransformerResource(
                    unique_id="transformer.t.redact",
                    name="redact",
                    type="llm_guard",
                    credentials_ns="none",
                    source_path="transformers/redact.yaml",
                )
            }
        }
    )
    capture: dict[str, str] = {}
    result = await _fire(_rr("a", "r1", text="hello"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}
    assert result is not None
    assert result.ok
    assert result.exposures_withheld == "guardrail on_fail: skip"


@pytest.mark.asyncio
async def test_transform_blocked_error_fails_result_without_capturing_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from abt.transformers.discovery import TransformerResource
    from abt.transformers.registry import TransformBlockedError

    def _raise_blocked(*_args, **_kwargs):
        raise TransformBlockedError("llm_guard: blocked")

    monkeypatch.setattr("abt.core.compose.run_transformers", _raise_blocked)
    manifest = _manifest({"a": _agent("a", transformers=["guard"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "guard": TransformerResource(
                    unique_id="transformer.t.guard",
                    name="guard",
                    type="llm_guard",
                    credentials_ns="none",
                    source_path="transformers/guard.yaml",
                )
            }
        }
    )
    capture: dict[str, str] = {}
    result = await _fire(_rr("a", "r1", text="hello"), manifest=manifest, seen=set(), transform_capture=capture)
    assert capture == {}
    assert result is not None
    assert not result.ok
    assert result.error == "llm_guard: blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", ["skipped", "blocked", "crashed"])
async def test_transformer_that_skips_blocks_or_crashes_stops_exposures(
    raised: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.transformers.discovery import TransformerResource
    from abt.transformers.registry import TransformBlockedError, TransformSkippedError

    errors = {
        "skipped": TransformSkippedError(""),
        "blocked": TransformBlockedError("gate said no"),
        "crashed": ValueError("bad config"),
    }

    def _raise(*_args, **_kwargs):
        raise errors[raised]

    monkeypatch.setattr("abt.core.compose.run_transformers", _raise)
    manifest = _manifest({"a": _agent("a", transformers=["gate"])}).model_copy(
        update={
            "transformers": {
                "gate": TransformerResource(
                    unique_id="transformer.t.gate",
                    name="gate",
                    type="assert",
                    credentials_ns="none",
                    source_path="transformers/gate.yaml",
                )
            }
        }
    )
    result = await _fire(_rr("a", "r1", text="raw"), manifest=manifest, seen=set())
    assert result is not None
    assert result.text == "raw"
    if raised == "skipped":
        assert result.ok
        assert result.exposures_withheld
    else:
        assert not result.ok
        assert result.error


@pytest.mark.asyncio
async def test_transformer_setup_error_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolving the transformer refs is inside the fail-closed guard, not only running them."""

    def _boom(*_args, **_kwargs):
        raise AttributeError("malformed transformer resource")

    monkeypatch.setattr("abt.exposures.firing._resolve_agent_transformers", _boom)
    manifest = _manifest({"a": _agent("a", transformers=["gate"])})
    result = await _fire(_rr("a", "r1", text="raw"), manifest=manifest, seen=set())
    assert result is not None
    assert not result.ok
    assert "malformed transformer resource" in result.error


@pytest.mark.asyncio
async def test_providers_dir_passed_through_to_transformer_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """This call's own ``providers_dir`` reaches ``run_transformers`` unchanged — never dropped
    to ``None`` on the way through the transformer step."""
    from abt.transformers.discovery import TransformerResource

    captured: dict[str, object] = {}

    def _spy_run_transformers(transformers, *, text, profile, project_root, providers_dir, dry_run):
        captured["providers_dir"] = providers_dir
        return text

    monkeypatch.setattr("abt.core.compose.run_transformers", _spy_run_transformers)
    manifest = _manifest({"a": _agent("a", transformers=["redact"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "redact": TransformerResource(
                    unique_id="transformer.t.redact",
                    name="redact",
                    type="llm_guard",
                    credentials_ns="none",
                    source_path="transformers/redact.yaml",
                )
            }
        }
    )
    sentinel_providers_dir = Path("/tmp/providers-sentinel-2")
    await on_node_success(
        _rr("a", "r1"),
        manifest=manifest,
        seen=set(),
        profile=_profile(),
        project_root=__file__,
        providers_dir=sentinel_providers_dir,
    )
    assert captured["providers_dir"] == sentinel_providers_dir


@pytest.mark.asyncio
async def test_run_id_defaults_to_empty_string() -> None:
    assert RunResult(ok=True).run_id == ""


@pytest.mark.asyncio
async def test_empty_run_id_is_never_treated_as_already_seen() -> None:
    """A blank ``run_id`` (e.g. a caller that never set one) is not tracked in ``seen`` at
    all, so it can never collide with the dedup rule — two calls with ``run_id=""`` are two
    independent firings, not a duplicate."""
    from abt.transformers.discovery import TransformerResource

    manifest = _manifest({"a": _agent("a", transformers=["shout"])})
    manifest = manifest.model_copy(
        update={
            "transformers": {
                "shout": TransformerResource(
                    unique_id="transformer.t.shout",
                    name="shout",
                    type="regex_replace",
                    credentials_ns="none",
                    config={"pattern": "hello", "replacement": "HELLO"},
                    source_path="transformers/shout.yaml",
                )
            }
        }
    )
    seen: set[str] = set()
    await _fire(_rr("a", "", text="hello world"), manifest=manifest, seen=seen)
    await _fire(_rr("a", "", text="hello world"), manifest=manifest, seen=seen)
    assert seen == set()
