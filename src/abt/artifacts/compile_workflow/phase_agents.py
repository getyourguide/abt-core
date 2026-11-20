"""Build serialisable :class:`~abt.artifacts.models.AgentResource` map."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.artifacts.compile_workflow.types import (
    AgentResourcesPhaseResult,
    CompileRequest,
    ContextPhaseResult,
    DiscoveryPhaseResult,
    SelectivePhaseResult,
    TemplateVarsPhaseResult,
)
from abt.artifacts.models import ActivatesRef, AgentResource
from abt.context import EnvVarError, VarCallable
from abt.context.io_config_template import render_config_tree, render_io_config_value
from abt.core.handlers.registry import HandlerRegistry
from abt.core.handlers.resolve import resolve_handler_use_sites
from abt.exceptions import CompilationError
from abt.project import ProjectConfig
from abt.runtime.agent_node import ActivatesEntry, AgentNode
from abt.runtime.effective_config import SUBAGENT_MODES
from abt.runtime.jinja_rendering import compiled_system_prompt_variants

# Placeholder prompt for loom `mode: remote` agents. Their real prompt lives on the
# producer and is never used locally (execution goes over HTTP); the local node just
# needs a non-empty prompt to validate. Deliberately omits the endpoint to avoid
# leaking an internal service URL into the manifest / any LLM context.
_REMOTE_STUB_PROMPT = "Remote agent {name!r} — invoked over HTTP on the producing service (loom mode: remote)."

_SPEC_FIELD_COERCIONS: dict[str, type] = {
    "temperature": float,
    "recursion_limit": int,
}


def _coerce_spec_field(field_name: str, value: str) -> Any:
    if field_name in ("model_id", "output_schema"):
        stripped = value.strip()
        return stripped if stripped else None
    coercion = _SPEC_FIELD_COERCIONS.get(field_name)
    if coercion is None:
        return value
    try:
        return coercion(value)
    except (TypeError, ValueError) as exc:
        raise CompilationError(
            f"Frontmatter field {field_name!r} rendered to {value!r}, cannot convert to {coercion.__name__}"
        ) from exc


def _validate_middleware_declarations(node: AgentNode, project_root: Path) -> None:
    """Validate middleware names and config at compile time."""
    raw_mw = getattr(node, "middleware", None)
    if raw_mw is None:
        return

    from abt.middleware.registry import all_middleware_names
    from abt.middleware.resolver import parse_middleware_list

    try:
        parsed = parse_middleware_list(raw_mw)
    except ValueError as exc:
        raise CompilationError(
            f"Agent '{node.name}': invalid middleware declaration: {exc}",
            code="E_INVALID_MIDDLEWARE",
        ) from exc

    if not parsed:
        return

    providers_dir = project_root / "middlewares"
    available_names = all_middleware_names(providers_dir=providers_dir)
    for entry in parsed:
        name = next(iter(entry))
        if name not in available_names:
            available = ", ".join(sorted(available_names))
            raise CompilationError(
                f"Agent '{node.name}': unknown middleware '{name}'. "
                f"Available: {available}. "
                f"If this is a third-party middleware, ensure its package is installed.",
                code="E_UNKNOWN_MIDDLEWARE",
            )
        _check_middleware_config(name, entry[name], providers_dir, where=f"Agent '{node.name}'")


def _check_middleware_config(name: str, config: Any, providers_dir: Path, *, where: str) -> None:
    """Fail ``abt compile`` on a middleware config key or value its middleware rejects."""
    from abt.middleware.registry import check_middleware_config

    if isinstance(config, dict) and config.get("enabled") is False:
        return
    try:
        check_middleware_config(name, config, providers_dir=providers_dir)
    except ValueError as exc:
        raise CompilationError(f"{where}: {exc}", code="E_INVALID_MIDDLEWARE_CONFIG") from exc


def _validate_output_schema(node: AgentNode, output_schema: Any, *, project_root: Path) -> None:
    """Reject an output_schema (inline or ``module.Class``) that can't build a usable model, at compile time."""
    if isinstance(output_schema, str) and node.loom_remote is None:
        from abt.runtime.base import get_contracts_dir
        from abt.runtime.contract_resolver import resolve_contract

        try:
            resolve_contract(output_schema, get_contracts_dir(), project_root=project_root)
        except Exception as exc:
            raise CompilationError(
                f"Agent '{node.name}': invalid output_schema {output_schema!r}: {exc}",
                code="E_INVALID_OUTPUT_SCHEMA",
            ) from exc
        return
    if not isinstance(output_schema, dict):
        return

    from abt.runtime.contract_resolver import inline_schema_to_model

    try:
        inline_schema_to_model(
            output_schema,
            name=node.name.replace("-", "_").title().replace("_", "") or "InlineSchema",
        )
    except (ValueError, TypeError) as exc:
        # TypeError covers a property name that shadows a pydantic model kwarg (e.g.
        # "model_config") — create_model rejects it with a TypeError, not a ValueError.
        raise CompilationError(
            f"Agent '{node.name}': invalid output_schema: {exc}",
            code="E_INVALID_OUTPUT_SCHEMA",
        ) from exc


