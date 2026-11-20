"""Compilation artifacts for abt projects.

Inspired by dbt-core's manifest.json, this module produces a versioned
``WritableManifest`` -- a self-contained snapshot of compiled project state
(agents, DAG, skills, prompts) that external tooling can consume without re-parsing
source files. Docs generation enriches this base manifest with additional
presentation metadata.

Usage::

    from abt.artifacts import compile_manifest, write_manifest

    manifest = compile_manifest(Path("."))
    write_manifest(manifest, Path("target/manifest.json"))
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.artifacts.context_workflow import effective_lazy_context
from abt.artifacts.models import (
    AgentTestSuiteManifest,
    SuiteCaseRecord,
    WritableManifest,
)
from abt.log import get_logger
from abt.profiles._context import active_profile_or_none
from abt.project import ProjectContext

logger = get_logger(__name__)


def compile_manifest(
    project_root: Path,
    *,
    cli_vars: dict[str, Any] | None = None,
    compile_selector: str | None = None,
    compile_prompt_stem: str | None = None,
    lazy: bool | None = None,
    live: bool = False,
    project_ctx: ProjectContext | None = None,
    use_partial_parse: bool = True,
    checkpoint_execute_ctx: Any | None = None,
) -> WritableManifest:
    """Parse project sources and produce a ``WritableManifest``.

    Does not require an active runtime profile -- safe to call in CI or before
    running any agent.

    *cli_vars* are merged over ``vars:`` from ``abt.yaml`` and supplied to every
    Jinja template (agents, prompts, context). Required ``var('name')`` calls
    (no default) must have *name* present in the merged map or compilation fails.

    When *compile_selector* is set (same syntax as ``abt compile -s``
    / ``abt run -s AGENT``: a bare agent name), only agents in the corresponding
    upstream delegation closure are included in the returned manifest, and only context
    referenced from that closure (plus optional *compile_prompt_stem*, see below) is
    resolved (local files and any registered external context providers).
    All other agents are omitted. Omit *compile_selector* for a full project
    compile.

    When selective compilation is active, *compile_prompt_stem* may name a
    discovered prompt key (relative path under ``prompts/`` without the ``.md``
    suffix, e.g. ``playbooks/oncall`` for ``prompts/playbooks/oncall.md``). If it
    matches a discovered prompt, that template is scanned for ``context.*()`` /
    ``var()`` like agent bodies so its resolved content is ready for
    :func:`~abt.artifacts.prompts.resolve_user_prompt_argument` to return.
    This does not narrow scope; it only ensures named-prompt context
    is present when using ``abt run -s`` with ``-p``/``--prompt`` when the value
    matches a prompt (full key or an unambiguous basename).

    Named prompts under ``prompts/`` do **not** narrow compile scope; only
    *compile_selector* does. ``abt compile`` has no ``-p``/``--prompt`` flag.

    When *lazy* is true (or :envvar:`ABT_LAZY_CONTEXT` when *lazy* is ``None``),
    existing ``target/context/`` on disk is left unchanged; the in-memory manifest
    still reflects freshly resolved context.

    When *use_partial_parse* is ``True`` (default), reuses a previously cached
    ``target/partial_parse.msgpack`` when the fingerprint over project inputs
    (+ *cli_vars*, *compile_selector*, *compile_prompt_stem*, *lazy*, *live*,
    and abt version) matches. Pass ``False`` to force a full re-compile (the CLI
    ``--no-partial-parse`` flag and ``ABT_PARTIAL_PARSE=0`` achieve the same effect).
    This only skips the partial-parse cache; for a full ``target/`` wipe use ``abt clean``.

    *checkpoint_execute_ctx*, when set, exposes ``execute``/``checkpoint.is_first_turn()``
    as Jinja globals in agent system prompts and ``prompts/*.md`` (see
    :func:`abt.checkpoint.execute_context.resolve_checkpoint_execute_context`); callers that
    don't pass it get ``execute=False`` (``checkpoint.is_first_turn()`` defaults ``True``).

    Implementation: :mod:`abt.artifacts.compile_workflow` runs discrete phases
    (:class:`~abt.artifacts.compile_workflow.types.CompileContext` / typed phase results).
    """
    from abt.artifacts.compile_workflow import CompileRequest, run_compile_workflow
    from abt.artifacts.partial_parse import (
        compile_context_key,
        read_cached_manifest,
        write_cached_manifest,
    )
    from abt.contracts.events import CompileFinished, CompileStarted, emit
    from abt.runtime.recursion_floor import check_manifest_recursion_floors

    ctx = project_ctx if project_ctx is not None else ProjectContext.from_root(project_root)
    emit(CompileStarted(project_root=str(project_root)))
    # ``CompileFinished`` is emitted in ``finally`` so the
    # (CompileStarted, CompileFinished) bracket on the EventBus is always
    # closed — even when fingerprinting, cache I/O, or the compile workflow
    # raises.  ``ok`` stays False on failure paths so reporters do not announce a
    # manifest that was never produced.
    n_agents: int = 0
    ok = False
    try:
        active_profile = active_profile_or_none()
        context_key: str | None = None
        if use_partial_parse:
            context_key = compile_context_key(
                cli_vars=cli_vars,
                compile_selector=compile_selector,
                compile_prompt_stem=compile_prompt_stem,
                lazy=lazy,
                live=live,
                enrich_for_docs=False,
                profile=active_profile,
                checkpoint_execute=checkpoint_execute_ctx.execute if checkpoint_execute_ctx is not None else False,
                checkpoint_is_first_turn=(
                    checkpoint_execute_ctx.checkpoint.is_first_turn() if checkpoint_execute_ctx is not None else True
                ),
            )
            cached = read_cached_manifest(ctx.workspace, project_root, context_key=context_key, project_ctx=ctx)
            if cached is not None:
                # Re-materialize ``target/context/`` from the manifest-embedded
                # ``ContextResource.content``. Runtime rendering reads those files
                # via ``content_path``; if a caller (or ``abt clean``) removed
                # ``target/context/`` between compiles, a bare cache hit would
                # silently leave the workspace inconsistent with the manifest.
                # Rehydrating is cheap (pure disk write, no remote fetches) and
                # keeps ``compile_manifest`` idempotent with respect to
                # ``target/`` state.
                from abt.artifacts.context_workflow import _materialize_context_files

                _materialize_context_files(
                    context_resources=cached.contexts,
                    workspace=ctx.workspace,
                    lazy=effective_lazy_context(lazy),
                )
                # Same idempotency gap applied to ``target/skills/`` (remote
                # ``github(...)`` skills): a cache hit never runs
                # ``run_finalize_phase``, so a workspace missing a previously
                # fetched skill directory (fresh/ephemeral run, partial
                # ``target/`` clean, ...) would silently drop that skill from
                # the agent at runtime with only a WARNING log. Re-fetch only
                # what's actually missing on disk — the fingerprint match
                # already proves nothing about the skill refs changed.
                from abt.artifacts.compile_workflow.phase_finalize import (
                    rehydrate_remote_skills_from_manifest,
                )

                rehydrate_remote_skills_from_manifest(cached, ctx.workspace, live=live)
                # Its inputs (env values) are not in the cache fingerprint, so a
                # hit re-checks instead of trusting the compile that wrote it.
                check_manifest_recursion_floors(cached, project_root=project_root)
                # read_cached_manifest emits CacheHit; CompileFinished fires
                # in finally below.
                n_agents = len(cached.agents)
                ok = True
                return cached
            # read_cached_manifest emits CacheMiss with the concrete reason
            # (fingerprint mismatch / abt-version change / missing files / etc.).

        manifest = run_compile_workflow(
            CompileRequest(
                project_root=project_root,
                cli_vars=cli_vars,
                compile_selector=compile_selector,
                compile_prompt_stem=compile_prompt_stem,
                lazy=lazy,
                live=live,
                project_ctx=ctx,
                checkpoint_execute_ctx=checkpoint_execute_ctx,
            )
        )
        # Needs the assembled middleware stacks, so it runs on the finished manifest (the phases
        # must not import the runtime) and before the cache write: a failing project is never cached.
        check_manifest_recursion_floors(manifest, project_root=project_root)
        if use_partial_parse and context_key is not None:
            write_cached_manifest(ctx.workspace, project_root, context_key=context_key, manifest=manifest)
        n_agents = len(manifest.agents)
        ok = True
        return manifest
    finally:
        emit(CompileFinished(n_agents=n_agents, ok=ok))


def enrich_manifest_for_docs(
    manifest: WritableManifest,
    project_root: Path,
    *,
    project_ctx: ProjectContext | None = None,
) -> WritableManifest:
    """Attach test suite definitions (with resolved judge model/temperature) for docs and manifest.json."""
    from abt.testing.judge_record import check_records_for_docs
    from abt.testing.loader import load_test_suites

    root = project_root.absolute()
    ctx = project_ctx if project_ctx is not None else ProjectContext.from_root(root)
    cfg = manifest.project_config
    default_model = (manifest.metadata.default_model or "").strip()

    suites = load_test_suites(ctx.tests_dir, agents_dir=ctx.agents_dir)
    merged: dict[str, list[SuiteCaseRecord]] = {}

    for suite in suites:
        cases: list[SuiteCaseRecord] = []
        for case in suite.tests:
            assertions = check_records_for_docs(case.checks, cfg=cfg, default_model=default_model)
            cases.append(SuiteCaseRecord(name=case.name, prompt=case.prompt, assertions=assertions))
        agent_name = suite.agent
        merged.setdefault(agent_name, []).extend(cases)

    allowed = set(manifest.agents)
    out = [
        AgentTestSuiteManifest(
            agent=name,
            tests=rows,
        )
        for name, rows in sorted(merged.items())
        if name in allowed
    ]

    return manifest.model_copy(update={"test_suites": out})
