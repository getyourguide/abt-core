"""Canonical YAML serializers used by `abt lint`.

Single choke point so hand-edited files always converge to the same format.
"""

from __future__ import annotations

from typing import Any

import yaml


class _IndentedSafeDumper(yaml.SafeDumper):
    """Indent block sequences under mapping keys (default PyYAML leaves ``-`` flush-left)."""

    def increase_indent(self, flow: bool = False, indentless: bool = False) -> int:
        return super().increase_indent(flow, indentless=False)


def dump_agent_md(frontmatter: dict[str, Any], body: str) -> str:
    """Canonical agent .md: YAML frontmatter block + markdown body."""
    fm = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).rstrip()
    return f"---\n{fm}\n---\n\n{body.strip()}\n"


def dump_resource_yaml(data: dict[str, Any]) -> str:
    """Canonical workflow/source/exposure .yaml: indented block style, wide lines."""
    return yaml.dump(
        data,
        Dumper=_IndentedSafeDumper,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
        indent=2,
        width=4096,
    )


__all__ = ["dump_agent_md", "dump_resource_yaml"]