def _rendered_spec_data(node: AgentNode, var_callable: VarCallable) -> dict[str, Any]:
    """Agent spec fields with every ``var()`` template rendered (frontmatter fields + middleware).

    Middleware ``env_var()`` calls stay verbatim (secrets) — resolved when the agent is built.
    """
    spec_data = dict(node.model_dump_agent_spec_core())
    for field_name, template_str in node.raw_var_templates.items():
        rendered = render_io_config_value(template_str, var_callable=var_callable, strict=True)
        spec_data[field_name] = _coerce_spec_field(field_name, str(rendered))
    if spec_data.get("middleware"):
        spec_data["middleware"] = render_config_tree(
            spec_data["middleware"],
            var_callable=var_callable,
            coerce_scalars=True,
            defer_env_var=True,
            inert_var_output=True,
        )
    return spec_data


def _validated_subagent_mode(agent: str, dep: str, raw: object) -> str | None:
    """Normalise a per-reference ``mode:``; reject unknown values at compile time."""
    if raw is None:
        return None
    mode = str(raw).strip().lower()
    if mode not in SUBAGENT_MODES:
        raise CompilationError(
            f"Agent '{agent}': subagent '{dep}' has invalid mode {raw!r}; expected one of {', '.join(SUBAGENT_MODES)}.",
            code="E_INVALID_SUBAGENT_MODE",
        )
    return mode


def _node_to_resource(
    node: AgentNode,
    *,
    project_name: str,
    project_root: Path,
    few_shots_dir: Path,
    context_cache: dict[str, str],
    context_file_index: dict[str, tuple[str, str]] | None = None,
    var_callable: VarCallable,
    providers_dir: Path | None = None,
    compile_fully: bool = True,
    handler_registry: HandlerRegistry | None = None,
    context_mode: str = "auto",
    checkpoint_execute_ctx: Any | None = None,
) -> AgentResource:
    """Convert runtime AgentNode (with Paths) to serialisable AgentResource."""

    def _opt_int(val: object) -> int | None:
        if val is None:
            return None
        try:
            v = int(val)
        except (TypeError, ValueError):
            return None
        return v if v >= 1 else None

    activates = [
        ActivatesRef(
            name=dep_name,
            model_id_override=overrides.get("model_id"),
            temperature_override=overrides.get("temperature"),
            recursion_limit_override=_opt_int(overrides.get("recursion_limit")),
            depth_override=_opt_int(overrides.get("depth")),
            mode_override=_validated_subagent_mode(node.name, dep_name, overrides.get("mode")),
        )
        for dep_name, overrides in node.iter_activates_items()
    ]

    few_shot_contents: list[str] = []
    for rel in node.few_shots or []:
        path = (few_shots_dir / rel).resolve()
        if path.is_file():
            few_shot_contents.append(path.read_text(encoding="utf-8").strip())

    # Python-defined agents can compute prompts dynamically at runtime.
    # For compile artifacts, we intentionally omit static prompt body for *.py sources.
    if compile_fully:
        try:
            compiled_prompt, runtime_compiled_prompt, runtime_compiled_prompt_no_file_tools = (
                compiled_system_prompt_variants(
                    node,
                    context_cache=context_cache,
                    var_callable=var_callable,
                    file_index=context_file_index or {},
                    providers_dir=providers_dir,
                    context_mode=context_mode,
                    checkpoint_execute_ctx=checkpoint_execute_ctx,
                )
            )
        except EnvVarError as exc:
            raise CompilationError(
                f"Agent '{node.name}' ({node.source_path}): {exc}", code="E_ENV_VAR_TEMPLATE"
            ) from exc
        except Exception as exc:
            raise CompilationError(
                f"Agent '{node.name}' ({node.source_path}): {exc}",
                code="E_AGENT_TEMPLATE_ERROR",
            ) from exc
    else:
        compiled_prompt = ""
        runtime_compiled_prompt = ""
        runtime_compiled_prompt_no_file_tools = ""
    raw_sp = node.raw_system_prompt if node.source_path.suffix == ".md" else ""

    spec_data = _rendered_spec_data(node, var_callable)

    _validate_output_schema(node, spec_data.get("output_schema"), project_root=project_root)
    _validate_middleware_declarations(node, project_root)

    if handler_registry is not None:
        on_success = resolve_handler_use_sites(
            node.on_success,
            registry=handler_registry,
            site_label=f"agent {node.name}",
            event="on_success",
            var_callable=var_callable,
        )
        on_failure = resolve_handler_use_sites(
            node.on_failure,
            registry=handler_registry,
            site_label=f"agent {node.name}",
            event="on_failure",
            var_callable=var_callable,
        )
    else:
        on_success = []
        on_failure = []

    origin = getattr(node, "_loom_origin", "local")
    return AgentResource(
        **spec_data,
        unique_id=f"agent.{project_name}.{node.name}",
        source_path=str(node.source_path.relative_to(project_root)),
        origin=origin,
        activates=activates,
        few_shots=few_shot_contents,
        raw_system_prompt=raw_sp,
        runtime_system_prompt=runtime_compiled_prompt,
        runtime_system_prompt_no_file_tools=runtime_compiled_prompt_no_file_tools,
        system_prompt=compiled_prompt,
        compiled=compile_fully,
        on_success=on_success,
        on_failure=on_failure,
    )


