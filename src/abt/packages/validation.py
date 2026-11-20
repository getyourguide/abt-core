"""Compile-time validation for package tool specs."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from abt.packages.errors import InvalidPackageToolSpec, PackageWriteViolation
from abt.packages.expander import bare_package_tool_spec_error, build_package_expander
from abt.packages.spec import check_requires_abt_core, installed_abt_core_version


def validate_agent_package_tool_specs(
    project_root: Path | str,
    agents: Mapping[str, Any],
    *,
    packages: Mapping[str, Any] | None,
) -> None:
    """Fail compile on invalid specs, blocked writes, bare package tool names, or abt-core version skew."""
    root = Path(project_root).resolve()
    expander = build_package_expander(root, packages)
    invalid_violations: list[tuple[str, list[str]]] = []
    write_violations: list[tuple[str, list[str]]] = []
    checked_ids: set[str] = set()
    installed = installed_abt_core_version()
    for name, node in agents.items():
        tools = getattr(node, "tools", None) or []
        package_specs = [s for s in tools if isinstance(s, str) and "__" in s]
        bare_specs = [s for s in tools if isinstance(s, str) and "__" not in s]
        if not package_specs and not bare_specs:
            continue
        for shorthand in {s.split("__", 1)[0] for s in package_specs}:
            catalog = expander.catalogs.get(shorthand)
            if catalog is None or catalog.package_id in checked_ids:
                continue
            checked_ids.add(catalog.package_id)
            check_requires_abt_core(catalog.requires_abt_core, label=catalog.package_id, installed_version=installed)
        if package_specs:
            expanded = expander.expand_specs(package_specs)
            if expanded.invalid_specs:
                invalid_violations.append((name, expanded.invalid_specs))
            if expanded.blocked_write_specs:
                write_violations.append((name, expanded.blocked_write_specs))
        for raw in bare_specs:
            error = bare_package_tool_spec_error(raw, expander.catalogs)
            if error is not None:
                invalid_violations.append((name, [error]))
    if invalid_violations:
        if len(invalid_violations) == 1:
            agent_name, invalid = invalid_violations[0]
            raise InvalidPackageToolSpec(agent_name=agent_name, invalid_specs=invalid)
        details = "; ".join(f"{name}: {', '.join(specs)}" for name, specs in invalid_violations)
        raise InvalidPackageToolSpec(agent_name="(multiple agents)", invalid_specs=[details])
    if not write_violations:
        return
    if len(write_violations) == 1:
        agent_name, blocked = write_violations[0]
        raise PackageWriteViolation(agent_name=agent_name, blocked_specs=blocked)
    details = "; ".join(f"{name}: {', '.join(blocked)}" for name, blocked in write_violations)
    raise PackageWriteViolation(
        agent_name="(multiple agents)",
        blocked_specs=[details],
    )


__all__ = ["validate_agent_package_tool_specs"]
