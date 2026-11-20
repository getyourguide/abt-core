"""Merge template vars, validate ``var()`` requirements, render output configs."""

from __future__ import annotations

from pathlib import Path
from typing import Any, TypeVar

from abt.artifacts.compile_workflow.template_sources import files_using_vars, template_texts
from abt.artifacts.compile_workflow.types import (
    CompileRequest,
    DiscoveryPhaseResult,
    SelectivePhaseResult,
    TemplateVarsPhaseResult,
)
from abt.artifacts.models import PromptResource
from abt.artifacts.selective_local_context_bfs import selective_template_bodies_for_var_scan
from abt.context import VarCallable, extract_config_var_names, extract_required_var_names
from abt.context.io_config_template import deferred_config_paths, render_io_config_value
from abt.log import get_logger
from abt.project import load_template_vars_from_abt_yaml, load_template_vars_from_vars_yaml, merge_template_var_dicts
from abt.runtime.agent_node import AgentNode

logger = get_logger(__name__)


def _collect_required_var_names_from_bodies(bodies: list[str]) -> set[str]:
    req: set[str] = set()
    for text in bodies:
        if text.strip():
            req |= extract_required_var_names(text)
    return req


def _collect_required_var_names_from_io_resources(
    *,
    source_resources: dict[str, Any],
    exposure_resources: dict[str, Any],
    retriever_resources: dict[str, Any],
    transformer_resources: dict[str, Any],
) -> set[str]:
    """Required ``var('name')`` from standalone retriever/transformer/source/exposure configs.

    All are standalone, referenced-by-name resources (not scoped to a single consumer) —
    scanned unconditionally, same as a full compile, even during a selective compile: cheap,
    and avoids an extra agent -> ref join to narrow them.
    """
    req: set[str] = set()
    for rres in retriever_resources.values():
        q = (getattr(rres, "query", None) or "").strip()
        if q:
            req |= extract_required_var_names(q)
        req |= extract_config_var_names(rres.config)[0]
        req |= extract_config_var_names(getattr(rres, "prompt_transform_config", {}) or {})[0]
    for tres in transformer_resources.values():
        req |= extract_config_var_names(tres.config)[0]
    for sres in source_resources.values():
        req |= extract_config_var_names(sres.config)[0]
    for eres in exposure_resources.values():
        req |= extract_config_var_names(eres.config)[0]
    return req


def _collect_required_var_names_for_compile(
    *,
    nodes: dict[str, AgentNode],
    prompts: dict[str, PromptResource],
    local_context_raw: dict[str, str],
    retriever_resources: dict[str, Any],
    transformer_resources: dict[str, Any],
    project_root: Path,
    source_resources: dict[str, Any],
    exposure_resources: dict[str, Any],
) -> set[str]:
    """Union of required ``var('name')`` names across agents, prompts, local context, and I/O config."""
    req: set[str] = set()
    for node in nodes.values():
        body = (node.raw_system_prompt or node.system_prompt or "").strip()
        if body:
            req |= extract_required_var_names(body)
        for template_str in node.raw_var_templates.values():
            if isinstance(template_str, str) and template_str.strip():
                req |= extract_required_var_names(template_str)
    for pr in prompts.values():
        if pr.content.strip():
            req |= extract_required_var_names(pr.content)
    for text in local_context_raw.values():
        if text.strip():
            req |= extract_required_var_names(text)
    req |= _collect_required_var_names_from_io_resources(
        source_resources=source_resources,
        exposure_resources=exposure_resources,
        retriever_resources=retriever_resources,
        transformer_resources=transformer_resources,
    )
    return req


def _describe_missing(names: list[str], discovery: DiscoveryPhaseResult, root: Path) -> str:
    """Quote each name, with the files using it (the first three) so the error says where to look.

    Run only once a name is known to be missing. It covers the whole project, so a selective compile may name a file
    the selection did not include next to the one that triggered the error.
    """
    files = files_using_vars(names, template_texts(discovery, root))

    def where(name: str) -> str:
        shown = files[name][:3]
        more = f" and {len(files[name]) - 3} more" if len(files[name]) > 3 else ""
        return f"{name!r} (used in {', '.join(shown)}{more})" if shown else repr(name)

    return ", ".join(where(n) for n in names)


T_io = TypeVar("T_io")


def _compile_io_configs(
    resources: dict[str, T_io],
    *,
    var_callable: VarCallable,
) -> dict[str, T_io]:
    """Type-preserving Jinja render of ``config`` for inputs and outputs.

    Top-level ``var()`` renders here. ``env_var()`` strings stay verbatim so secrets never reach the
    manifest, and nested values are left alone; their paths are recorded so sources/exposures render
    exactly those when they fetch/fire.
    """
    if not resources:
        return resources
    out: dict[str, T_io] = {}
    for name, res in resources.items():
        rendered = {
            k: render_io_config_value(v, var_callable=var_callable, strict=True, defer_env_var=True)
            for k, v in res.config.items()
        }
        out[name] = res.model_copy(
            update={"config": rendered, "deferred_config": deferred_config_paths(res.config, nested_templates=True)}
        )
    return out


def run_template_vars_phase(
    request: CompileRequest,
    discovery: DiscoveryPhaseResult,
    selective: SelectivePhaseResult,
) -> TemplateVarsPhaseResult:
    """Build :class:`~abt.context.VarCallable` and fail fast on missing required names."""
    root = request.project_root.absolute()
    # Precedence (lowest → highest): vars.yaml → abt.yaml vars: → CLI --vars
    vars_yaml = load_template_vars_from_vars_yaml(root)
    abt_yaml_vars = load_template_vars_from_abt_yaml(root)
    project_vars = {**vars_yaml, **abt_yaml_vars}
    merged_var_strings = merge_template_var_dicts(
        project_vars,
        request.cli_vars,
    )
    if selective.selective_consumers is None:
        required_names = _collect_required_var_names_for_compile(
            nodes=discovery.nodes,
            prompts=discovery.prompt_resources,
            local_context_raw=discovery.local_context_raw,
            retriever_resources=discovery.retriever_resources,
            transformer_resources=discovery.transformer_resources,
            project_root=root,
            source_resources=discovery.source_resources,
            exposure_resources=discovery.exposure_resources,
        )
    else:
        scan_bodies = selective_template_bodies_for_var_scan(
            selective.selective_consumers,
            nodes=discovery.nodes,
            prompts=discovery.prompt_resources,
            project_root=root,
            local_raw=discovery.local_context_raw,
            providers_dir=discovery.project_ctx.providers_dir,
        )
        required_names = _collect_required_var_names_from_bodies(scan_bodies)
        required_names |= _collect_required_var_names_from_io_resources(
            source_resources=discovery.source_resources,
            exposure_resources=discovery.exposure_resources,
            retriever_resources=discovery.retriever_resources,
            transformer_resources=discovery.transformer_resources,
        )
    missing_required = sorted(required_names - set(merged_var_strings))
    if missing_required:
        raise ValueError(
            "Missing required template variable(s) "
            + _describe_missing(missing_required, discovery, root)
            + " — define them in vars.yaml, under vars: in abt.yaml, or pass --vars (YAML/JSON dict)."
        )
    var_callable = VarCallable(merged_var_strings)
    source_resources = _compile_io_configs(
        discovery.source_resources,
        var_callable=var_callable,
    )
    exposure_resources = _compile_io_configs(
        discovery.exposure_resources,
        var_callable=var_callable,
    )
    return TemplateVarsPhaseResult(
        merged_var_strings=merged_var_strings,
        var_callable=var_callable,
        source_resources=source_resources,
        exposure_resources=exposure_resources,
    )