def resource_to_node(resource: AgentResource, project_root: Path) -> AgentNode:
    """Convert a serialised ``AgentResource`` back to a runtime ``AgentNode``.

    This bridge lets manifest-driven code reuse existing config factory
    machinery that expects ``AgentNode`` objects.
    """
    source_path = (project_root / resource.source_path).resolve()

    activates_entries: list[ActivatesEntry] = [
        ActivatesEntry(
            name=dep.name,
            model_id_override=dep.model_id_override,
            temperature_override=dep.temperature_override,
            recursion_limit_override=dep.recursion_limit_override,
            depth_override=dep.depth_override,
            mode_override=dep.mode_override,
        )
        for dep in resource.activates
    ]

    raw_sp = resource.raw_system_prompt or ""
    system_prompt = resource.runtime_system_prompt or resource.system_prompt
    if not system_prompt and resource.loom_remote is not None:
        # Remote agents carry no local prompt (execution is over HTTP); give the
        # runtime node a non-empty placeholder so AgentNode validation passes.
        system_prompt = _REMOTE_STUB_PROMPT.format(name=resource.name)
    if not system_prompt and source_path.suffix == ".py":
        from abt.infra.module_loader import load_module_from_path
        from abt.runtime.agent_definitions import extract_agents_from_module

        module = load_module_from_path(source_path, module_kind="agent")
        py_nodes = extract_agents_from_module(module, source_path=source_path)
        match = next((n for n in py_nodes if n.name == resource.name), None)
        system_prompt = match.system_prompt if match else ""

    node = AgentNode(
        **resource.model_dump_agent_spec_core(),
        system_prompt=system_prompt,
        raw_system_prompt=raw_sp,
        agent_dir=source_path.parent,
        source_path=source_path,
        activates=activates_entries or None,
        few_shots=None,
        on_success=list(resource.on_success),
        on_failure=list(resource.on_failure),
    )
    # Preserve loom provenance on the runtime node (origin is resource-only, not part
    # of AgentSpecCore) so the delegation builder can treat loom deps as capability
    # edges — always wired regardless of the consumer's isolation depth.
    node._loom_origin = resource.origin
    return node


def run_agent_resources_phase(
    request: CompileRequest,
    discovery: DiscoveryPhaseResult,
    selective: SelectivePhaseResult,
    template_vars: TemplateVarsPhaseResult,
    context_phase: ContextPhaseResult,
) -> AgentResourcesPhaseResult:
    """Compile per-agent system prompts and few-shots (selective embedding when ``-s``)."""
    from abt.context.namespace import resolve_context_mode

    root = request.project_root.absolute()
    _validate_project_middleware(root, discovery.project_config)
    context_file_index = context_phase.context_file_index
    effective_context_mode = resolve_context_mode(discovery.project_config.context_mode)

    agent_resources = {
        name: _node_to_resource(
            node,
            project_name=discovery.project_name,
            project_root=root,
            few_shots_dir=discovery.project_ctx.few_shots_dir,
            context_cache=context_phase.context_cache,
            context_file_index=context_file_index,
            var_callable=template_vars.var_callable,
            providers_dir=discovery.project_ctx.providers_dir,
            compile_fully=(selective.selective_consumers is None or name in selective.agents_to_compile_fully),
            handler_registry=discovery.handler_registry,
            context_mode=effective_context_mode,
            checkpoint_execute_ctx=request.checkpoint_execute_ctx,
        )
        for name, node in discovery.nodes.items()
    }
    return AgentResourcesPhaseResult(
        agent_resources=agent_resources,
        context_file_index=context_file_index,
    )


def _validate_project_middleware(project_root: Path, cfg: ProjectConfig) -> None:
    """Validate project-level middleware names and config at compile time."""
    from abt.exceptions import CompilationError
    from abt.middleware.registry import all_middleware_names

    if cfg.middleware is None:
        return

    providers_dir = project_root / "middlewares"
    available_names = all_middleware_names(providers_dir=providers_dir)
    for i, entry in enumerate(cfg.middleware):
        if not isinstance(entry, dict) or len(entry) != 1:
            continue
        name = next(iter(entry))
        config = entry[name] or {}
        if isinstance(config, dict) and config.get("enabled") is False:
            continue
        if name not in available_names:
            available = ", ".join(sorted(available_names))
            raise CompilationError(
                f"abt.yaml config.middleware[{i}]: unknown middleware '{name}'. Available: {available}.",
                code="E_UNKNOWN_MIDDLEWARE",
            )
        _check_middleware_config(name, config, providers_dir, where=f"abt.yaml config.middleware[{i}]")
