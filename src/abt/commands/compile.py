"""Compile project to :class:`~abt.artifacts.WritableManifest` (shared CLI + SDK)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from abt.artifacts import WritableManifest, write_manifest
from abt.artifacts.partial_parse import (
    compile_context_key,
    compute_compile_fingerprint,
    read_cached_manifest,
    write_cached_manifest,
)
from abt.profiles._context import active_profile_or_none
from abt.profiles.models import ProfileTarget
from abt.project import ProjectContext
from abt.project_root import require_project_root


def compile_enriched_manifest(
    root: Path,
    *,
    cli_vars: dict[str, object] | None = None,
    compile_selector: str | None = None,
    compile_prompt_stem: str | None = None,
    lazy: bool | None = None,
    manifest_override: WritableManifest | None = None,
    live: bool = False,
    enrich_for_docs: bool | None = None,
    project_ctx: ProjectContext | None = None,
    use_partial_parse: bool = True,
    stateless: bool = False,
    checkpoint_execute_ctx: Any | None = None,
) -> WritableManifest:
    """Compile the project (or enrich a caller-supplied manifest) and optionally attach docs test metadata."""
    # Import at call time so tests patching ``abt.artifacts.compile_manifest`` apply.
    from abt.artifacts import compile_manifest as _compile_manifest
    from abt.artifacts import enrich_manifest_for_docs as _enrich_manifest_for_docs
    from abt.runtime.recursion_floor import check_manifest_recursion_floors

    if manifest_override is not None:
        return _enrich_manifest_for_docs(manifest_override, root, project_ctx=project_ctx)

    ctx = project_ctx if project_ctx is not None else ProjectContext.from_root(root)
    enrich = enrich_for_docs if enrich_for_docs is not None else live
    checkpoint_execute = checkpoint_execute_ctx.execute if checkpoint_execute_ctx is not None else False
    checkpoint_is_first_turn = (
        checkpoint_execute_ctx.checkpoint.is_first_turn() if checkpoint_execute_ctx is not None else True
    )
    if use_partial_parse or stateless:
        active_profile = active_profile_or_none()
        context_key = compile_context_key(
            cli_vars=cli_vars,
            compile_selector=compile_selector,
            compile_prompt_stem=compile_prompt_stem,
            lazy=lazy,
            live=live,
            enrich_for_docs=enrich,
            profile=active_profile,
            checkpoint_execute=checkpoint_execute,
            checkpoint_is_first_turn=checkpoint_is_first_turn,
        )
        # The full combined fingerprint (context + every source file's content)
        # is only needed to name the stateless shared-cache directory. The
        # local partial_parse path validates context and files separately
        # inside read_cached_manifest/write_cached_manifest — computing it here
        # too would walk and hash every source file twice per compile.
        fp = (
            compute_compile_fingerprint(
                root,
                cli_vars=cli_vars,
                compile_selector=compile_selector,
                compile_prompt_stem=compile_prompt_stem,
                lazy=lazy,
                live=live,
                enrich_for_docs=enrich,
                profile=active_profile,
                project_ctx=ctx,
                checkpoint_execute=checkpoint_execute,
                checkpoint_is_first_turn=checkpoint_is_first_turn,
            )
            if stateless
            else None
        )
    else:
        fp = None
        context_key = None
    if stateless and fp is not None:
        from abt.artifacts.compile_cache import (
            read_stateless_cached_manifest,
            write_stateless_cached_manifest,
        )
        from abt.artifacts.context_workflow import materialize_context_from_manifest

        cached = read_stateless_cached_manifest(
            project_root=root,
            expected_fingerprint=fp,
            context_key=context_key,
            project_ctx=ctx,
        )
        if cached is not None:
            materialize_context_from_manifest(cached, ctx.workspace, lazy=lazy)
            from abt.artifacts.compile_workflow.phase_finalize import (
                rehydrate_remote_skills_from_manifest,
            )

            rehydrate_remote_skills_from_manifest(cached, ctx.workspace, live=live)
            check_manifest_recursion_floors(cached, project_root=root)
            return cached
    elif use_partial_parse and context_key is not None:
        cached = read_cached_manifest(ctx.workspace, root, context_key=context_key, project_ctx=ctx)
        if cached is not None:
            # Keep ``target/context/`` in sync with the cached manifest: a prior
            # ``abt clean`` (or test fixture removing ``target/context/``) would
            # otherwise leave runtime ``content_path`` references dangling on a
            # bare cache hit. Re-materialization is cheap (no remote fetches).
            from abt.artifacts.context_workflow import materialize_context_from_manifest

            materialize_context_from_manifest(cached, ctx.workspace, lazy=lazy)
            # Same idempotency gap for ``target/skills/`` (remote ``github(...)``
            # skills) -- see rehydrate_remote_skills_from_manifest docstring.
            from abt.artifacts.compile_workflow.phase_finalize import (
                rehydrate_remote_skills_from_manifest,
            )

            rehydrate_remote_skills_from_manifest(cached, ctx.workspace, live=live)
            check_manifest_recursion_floors(cached, project_root=root)
            # read_cached_manifest already emits CacheHit (including the
            # fingerprint prefix); do not duplicate it here.
            return cached
        # Miss path: read_cached_manifest emits CacheMiss with a specific
        # reason (fingerprint mismatch, version change, cache file missing, …).

    manifest = _compile_manifest(
        root,
        cli_vars=cli_vars,
        compile_selector=compile_selector,
        compile_prompt_stem=compile_prompt_stem,
        lazy=lazy,
        live=live,
        project_ctx=ctx,
        use_partial_parse=False,
        checkpoint_execute_ctx=checkpoint_execute_ctx,
    )
    if enrich:
        manifest = _enrich_manifest_for_docs(manifest, root, project_ctx=ctx)
    if stateless and fp is not None:
        from abt.artifacts.compile_cache import write_stateless_cached_manifest

        write_stateless_cached_manifest(
            project_root=root,
            fingerprint=fp,
            context_key=context_key,
            manifest=manifest,
            project_ctx=ctx,
        )
    elif use_partial_parse and context_key is not None:
        write_cached_manifest(ctx.workspace, root, context_key=context_key, manifest=manifest, project_ctx=ctx)
    # ``_compile_manifest`` already emits ``compile_done`` for the actual
    # workflow work; re-emitting here would duplicate the "Manifest ready" line
    # every time ``abt compile`` is invoked.
    return manifest


def workspace_manifest_path(ctx: ProjectContext) -> Path:
    """Default path for ``manifest.json`` under the project workspace."""
    return ctx.workspace / "target" / "manifest.json"


def compile_project(
    project_root: str | Path,
    *,
    target: str | None = None,
    profiles_dir: str | Path | None = None,
    profile: dict[str, Any] | ProfileTarget | None = None,
    cli_vars: dict[str, object] | None = None,
    compile_selector: str | None = None,
    write_manifest_file: bool = True,
    no_manifest: bool = False,
    write_compiled: bool = True,
    lazy: bool | None = None,
    publish_profile_env: bool = True,
    live: bool = False,
    enrich_for_docs: bool | None = None,
    use_partial_parse: bool = True,
    stateless: bool = False,
    workspace: str | None = None,
) -> WritableManifest:
    """Parse agents, validate DAG, optionally write ``target/manifest.json``.

    When the manifest is written, also materialises ``target/compiled/<project>/`` with
    per-resource compiled bodies (unless ``write_compiled`` is false).

    Mirrors ``abt compile`` without printing to stdout.
    """
    from abt.contracts.flags import get_invocation_flags

    if get_invocation_flags() is None:
        # SDK entry (no CLI/runner scope): resolve CLI > env > abt.yaml ``flags:`` once here so
        # lazy/partial-parse/stateless honour the project's ``flags:`` too.
        from abt.commands.flags import invocation_flags_scope

        with invocation_flags_scope(project_root=project_root, command="compile", cli={}):
            return compile_project(
                project_root,
                target=target,
                profiles_dir=profiles_dir,
                profile=profile,
                cli_vars=cli_vars,
                compile_selector=compile_selector,
                write_manifest_file=write_manifest_file,
                no_manifest=no_manifest,
                write_compiled=write_compiled,
                lazy=lazy,
                publish_profile_env=publish_profile_env,
                live=live,
                enrich_for_docs=enrich_for_docs,
                use_partial_parse=use_partial_parse,
                stateless=stateless,
                workspace=workspace,
            )
    root = require_project_root(str(project_root))
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    if workspace:
        from abt.contracts.workspace import get_agent_workspace_override

        if get_agent_workspace_override() is None:
            os.environ["AGENT_WORKSPACE_DIR"] = str(Path(workspace).resolve())
    ctx = ProjectContext.from_root(root)
    ctx.apply_env()

    pd = Path(profiles_dir).resolve() if profiles_dir else None
    from abt.artifacts.compile_workflow.required_scope import safe_compute_required_scope_for_selector
    from abt.runtime_context import safe_activate_project

    scope = safe_compute_required_scope_for_selector(root, compile_selector, project_ctx=ctx, cli_vars=cli_vars)

    safe_activate_project(
        root,
        profiles_dir=pd,
        target=target,
        publish_profile_env=publish_profile_env,
        profile=profile,
        # No selector means no model or tool call happens at compile, so no credential namespace is
        # required. Resolving every block eagerly would fail on an unset env_var() in an unused provider.
        required_namespaces=scope.credential_namespaces or frozenset(),
        required_env_vars=scope.env_var_names,
        cli_vars=cli_vars,
    )

    manifest = compile_enriched_manifest(
        root,
        cli_vars=cli_vars,
        compile_selector=compile_selector,
        lazy=lazy,
        live=live,
        enrich_for_docs=enrich_for_docs,
        project_ctx=ctx,
        use_partial_parse=use_partial_parse and not stateless,
        stateless=stateless,
    )

    if write_manifest_file and not no_manifest and not stateless:
        write_manifest(manifest, workspace_manifest_path(ctx))
        if write_compiled:
            from abt.artifacts.compiled_writer import write_compiled_files

            write_compiled_files(manifest, ctx.workspace)

    return manifest
