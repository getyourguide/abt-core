"""Compile-time context resolution and target/context materialisation."""

from __future__ import annotations

import contextvars
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import abt.context.resolver as _ctx_resolver
from abt.artifacts.context_files import context_layout, write_context_files
from abt.artifacts.models import ContextResource, PromptResource, WritableManifest
from abt.artifacts.selective_local_context_bfs import expand_selective_local_context_refs, selective_compile_seed_bodies
from abt.context import (
    ContextNamespace,
    EnvVarError,
    VarCallable,
    render_prompt_context_only,
)
from abt.context import (
    extract_context_refs as extract_template_context_refs,
)
from abt.context.resolver import ContextRef, context_source_string, topo_sort_local_contexts
from abt.exceptions import CompilationError
from abt.infra.env import effective_lazy_context
from abt.infra.io.atomic_write import atomic_dir
from abt.infra.io.private_files import PRIVATE_DIR_MODE
from abt.infra.io.workspace import context_dir_lock
from abt.log import get_logger
from abt.packages.discovery import installed_package_roots
from abt.packages.spec import load_package_manifest, package_python_id
from abt.runtime.agent_node import AgentNode
from abt.selector import SelectedAgent, full_upstream_closure

logger = get_logger(__name__)


def _discover_local_context_files(context_dir: Path) -> dict[str, str]:
    """Return mapping context name -> raw file body for ``context/**/*.md``."""
    if not context_dir.is_dir():
        return {}
    out: dict[str, str] = {}
    for md_path in sorted(context_dir.rglob("*.md")):
        rel = md_path.relative_to(context_dir)
        name = rel.with_suffix("").as_posix()
        try:
            out[name] = md_path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("Could not read context file %s: %s", md_path, exc)
    return out


def _package_context_map_for_root(pr: Path) -> dict[str, str]:
    """Resolved context files for one installed package directory (thread-safe)."""
    manifest = load_package_manifest(pr)
    prefix = package_python_id(str(manifest.get("name") or pr.name))
    ctx_dir = pr / "context"
    if not ctx_dir.is_dir():
        return {}
    return {f"{prefix}.{k}": v for k, v in _discover_local_context_files(ctx_dir).items()}


def _discover_package_context_files_for_roots(roots: list[Path]) -> dict[str, str]:
    """Context from ``.abt_packages/*/context/**/*.md`` with ``package_python_id.name`` keys.

    Multiple packages are scanned in parallel; merge order follows *roots* (already sorted).
    """
    if not roots:
        return {}
    if len(roots) == 1:
        return _package_context_map_for_root(roots[0])
    max_workers = min(8, len(roots))
    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="abt_pkg_ctx") as pool:
        futs = {pr: pool.submit(contextvars.copy_context().run, _package_context_map_for_root, pr) for pr in roots}
        out: dict[str, str] = {}
        for pr in roots:
            out.update(futs[pr].result())
        return out


def _discover_package_context_files(project_root: Path) -> dict[str, str]:
    """Context from ``.abt_packages/*/context/**/*.md`` with ``package_python_id.name`` keys."""
    return _discover_package_context_files_for_roots(installed_package_roots(project_root))


