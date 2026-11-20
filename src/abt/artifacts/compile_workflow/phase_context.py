"""Resolve external/local contexts, compile prompt bodies, materialize ``target/context/``."""

from __future__ import annotations

from typing import Any

from abt.artifacts.compile_workflow.types import (
    CompileRequest,
    ContextPhaseResult,
    DiscoveryPhaseResult,
    SelectivePhaseResult,
    TemplateVarsPhaseResult,
)
from abt.artifacts.context_workflow import _compile_project_contexts, _materialize_context_files, effective_lazy_context
from abt.artifacts.models import PromptResource
from abt.context import ContextNamespace, EnvVarError, VarCallable, render_prompt_context_only
from abt.exceptions import CompilationError
from abt.log import get_logger

logger = get_logger(__name__)


def _compile_prompt_contents(
    prompts: dict[str, PromptResource],
    *,
    context_cache: dict[str, str],
    var_callable: VarCallable,
    selected_consumers: set[str] | None = None,
    checkpoint_execute_ctx: Any | None = None,
) -> dict[str, PromptResource]:
    """Render prompt templates at compile time into ``compiled_content``."""
    if not prompts:
        return prompts
    ctx_ns = ContextNamespace(
        context_cache,
        has_file_tools=False,
        for_artifact=False,
    )
    out: dict[str, PromptResource] = {}
    for name, pr in prompts.items():
        if selected_consumers is not None and f"prompt:{name}" not in selected_consumers:
            out[name] = pr.model_copy(update={"compiled_content": pr.content})
            continue
        try:
            compiled = render_prompt_context_only(
                pr.content,
                context_namespace=ctx_ns,
                var_callable=var_callable,
                checkpoint_execute_ctx=checkpoint_execute_ctx,
                guard_upstream_refs=True,
            )
        except EnvVarError as exc:
            raise CompilationError(f"Prompt '{name}': {exc}", code="E_ENV_VAR_TEMPLATE") from exc
        out[name] = pr.model_copy(update={"compiled_content": compiled})
    return out


def run_context_phase(
    request: CompileRequest,
    discovery: DiscoveryPhaseResult,
    selective: SelectivePhaseResult,
    template_vars: TemplateVarsPhaseResult,
) -> ContextPhaseResult:
    """Fetch context namespaces, render prompts, write workspace context files."""
    root = request.project_root.absolute()
    context_cache, context_resources = _compile_project_contexts(
        project_root=root,
        providers_dir=discovery.project_ctx.providers_dir,
        nodes=discovery.nodes,
        prompts=discovery.prompt_resources,
        var_callable=template_vars.var_callable,
        selected_consumers=selective.selective_consumers,
        live=request.live,
    )
    prompt_resources = _compile_prompt_contents(
        discovery.prompt_resources,
        context_cache=context_cache,
        var_callable=template_vars.var_callable,
        selected_consumers=selective.selective_consumers,
        checkpoint_execute_ctx=request.checkpoint_execute_ctx,
    )
    context_file_index = _materialize_context_files(
        context_resources=context_resources,
        workspace=discovery.project_ctx.workspace,
        lazy=effective_lazy_context(request.lazy),
    )
    logger.info(
        "[COMPILE] Materialized %d context namespaces into workspace",
        len(context_resources),
    )
    return ContextPhaseResult(
        context_cache=context_cache,
        context_resources=context_resources,
        prompt_resources=prompt_resources,
        context_file_index=context_file_index,
    )
