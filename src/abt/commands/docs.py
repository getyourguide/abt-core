"""``abt docs generate``: compile the manifest (enriched for docs), write it, render the HTML catalog."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from abt.exceptions import AbtError
from abt.log import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class DocsResult:
    #: The HTML catalog written.
    out_path: Path
    #: ``target/manifest.json``, or ``None`` in stateless mode (nothing persisted).
    manifest_path: Path | None


def generate_project_docs(
    project_root: Path,
    *,
    out: str | None,
    target: str | None,
    profiles_dir: str | None,
    cli_vars: dict | None = None,
    lazy: bool | None = None,
    live_compile: bool | None = None,
) -> DocsResult:
    """Generate docs for *project_root*. Must run inside an invocation flag scope (``stateless`` etc.).

    Profiles are optional here: a project without ``profiles.yaml`` still gets its docs.
    """
    from abt.artifacts import write_manifest
    from abt.commands.compile import compile_enriched_manifest, workspace_manifest_path
    from abt.commands.flags import (
        effective_lazy_context_for_bootstrap,
        effective_live_compile,
        partial_parse_cache_enabled,
        require_invocation_flags,
    )
    from abt.docs import generate
    from abt.project import ProjectContext
    from abt.runtime_context import activate_project

    stateless = require_invocation_flags().stateless
    out_path = Path(out.strip()).resolve() if out and out.strip() else None
    if stateless and out_path is None:
        raise AbtError(
            "Cannot generate docs with stateless mode and no explicit --out path.\n"
            "  Stateless mode uses a temp workspace that is cleaned up on exit.\n"
            "  Either provide --out /path/to/output.html or use --no-stateless.",
            code="E_CLI_USAGE",
            exit_code=1,
        )

    os.environ["ABT_PROJECT_ROOT"] = str(project_root)
    ctx = ProjectContext.from_root(project_root)
    ctx.apply_env()
    try:
        activate_project(
            project_root,
            profiles_dir=Path(profiles_dir).resolve() if profiles_dir else None,
            target=target,
            # Docs never call a model or tool, so no credential namespace is required, as in a whole-project
            # compile: an unset env_var() for an unused provider must not fail `abt docs generate`.
            required_namespaces=frozenset(),
        )
    except (FileNotFoundError, ValueError) as exc:
        logger.debug("activate_project skipped (profiles optional for docs generate): %s", exc)

    manifest = compile_enriched_manifest(
        project_root,
        cli_vars=cli_vars,
        lazy=effective_lazy_context_for_bootstrap(lazy),
        live=effective_live_compile(live_compile),
        enrich_for_docs=True,
        use_partial_parse=partial_parse_cache_enabled() and not stateless,
        stateless=stateless,
    )
    manifest_path = None
    if not stateless:
        manifest_path = workspace_manifest_path(ctx)
        write_manifest(manifest, manifest_path)

    out_path = out_path or ctx.workspace / "target" / "docs" / "index.html"
    generate(out_path, manifest=manifest, project_root=project_root)
    return DocsResult(out_path=out_path, manifest_path=manifest_path)


__all__ = ["DocsResult", "generate_project_docs"]