def _compile_project_contexts(
    *,
    project_root: Path,
    providers_dir: Path | None = None,
    nodes: dict[str, AgentNode],
    prompts: dict[str, PromptResource],
    var_callable: VarCallable,
    selected_consumers: set[str] | None = None,
    live: bool = True,
) -> tuple[dict[str, str], list[ContextResource]]:
    """Resolve context bodies for *selected_consumers* or the whole project when None.

    Unless *live*, a single unresolvable external context (e.g. a moved
    ``context.github`` file, a Confluence/S3 hiccup) degrades to empty content
    with a warning instead of aborting the whole compile — so ``abt watch`` keeps
    serving every healthy workflow's triggers when one agent's ref goes stale.
    """
    context_dir = project_root / "context"
    pkg_roots = installed_package_roots(project_root)
    if not pkg_roots:
        pkg_raw: dict[str, str] = {}
        local_only = _discover_local_context_files(context_dir)
    else:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="abt_ctx_seed") as pool:
            fut_pkg = pool.submit(_discover_package_context_files_for_roots, pkg_roots)
            fut_loc = pool.submit(_discover_local_context_files, context_dir)
            pkg_raw = fut_pkg.result()
            local_only = fut_loc.result()
    local_raw = {**pkg_raw, **local_only}
    local_names = set(local_raw)

    used_by: dict[str, set[str]] = defaultdict(set)
    ref_by_name: dict[str, ContextRef] = {}

    def _record_refs(consumer: str, body: str) -> None:
        ctx_refs = extract_template_context_refs(body, providers_dir=providers_dir)
        for ref in ctx_refs:
            used_by[ref.name].add(consumer)
            if ref.name in ref_by_name:
                ex = ref_by_name[ref.name]
                if ex.provider != ref.provider:
                    raise ValueError(f"Context name {ref.name!r} is used as both {ex.provider!r} and {ref.provider!r}")
                if ex.kwargs != ref.kwargs:
                    raise ValueError(
                        f"Conflicting context kwargs for name {ref.name!r}: first {ex.kwargs!r}, then {ref.kwargs!r}"
                    )
            else:
                ref_by_name[ref.name] = ref

    seen_local_ctx: frozenset[str] = frozenset()
    if selected_consumers is None:
        for aname, node in nodes.items():
            body = (node.raw_system_prompt or node.system_prompt or "").strip()
            if body:
                _record_refs(f"agent:{aname}", body)
        for pname, pr in prompts.items():
            if pr.content.strip():
                _record_refs(f"prompt:{pname}", pr.content)
        for cname, text in local_raw.items():
            if text.strip():
                _record_refs(f"context:{cname}", text)
    else:
        for key in selected_consumers:
            if key.startswith("agent:"):
                aname = key.removeprefix("agent:")
                node = nodes.get(aname)
                if node is None:
                    logger.warning(
                        "[COMPILE] Selective context: selected consumer %r references "
                        "unknown agent %r — skipping context scan for this entry.",
                        key,
                        aname,
                    )
                    continue
                body = (node.raw_system_prompt or node.system_prompt or "").strip()
                if body:
                    _record_refs(key, body)
            elif key.startswith("prompt:"):
                pname = key.removeprefix("prompt:")
                pr = prompts.get(pname)
                if pr is None:
                    logger.warning(
                        "[COMPILE] Selective context: selected consumer %r references "
                        "unknown prompt %r — skipping context scan for this entry.",
                        key,
                        pname,
                    )
                elif pr.content.strip():
                    _record_refs(key, pr.content)

        def _on_local_context(cname: str, text: str) -> None:
            _record_refs(f"context:{cname}", text)

        _, seen_local_ctx = expand_selective_local_context_refs(
            local_raw,
            selective_compile_seed_bodies(
                selected_consumers,
                nodes=nodes,
                prompts=prompts,
                project_root=project_root,
            ),
            on_local_context=_on_local_context,
            providers_dir=providers_dir,
        )

    # External refs first (parallel I/O for Confluence/S3)
    content_map: dict[str, str] = {}
    external: list[tuple[str, ContextRef]] = [
        (name, ref) for name, ref in ref_by_name.items() if ref.provider != "local"
    ]
    if external:
        max_workers = min(32, max(1, len(external)))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="abt_ctx_fetch") as pool:
            futs = {
                pool.submit(
                    contextvars.copy_context().run,
                    _ctx_resolver.resolve_context_content,
                    ref,
                    project_root,
                    providers_dir=providers_dir,
                ): name
                for name, ref in external
            }
            for fut in as_completed(futs):
                name = futs[fut]
                try:
                    content_map[name] = fut.result()
                except Exception as exc:
                    if live:
                        # Keep the cause's remedy and exit status: the CLI prints ``hint`` and exits with ``exit_code``.
                        raise CompilationError(
                            f"Context {name!r} failed to resolve: {exc}",
                            code="E_CONTEXT_FETCH",
                            hint=getattr(exc, "hint", None),
                            exit_code=getattr(exc, "exit_code", 2),
                        ) from exc
                    # Degrade, don't abort: empty content keeps the ref satisfied
                    # (not flagged "missing" below) so dependent prompts compile
                    # with the section omitted rather than failing the batch.
                    logger.warning(
                        "[COMPILE] context %r failed to resolve (%s) — using empty content; consumers %s will omit it",
                        name,
                        exc,
                        sorted(used_by.get(name, set())),
                    )
                    content_map[name] = ""

    local_names_scope = local_names if selected_consumers is None else seen_local_ctx
    edges: dict[str, set[str]] = {n: set() for n in local_names_scope}
    for cname in local_names_scope:
        text = local_raw.get(cname, "")
        refs = extract_template_context_refs(text, providers_dir=providers_dir)
        for r in refs:
            if r.provider == "local" and r.name in local_names_scope:
                edges[cname].add(r.name)

    order = topo_sort_local_contexts(local_names=local_names_scope, edges=edges)
    for cname in order:
        raw = local_raw[cname]
        ns = ContextNamespace(
            content_map,
            has_file_tools=True,
            for_artifact=True,
        )
        try:
            content_map[cname] = render_prompt_context_only(raw, context_namespace=ns, var_callable=var_callable)
        except EnvVarError as exc:
            raise CompilationError(f"Context '{cname}': {exc}", code="E_ENV_VAR_TEMPLATE") from exc

    missing = [n for n in ref_by_name if n not in content_map]
    if missing:
        raise CompilationError(
            "Missing context definition(s) for: "
            + ", ".join(sorted(missing))
            + " — add context/<name>.md or fix provider kwargs.",
            code="E_MISSING_CONTEXT",
        )

    resources: list[ContextResource] = []
    if selected_consumers is None:
        all_names = sorted(set(content_map.keys()) | set(local_raw.keys()))
    else:
        all_names = sorted(content_map.keys())
    for name in all_names:
        ref = ref_by_name.get(name)
        provider = ref.provider if ref is not None else "local"
        source = context_source_string(ref, providers_dir=providers_dir) if ref is not None else f"context/{name}.md"
        resources.append(
            ContextResource(
                name=name,
                provider=provider,
                source=source,
                content=content_map[name],
                used_by=sorted(used_by.get(name, set())),
            )
        )
    return content_map, resources


