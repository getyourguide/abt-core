"""Workflow node builders: source/prompt/exposure node callables and the agent own-turn resolver."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from abt.context import VarCallable

if TYPE_CHECKING:
    from abt.artifacts.models import AgentResource, WritableManifest
    from abt.profiles.models import ProfileTarget
    from abt.runtime.agent_spec import ResourceRef


# ---------------------------------------------------------------------------
# Agent-grain own-turn composition.
#
# A workflow node composes ITS OWN turn from ITS OWN prompts:/sources:/
# retrievers: refs instead of borrowing the head's, so a dependency never runs with the
# head's prompt (execution lives in ``abt.core.orchestrator.workflow_executor``).
# Purely additive: an agent declaring none of these returns ``None`` from
# ``resolve_agent_own_turn`` and the caller falls back to the inherited prompt unchanged.
# ---------------------------------------------------------------------------


class _StandaloneRetrieverAdapter:
    """Presents a standalone ``retrievers/*.yaml`` resource the way the low-level retriever
    execution helpers in :mod:`abt.core.compose` expect (``query_template`` instead of ``query``;
    see ``abt.exposures.firing._TransformerAdapter`` for the transformer-side analog).
    """

    __slots__ = ("config", "credentials_ns", "prompt_transform", "prompt_transform_config", "query_template", "type")

    def __init__(self, resource: Any) -> None:
        self.type = resource.type
        self.credentials_ns = resource.credentials_ns
        self.config = resource.config
        self.query_template = resource.query
        self.prompt_transform = resource.prompt_transform
        self.prompt_transform_config = resource.prompt_transform_config


async def _run_agent_own_retrievers(
    refs: list[ResourceRef],
    *,
    retrievers: dict[str, Any],
    default_query: str,
    task_stub: str,
    var_callable: VarCallable,
    profile: ProfileTarget,
    project_root: Any,
    providers_dir: Any,
    dry_run: bool,
    upstream_outputs: dict[str, str] | None = None,
) -> dict[str, str]:
    from abt.core.compose import arun_retrievers_parallel

    resolved: dict[str, Any] = {}
    for ref in refs:
        resource = retrievers.get(ref.ref)
        if resource is None:
            continue
        resolved[ref.ref] = _StandaloneRetrieverAdapter(resource)
    if not resolved:
        return {}
    return await arun_retrievers_parallel(
        resolved,
        default_query=default_query,
        task_stub=task_stub,
        var_callable=var_callable,
        profile=profile,
        project_root=project_root,
        providers_dir=providers_dir,
        dry_run=dry_run,
        upstream_outputs=upstream_outputs,
    )


def build_source_node_fetcher(
    *,
    manifest: WritableManifest,
    profile: ProfileTarget | None,
    var_callable: VarCallable,
    providers_dir: Any,
    skip_sources: bool,
    mock_sources: dict[str, str] | None,
) -> Any:
    """Build the ``FetchSourceNode`` callable :func:`~abt.core.orchestrator.workflow_executor.execute_workflow`
    calls for each workflow node classified ``"source"``.

    Honors ``--skip-sources``, ``--mock-sources`` and dry-run before fetching for real.

    Images pushed by source providers during fetch (via
    :func:`~abt.infra.llm.image_support.push_source_images`) are collected per source node name and
    available on ``_fetch.collected_images`` (``dict[str, list[ImageAttachment]]``) after all source
    nodes have run, so :func:`~abt.core.orchestrator.workflow_executor.execute._merge_images` can
    attach each source's images only to that source's own downstream successors.
    """
    from abt.contracts.types import RunResult
    from abt.core.compose import afetch_source_payload

    collected_images: dict[str, list] = {}

    async def _fetch(name: str) -> RunResult:
        src = manifest.sources.get(name)
        if src is None:
            return RunResult(ok=False, error=f"unknown source node {name!r}", agent_name=name)
        if skip_sources:
            return RunResult(ok=True, text="", agent_name=name)
        if mock_sources and name in mock_sources:
            return RunResult(ok=True, text=mock_sources[name], agent_name=name)
        active_profile = profile
        if active_profile is None:
            from abt.runtime_context import get_profile

            active_profile = get_profile()
        try:
            text, images = await afetch_source_payload(
                src, var_callable=var_callable, profile=active_profile, providers_dir=providers_dir
            )
        except Exception as exc:
            return RunResult(ok=False, error=str(exc), agent_name=name)
        if images:
            collected_images[name] = images
        return RunResult(ok=True, text=text, agent_name=name)

    _fetch.collected_images = collected_images  # type: ignore[attr-defined]
    return _fetch


def build_prompt_node_renderer(*, manifest: WritableManifest) -> Any:
    """Build the ``RenderPromptNode`` callable :func:`~abt.core.orchestrator.workflow_executor.execute_workflow`
    calls for each workflow node classified ``"prompt"``."""
    from abt.contracts.types import RunResult
    from abt.core.compose import render_upstream_refs

    async def _render(name: str, upstream_outputs: dict[str, str]) -> RunResult:
        prompt = manifest.prompts.get(name)
        if prompt is None:
            return RunResult(ok=False, error=f"unknown prompt node {name!r}", agent_name=name)
        template = prompt.compiled_content or prompt.content or ""
        return RunResult(ok=True, text=render_upstream_refs(template, upstream_outputs), agent_name=name)

    return _render


def build_exposure_node_dispatcher(
    *,
    manifest: WritableManifest,
    profile: ProfileTarget | None,
    var_callable: VarCallable,
    providers_dir: Any,
    dispatch_exposure: Any = None,
) -> Any:
    """Build the ``DispatchExposureNode`` callable :func:`~abt.core.orchestrator.workflow_executor.execute_workflow`
    calls for each workflow node classified ``"exposure"``.

    *dispatch_exposure* is injectable (default the real one from
    :mod:`abt.exposures.dispatcher`) — mirrors the DI pattern ``execute_workflow`` itself
    already uses for ``run_in_workspace``, and is how ``--exposure-plan`` swaps in a recorder.
    """
    from abt.contracts.types import RunResult
    from abt.core.components.workspace_phase import attach_dep_chain_context

    uses_real_dispatcher = dispatch_exposure is None
    if dispatch_exposure is None:
        from abt.exposures.dispatcher import dispatch_exposure as dispatch_exposure

    async def _dispatch(name: str, upstream_result: RunResult) -> RunResult:
        exposure = manifest.exposures.get(name)
        if exposure is None:
            return RunResult(ok=False, error=f"unknown exposure node {name!r}", agent_name=name)
        if not upstream_result.ok:
            return RunResult(ok=False, error="upstream node failed; exposure not dispatched", agent_name=name)
        withheld = upstream_result.exposures_withheld
        if not withheld:
            if uses_real_dispatcher and profile is None:
                return RunResult(
                    ok=False, error=f"no active profile available to dispatch exposure {name!r}", agent_name=name
                )
            try:
                await dispatch_exposure(
                    exposure,
                    result=upstream_result,
                    profile=profile,
                    var_callable=var_callable,
                    providers_dir=providers_dir,
                )
            except Exception as exc:
                # `dep_results=(upstream_result,)` (not a field-clone of it) so the rollup in
                # `scheduling._finalize` recognizes the upstream run as already counted via nesting,
                # instead of re-adding its tokens/tools/skills a second time. `run_id` is
                # still copied onto the exposure's own result (rather than left to be found only via
                # nesting) since `workflow_phase.py` looks up `transform_capture` by the *terminal*
                # result's `run_id` directly.
                return attach_dep_chain_context(
                    RunResult(
                        ok=False,
                        error=str(exc),
                        agent_name=name,
                        run_id=upstream_result.run_id,
                        # Not rolled up by `attach_dep_chain_context` (only tools/skills/agents/tokens
                        # are) — must be copied explicitly, or `AbtRunner`'s stateless artifact export
                        # (keyed on `result.workspace_run_id`) picks the wrong run, or none, on an
                        # exposure-node failure.
                        workspace_run_id=upstream_result.workspace_run_id,
                        structured=upstream_result.structured,
                        elapsed_seconds=upstream_result.elapsed_seconds,
                    ),
                    dep_results=(upstream_result,),
                    agent_name=name,
                )
        return attach_dep_chain_context(
            RunResult(
                ok=True,
                text=upstream_result.text,
                agent_name=name,
                run_id=upstream_result.run_id,
                workspace_run_id=upstream_result.workspace_run_id,
                structured=upstream_result.structured,
                elapsed_seconds=upstream_result.elapsed_seconds,
                # None of these is rolled up by `attach_dep_chain_context` — an upstream agent can
                # legitimately return `ok=True` with a guardrail warning, and that frozen
                # telemetry must survive onto the workflow's terminal result when this exposure
                # node is last, matching the old `replace(upstream_result, ...)` behavior.
                warning="; ".join(
                    w for w in (upstream_result.warning, withheld and f"exposure not dispatched: {withheld}") if w
                ),
                exposures_withheld=withheld,
                stop=upstream_result.stop,
                guardrails=upstream_result.guardrails,
            ),
            dep_results=(upstream_result,),
            agent_name=name,
        )

    return _dispatch


def build_agent_own_turn_resolver(
    *,
    manifest: WritableManifest,
    var_callable: VarCallable,
    profile: ProfileTarget | None,
    project_root: Any,
    providers_dir: Any,
    dry_run: bool,
    skip_retrievers: bool = False,
) -> Any:
    """Build the :class:`~abt.contracts.sinks.AgentOwnTurnResolver` closure for one run.

    Shared by both dispatch (:mod:`abt.commands.dispatch_run.workflow_phase`, which already has
    a resolved *profile*) and ``abt run`` (:mod:`abt.runner.core`, which passes
    ``profile=None`` — the project profile isn't activated yet at bind time, only once the
    agent's own :class:`~abt.runtime.AgentBuildTool` runs, so it's looked up lazily at call
    time instead, by when :func:`abt.runtime_context.get_profile` is guaranteed to resolve).

    Memoized per (agent name, inherited text) — the same dependency can appear more than once
    in a diamond, and enriching its turn does real I/O (retrievers); no reason to pay for it
    twice for the same inherited text.
    """
    cache: dict[tuple[str, str], str | None] = {}

    async def _resolver(agent_name: str, inherited: str, upstream_outputs: dict[str, str] | None = None) -> str | None:
        key = (agent_name, inherited)
        if key not in cache:
            active_profile = profile
            if active_profile is None:
                from abt.runtime_context import get_profile

                active_profile = get_profile()
            cache[key] = await resolve_agent_own_turn(
                agent_name,
                inherited,
                manifest=manifest,
                var_callable=var_callable,
                profile=active_profile,
                providers_dir=providers_dir,
                project_root=project_root,
                dry_run=dry_run,
                skip_retrievers=skip_retrievers,
                upstream_outputs=upstream_outputs,
            )
        return cache[key]

    return _resolver


async def resolve_agent_own_turn(
    agent_name: str,
    inherited: str,
    *,
    manifest: WritableManifest,
    var_callable: VarCallable,
    profile: ProfileTarget,
    providers_dir: Any,
    project_root: Any,
    dry_run: bool,
    skip_retrievers: bool,
    upstream_outputs: dict[str, str] | None = None,
) -> str | None:
    """Enrich *inherited* with *agent_name*'s OWN ``retrievers:``, or ``None`` when it
    declares no ``retrievers:`` of its own — the caller then keeps the inherited prompt.

    Prompts and sources are workflow nodes now (not an agent-own concern) — *inherited* is
    the text the workflow executor already resolved for this node from its predecessor edges.

    Retrievers run off the event loop (:func:`~abt.core.compose.arun_retrievers_parallel`).
    """
    agent: AgentResource | None = manifest.agents.get(agent_name)
    if agent is None or not agent.retrievers or skip_retrievers:
        return None

    retriever_payloads = await _run_agent_own_retrievers(
        agent.retrievers,
        retrievers=manifest.retrievers,
        default_query=inherited,
        task_stub=inherited,
        var_callable=var_callable,
        profile=profile,
        project_root=project_root,
        providers_dir=providers_dir,
        dry_run=dry_run,
        upstream_outputs=upstream_outputs,
    )
    from abt.core.compose import enrich_with_retrievers

    return enrich_with_retrievers(inherited, retriever_payloads)
