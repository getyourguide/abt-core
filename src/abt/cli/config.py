"""``abt config`` — resolved configuration introspection."""

from __future__ import annotations

import rich_click as click

from abt.artifacts.discovery import AgentDiscovery
from abt.cli._options import common_project_options
from abt.cli._ui import plain
from abt.commands.config_show import (
    format_guardrail_lines,
    format_middleware_lines,
    resolve_effective_config_lines,
    resolve_guardrail_lines,
    resolve_middleware_lines,
)
from abt.exceptions import AbtError, CompilationError
from abt.packages.tooling_docs import format_package_tooling_lines, resolve_agent_package_tooling_lines
from abt.project import ProjectContext
from abt.project_root import require_project_root


@click.group("config", help="Inspect resolved project configuration (guardrails, precedence).")
def _config_group() -> None:
    pass


@_config_group.command(
    "show",
    help="Print resolved guardrails for an agent (dbt-style `config show`).",
)
@click.option(
    "--agent",
    "agent_name",
    required=True,
    help="Agent name (`name:` in agents/*.md).",
)
@click.option(
    "--middleware",
    "show_middleware",
    is_flag=True,
    default=False,
    help="Show the resolved middleware stack with source annotations.",
)
@common_project_options
def _config_show_cmd(
    agent_name: str,
    show_middleware: bool,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
) -> None:
    del workspace  # compile-only; no run workspace needed
    root = require_project_root(project_root)
    from abt.project import ProjectConfig
    from abt.runtime_context import active_project_config_or_none, safe_activate_project

    pd = None
    if profiles_dir:
        from pathlib import Path

        pd = Path(profiles_dir).resolve()
    # Introspection never calls a model or tool, so no credential namespace is required: an unset env_var()
    # for a provider must not fail `abt config show`.
    safe_activate_project(
        root, profiles_dir=pd, target=target, publish_profile_env=False, required_namespaces=frozenset()
    )

    agent = agent_name.strip()

    if show_middleware:
        try:
            mw_lines = resolve_middleware_lines(
                agent_name=agent,
                project_root=root,
            )
        except AbtError:
            raise
        except (ValueError, RuntimeError) as exc:
            raise CompilationError(str(exc), exit_code=1) from exc

        plain(format_middleware_lines(mw_lines, agent_name=agent))
        raise SystemExit(0)

    try:
        lines = resolve_guardrail_lines(
            agent_name=agent,
            project_root=root,
        )
    except AbtError:
        raise
    except (ValueError, RuntimeError) as exc:
        raise CompilationError(str(exc), exit_code=1) from exc

    ctx = ProjectContext.from_root(root)
    nodes = AgentDiscovery(agents_dir=ctx.agents_dir, base_dir=root).discover()
    package_lines = []
    if agent in nodes:
        package_lines = resolve_agent_package_tooling_lines(
            nodes[agent],
            project_root=root,
            packages=(active_project_config_or_none() or ProjectConfig.from_abt_yaml(root)).packages,
        )

    output = format_guardrail_lines(lines)
    package_text = format_package_tooling_lines(package_lines)
    if package_text:
        output = f"{output}{package_text}"
    plain(output)
    raise SystemExit(0)


@_config_group.command(
    "resolve",
    help=(
        "Print effective recursion-limit and MCP-tuning config with per-key provenance "
        "(project-wide; pass --agent to also resolve its top-level recursion limit)."
    ),
)
@click.option(
    "--agent",
    "agent_name",
    default=None,
    help="Agent name — also resolves this agent's top-level recursion limit.",
)
@common_project_options
def _config_resolve_cmd(
    agent_name: str | None,
    project_root: str,
    target: str | None,
    profiles_dir: str | None,
    workspace: str | None,
) -> None:
    del workspace  # compile-only; no run workspace needed
    root = require_project_root(project_root)
    from abt.runtime_context import safe_activate_project

    pd = None
    if profiles_dir:
        from pathlib import Path

        pd = Path(profiles_dir).resolve()
    # As in `abt config show`: introspection requires no credential namespace.
    safe_activate_project(
        root, profiles_dir=pd, target=target, publish_profile_env=False, required_namespaces=frozenset()
    )

    try:
        lines = resolve_effective_config_lines(
            project_root=root,
            agent_name=agent_name,
        )
    except AbtError:
        raise
    except (ValueError, RuntimeError) as exc:
        raise CompilationError(str(exc), exit_code=1) from exc

    plain(format_guardrail_lines(lines))
    raise SystemExit(0)
