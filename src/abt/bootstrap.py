"""Shared project bootstrap: context, profile activation, manifest compile/write."""

from __future__ import annotations

import importlib.metadata
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.log import get_logger
from abt.profiles.models import ProfileTarget
from abt.project_root import require_project_root

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.project import ProjectContext

logger = get_logger(__name__)

try:
    _abt_version = importlib.metadata.version("abt-core")
except importlib.metadata.PackageNotFoundError:
    _abt_version = "0.0.0"


@dataclass(frozen=True, slots=True)
class BootstrapState:
    root: Path
    manifest: WritableManifest
    project_ctx: ProjectContext
    merged_template_vars: dict[str, str]


@contextmanager
def bootstrap_project(
    *,
    project_root: str,
    workspace: str | None,
    target: str | None,
    profiles_dir: str | None,
    cli_template_vars: dict | None = None,
    compile_selector: str | None = None,
    compile_prompt_stem: str | None = None,
    manifest_override: WritableManifest | None = None,
    lazy_context: bool | None = None,
    publish_profile_env: bool = True,
    profile: dict[str, Any] | ProfileTarget | None = None,
    dry_run: bool = False,
    live: bool = True,
    no_partial_parse: bool = False,
    stateless: bool = False,
    write_manifest_artifact: bool = True,
    execute: bool = False,
    checkpoint_backend: str | None = None,
    checkpoint_thread_id: str | None = None,
    checkpoint_ephemeral: bool = False,
):
    """Initialize project context and compile a writable manifest.

    When *dry_run* is true, :envvar:`ABT_MOCK_EXTERNAL_CONTEXT` is set to ``1`` for the
    compile step only so Confluence/S3 (and similar) are not fetched; the manifest still
    reflects tool lists and structure needed for the plan preview.

    When *compile_selector* is set (``abt compile -s`` / ``abt test -s``
    / ``abt doctor -s``), :func:`abt.artifacts.compile_manifest` resolves only context
    referenced from that agent selection's delegation closure.
    When *compile_prompt_stem* is set and matches a discovered ``prompts/`` stem, that template is added
    to the selective context consumers so ``{{ context.*() }}`` / ``var()`` in the prompt can resolve.

    When *publish_profile_env* is ``False`` (e.g. :class:`~abt.runner.AbtRunner`), profile
    ``env:`` entries are not written to :data:`os.environ`; use :func:`~abt.runtime_context.get_profile`
    for credentials.

    *live* reaches the systems a project names (MCP servers, external context, remote skills) and
    records test suites in the manifest; without it compile makes no such calls.

    When *stateless* is true, the manifest is not written to disk under the workspace and compile
    cache entries are stored in the shared stateless compile cache instead of workspace
    ``partial_parse`` files.

    When *write_manifest_artifact* is ``False`` the compiled manifest is returned but not written
    to ``target/manifest.json``. ``abt dispatch`` uses this: it compiles a workflow-scoped manifest
    to scope MCP/credential validation, and that narrowed view must not be published
    over the project's shared artifact, which ``abt publish`` and ``abt docs serve`` read without
    recompiling. A scoped compile yields a narrowed manifest, so it is never written here.

    CLI / SDK callers that want compile progress hooks subscribe to the
    :class:`~abt.contracts.events.EventBus` (see :mod:`abt.sdk.reporting` for
    the public reporter adapter). ``bootstrap_project`` emits ``CompileBanner``
    + phase events through the bus; it does not take a reporter kwarg.

    When *execute* is true (``abt run``/``abt dispatch`` — an agent is actually about to be
    invoked, not just compiled), the ``execute``/``checkpoint.is_first_turn()`` Jinja globals
    are resolved before compiling, from *checkpoint_backend*/*checkpoint_thread_id*/
    *checkpoint_ephemeral* (CLI flags) merged with the project's ``abt.yaml`` ``checkpoint:``
    config — see :func:`abt.checkpoint.execute_context.resolve_checkpoint_execute_context`.
    """
    from abt.artifacts import write_manifest
    from abt.commands.compile import compile_enriched_manifest, workspace_manifest_path
    from abt.commands.flags import (
        effective_lazy_context_for_bootstrap,
        effective_no_partial_parse,
        effective_stateless,
    )
    from abt.contracts.events import CompileBanner, emit
    from abt.project import (
        ProjectConfig,
        ProjectContext,
        load_template_vars_from_abt_yaml,
        load_template_vars_from_vars_yaml,
        merge_template_var_dicts,
    )

    root = require_project_root(project_root)
    lazy_context = effective_lazy_context_for_bootstrap(lazy_context)
    no_partial_parse = effective_no_partial_parse(no_partial_parse)
    stateless = effective_stateless(stateless, project_root=root)
    logger.info(
        "[BOOTSTRAP] Starting bootstrap: root=%s target=%r compile_selector=%r lazy_context=%r live=%r",
        root,
        target,
        compile_selector,
        lazy_context,
        live,
    )
    os.environ["ABT_PROJECT_ROOT"] = str(root)
    if workspace:
        from abt.contracts.workspace import get_agent_workspace_override

        if get_agent_workspace_override() is None:
            os.environ["AGENT_WORKSPACE_DIR"] = str(Path(workspace).resolve())

    project_ctx = ProjectContext.from_root(root)
    project_ctx.apply_env()

    pd = Path(profiles_dir).resolve() if profiles_dir else None
    from abt.runtime_context import safe_activate_project

    required_namespaces = None
    required_env_vars = None
    # ``--manifest``: its compiled config is the run's config; the local abt.yaml is never parsed.
    project_config = manifest_override.project_config if manifest_override is not None else None
    if manifest_override is None:
        from abt.artifacts.compile_workflow.required_scope import safe_compute_required_scope_for_selector

        scope = safe_compute_required_scope_for_selector(
            root, compile_selector, project_ctx=project_ctx, cli_vars=cli_template_vars
        )
        # No selector selects no agent, so no credential namespace is required, as in a whole-project
        # compile: an unset env_var() for an unused provider must not fail `abt doctor` or `abt test
        # --dry-run`. A model or tool built later still fails on its own missing credential.
        required_namespaces = scope.credential_namespaces if (compile_selector or "").strip() else frozenset()
        required_env_vars = scope.env_var_names

    activated = safe_activate_project(
        root,
        profiles_dir=pd,
        target=target,
        publish_profile_env=publish_profile_env,
        profile=profile,
        required_namespaces=required_namespaces,
        required_env_vars=required_env_vars,
        project_config=project_config,
        cli_vars=cli_template_vars,
    )

    merged = merge_template_var_dicts(
        {**load_template_vars_from_vars_yaml(root), **load_template_vars_from_abt_yaml(root)},
        cli_template_vars,
    )
    if project_config is None:
        # Pre-compile only (``checkpoint:`` for the execute globals); the compile re-parses it.
        project_config = ProjectConfig.from_abt_yaml(root, cli_vars=cli_template_vars)
    from abt.checkpoint.execute_context import resolve_checkpoint_execute_context

    checkpoint_execute_ctx = resolve_checkpoint_execute_context(
        execute=execute,
        project_checkpoint=project_config.checkpoint,
        workspace_dir=project_ctx.workspace,
        agent_name=compile_selector,
        checkpoint_backend=checkpoint_backend,
        checkpoint_thread_id=checkpoint_thread_id,
        checkpoint_ephemeral=checkpoint_ephemeral,
        project_ctx=project_ctx,
    )
    resolved_target = (activated.target_name if activated else "") or target or "default"
    emit(
        CompileBanner(
            message=(
                f"Running with abt={_abt_version} on project `{root.name}` (target={resolved_target}, live={live})"
            )
        )
    )
    prev_mec: str | None = None
    if dry_run:
        prev_mec = os.environ.get("ABT_MOCK_EXTERNAL_CONTEXT")
        os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = "1"
    try:
        manifest = compile_enriched_manifest(
            root,
            cli_vars=cli_template_vars,
            compile_selector=compile_selector,
            compile_prompt_stem=compile_prompt_stem,
            lazy=lazy_context,
            manifest_override=manifest_override,
            live=live,
            project_ctx=project_ctx,
            use_partial_parse=not no_partial_parse and manifest_override is None and not stateless,
            stateless=stateless,
            checkpoint_execute_ctx=checkpoint_execute_ctx,
        )
    finally:
        if dry_run:
            if prev_mec is None:
                os.environ.pop("ABT_MOCK_EXTERNAL_CONTEXT", None)
            else:
                os.environ["ABT_MOCK_EXTERNAL_CONTEXT"] = prev_mec
    logger.info("[BOOTSTRAP] Manifest compiled with %d agents", len(manifest.agents))
    from abt.runtime_context import bind_project_config

    bind_project_config(manifest.project_config)
    if not stateless and write_manifest_artifact:
        manifest_path = workspace_manifest_path(project_ctx)
        write_manifest(manifest, manifest_path)
        logger.debug("[BOOTSTRAP] Manifest written to %s", manifest_path)
    logger.info("[BOOTSTRAP] Bootstrap completed for root=%s", root)
    yield BootstrapState(
        root=root,
        manifest=manifest,
        project_ctx=project_ctx,
        merged_template_vars=merged,
    )