def _materialize_context_files(
    *,
    context_resources: list[ContextResource],
    workspace: Path,
    lazy: bool = False,
) -> dict[str, tuple[str, str]]:
    """Write resolved context files under ``<workspace>/target/context/<provider>/``.

    Returns a lookup mapping ``context_name -> (provider, safe_stem)`` used by runtime
    rendering to build stable ``content_path`` values without rewriting files.

    When *lazy* is true and the context directory already exists, reuse disk only if
    every expected ``<provider>/<stem>.md`` file is present; otherwise re-materialize.
    """
    root = (workspace / "target" / "context").resolve()
    if lazy and root.is_dir():
        index = {resource.name: (provider, stem) for resource, provider, stem in context_layout(context_resources)}
        missing = [name for name, (provider, stem) in index.items() if not (root / provider / f"{stem}.md").is_file()]
        if not missing:
            return index
        logger.warning(
            "Lazy context reuse skipped; missing files for %s — re-materializing target/context",
            ", ".join(missing),
        )

    # Built beside ``root`` and swapped in whole, so a concurrent compile (another process, which
    # ``context_dir_lock`` cannot reach) never deletes or sees a half-written ``target/context/``.
    with context_dir_lock, atomic_dir(root, mode=PRIVATE_DIR_MODE) as staging:
        return write_context_files(context_resources, staging)


def _agents_in_upstream_delegation_scope(
    selected: SelectedAgent,
    parent_map: dict[str, list[str]],
) -> frozenset[str]:
    """Agents that must be fully compiled for *selected* (matches runtime delegation graph).

    A selection always means "the agent plus its full upstream delegation closure" now
    (a selector always selects the agent's full closure).
    """
    return full_upstream_closure(selected.name, parent_map)


def materialize_context_from_manifest(
    manifest: WritableManifest,
    workspace: Path,
    *,
    lazy: bool | None = None,
) -> dict[str, tuple[str, str]]:
    """Write ``manifest.contexts`` under ``<workspace>/target/context/`` for runtime."""
    return _materialize_context_files(
        context_resources=list(manifest.contexts),
        workspace=workspace,
        lazy=effective_lazy_context(lazy),
    )
