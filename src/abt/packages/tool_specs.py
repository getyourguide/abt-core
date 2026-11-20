"""Tool spec classification — package vs MCP vs plain Python (single grammar entry)."""

from __future__ import annotations

from pathlib import Path


def classify_tool_specs(
    tool_specs: list[str],
    *,
    package_shorthands: frozenset[str],
) -> tuple[list[str], list[str], list[str]]:
    """Split specs into ``(python_tools, package_specs, mcp_specs)``.

    Both package and MCP specs use ``source__tool_name`` (double-underscore).
    The prefix is matched against ``package_shorthands`` to route to packages;
    anything else with ``__`` is an MCP spec. Bare names (no ``__``) are py/built-in.
    """
    py_tools: list[str] = []
    package_specs: list[str] = []
    mcp_specs: list[str] = []
    for spec in tool_specs:
        if "__" in spec:
            source = spec.split("__", 1)[0].strip()
            if source in package_shorthands:
                package_specs.append(spec)
            else:
                mcp_specs.append(spec)
        else:
            py_tools.append(spec)
    return py_tools, package_specs, mcp_specs


def package_shorthands_for_project(project_root: Path | str) -> frozenset[str]:
    from abt.packages.catalog import load_project_package_catalogs

    catalogs = load_project_package_catalogs(Path(project_root).resolve())
    return frozenset(catalogs.keys())


def split_tool_specs(
    tool_specs: list[str],
    *,
    project_root: Path | str,
) -> tuple[list[str], list[str]]:
    """Split tool specs into ``(python_tools, other_specs)``.

    Package specs are expanded into *python_tools* upstream by
    :class:`~abt.runtime.tooling_resolver.ToolingResolver`; this helper returns them in the
    second tuple element together with MCP specs.
    """
    shorthands = package_shorthands_for_project(project_root)
    py_tools, package_specs, mcp_specs = classify_tool_specs(
        tool_specs,
        package_shorthands=shorthands,
    )
    return py_tools, package_specs + mcp_specs


__all__ = [
    "classify_tool_specs",
    "package_shorthands_for_project",
    "split_tool_specs",
]
