"""Agent config scanner: parse ``agents/**/*.md`` into ``AgentConfig`` factories."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from abt.infra.io.workspace import get_agent_run_dir
from abt.log import get_logger
from abt.runtime.agent_build.builder import build_agent_config_from_node, default_tools_registry
from abt.runtime.base import get_package_root, get_project_root
from abt.runtime.tool_registry import ManifestToolRegistry
from abt.runtime_context import project_config_scope

if TYPE_CHECKING:
    from abt.project import ProjectConfig

# Type aliases used by the registry (PEP 695).
type ConfigFactory = Callable[..., Awaitable[object]]
type FactoryMap = dict[str, ConfigFactory]

logger = get_logger(__name__)


def _make_config_factory(
    name: str,
    node: object,
    nodes: dict,
    *,
    few_shots_dir: Path,
    project_root: Path,
    runtime_no_file_tools_prompt_by_name: dict[str, str],
    project_config: ProjectConfig,
    new_tools_registry: Callable[[], ManifestToolRegistry],
    pre_loaded_few_shots_by_name: dict[str, list[str]] | None = None,
) -> ConfigFactory:
    """Return async factory ``(run_results_dir) -> AgentConfig``.

    The build runs with the manifest's *project_config* bound: every config read in the build
    (middleware, recursion limits, confirmation, nested subagents) sees the compiled config.
    """

    from abt.contracts.workspace import resolve_agent_workspace_dir

    package_root = get_package_root()
    workspace_base = resolve_agent_workspace_dir(project_root=project_root)
    # ``.absolute()`` (not ``.resolve()``): this factory is built once and its closure captures
    # `default_run_results_dir` for reuse on every subsequent call across the dispatch's lifetime
    # — resolving here would pin `/.remote/...` skill paths to the worktree live at
    # registration time, ENOENT-ing after a later git-sync rotation.
    default_run_results_dir = (workspace_base / "target" / "run_results").absolute()
    tools_registry = new_tools_registry()

    async def factory(run_results_dir: Path | None = None):
        resolved_run_results_dir = run_results_dir or get_agent_run_dir()
        with project_config_scope(project_config):
            return await build_agent_config_from_node(
                name,
                node,
                nodes,
                tools_registry=tools_registry,
                run_results_dir=resolved_run_results_dir,
                few_shots_dir=few_shots_dir,
                pre_loaded_few_shots_by_name=pre_loaded_few_shots_by_name,
                package_root=package_root,
                abt_project_root=project_root,
                default_run_results_dir=default_run_results_dir,
                runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
            )

    return factory


def _make_not_compiled_factory(name: str) -> ConfigFactory:
    """Return a factory that refuses: the agent is in the manifest but not runnable.

    Two distinct causes land here: a selective compile (``abt compile -s x``) left this
    agent's prompts unrendered, or the manifest came from elsewhere (e.g. a published
    project with ``strip_prompts: true``) and simply has no usable prompt for it.
    Executing either would run raw, un-templated (or empty) text, so refuse with a clear
    code instead.
    """
    from abt.exceptions import AbtError

    async def factory(run_results_dir: Path | None = None) -> object:
        raise AbtError(
            f"Agent {name!r} is in the manifest but has no usable prompt — it was either left "
            "unrendered by a selective (`-s`) compile, or the manifest was published/stripped "
            "without its prompts.",
            code="E_AGENT_NOT_COMPILED",
            hint=(
                "Run `abt compile` with no `-s` to compile the whole project, or obtain a "
                "manifest that includes this agent's rendered prompt."
            ),
            exit_code=1,
        )

    return factory


def scan_agent_configs_from_manifest(
    manifest: object,
    *,
    project_root: Path | None = None,
) -> FactoryMap:
    """Build config factories from a compiled ``WritableManifest``."""
    from abt.artifacts import WritableManifest, resource_to_node
    from abt.runtime.agent_node import AgentNode

    if not isinstance(manifest, WritableManifest):
        raise TypeError(f"Expected WritableManifest, got {type(manifest).__name__}")

    root = project_root or get_project_root()
    from abt.project import ProjectContext, active_project_context

    active = active_project_context()
    project_ctx = (
        active
        if active is not None and active.project_root == Path(root).absolute()
        else ProjectContext.from_root(Path(root))
    )
    few_shots_base_dir = project_ctx.few_shots_dir

    nodes: dict[str, AgentNode] = {}
    pre_loaded_few_shots: dict[str, list[str]] = {}
    runtime_no_file_tools_prompt_by_name: dict[str, str] = {}
    not_compiled: list[str] = []
    for name, resource in manifest.agents.items():
        if not resource.is_runnable:
            # Keep it out of `nodes`: it has no usable prompt, and every agent an in-scope
            # agent can activate is itself in scope (the `-s` closure walks delegation
            # edges), so no runnable agent loses a delegation target here.
            not_compiled.append(name)
            continue
        nodes[name] = resource_to_node(resource, root)
        if resource.few_shots:
            pre_loaded_few_shots[name] = resource.few_shots
        runtime_no_file_tools_prompt_by_name[name] = (
            resource.runtime_system_prompt_no_file_tools or resource.runtime_system_prompt
        )

    def new_tools_registry() -> ManifestToolRegistry:
        # One per agent, as before: tool instances are not shared between agents.
        return default_tools_registry(
            manifest.tools, manifest.tool_import_errors, tools_dir=project_ctx.tools_dir, project_root=root
        )

    factories: FactoryMap = {}
    for name, node in nodes.items():
        factories[name] = _make_config_factory(
            name,
            node,
            nodes,
            few_shots_dir=few_shots_base_dir,
            project_root=root,
            runtime_no_file_tools_prompt_by_name=runtime_no_file_tools_prompt_by_name,
            project_config=manifest.project_config,
            new_tools_registry=new_tools_registry,
            pre_loaded_few_shots_by_name=pre_loaded_few_shots,
        )
    for name in not_compiled:
        factories[name] = _make_not_compiled_factory(name)
    if not_compiled:
        logger.info(
            "[CONFIG] %d agent(s) present but not compiled (selective compile): %s",
            len(not_compiled),
            ", ".join(sorted(not_compiled)),
        )
    logger.info("[CONFIG] Scanned manifest and registered %d agent factories", len(factories))
    return factories
