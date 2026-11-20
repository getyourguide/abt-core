"""Unit tests for ``abt config resolve`` (per-key effective-config provenance)."""

from __future__ import annotations

from pathlib import Path


def _write_minimal_project(tmp_path: Path, *, recursion_limit: int | None = None) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\ndescription: d\n---\n\nYou are a.",
        encoding="utf-8",
    )
    if recursion_limit is not None:
        (tmp_path / "abt.yaml").write_text(
            f"config:\n  recursion_limit: {recursion_limit}\n",
            encoding="utf-8",
        )


def test_resolve_effective_config_lines_project_wide_reports_default_without_abt_yaml(
    tmp_path: Path,
) -> None:
    from abt.commands.config_show import resolve_effective_config_lines

    _write_minimal_project(tmp_path)
    lines = resolve_effective_config_lines(project_root=tmp_path)

    by_key = {line.key: line for line in lines}
    assert "recursion_limit.graph" in by_key
    assert by_key["recursion_limit.graph"].source == "default"
    assert "recursion_limit.subagent_default" in by_key
    assert "mcp.min_offload_chars" in by_key
    # No --agent: no top-level recursion line.
    assert "recursion_limit.top_level" not in by_key


def test_resolve_effective_config_lines_reports_abt_yaml_source(tmp_path: Path) -> None:
    from abt.commands.config_show import resolve_effective_config_lines

    _write_minimal_project(tmp_path, recursion_limit=77)
    lines = resolve_effective_config_lines(project_root=tmp_path)

    by_key = {line.key: line for line in lines}
    assert by_key["recursion_limit.graph"].value == 77
    assert by_key["recursion_limit.graph"].source == "abt.yaml config.recursion_limit"


def test_resolve_effective_config_lines_with_agent_adds_top_level_line(tmp_path: Path) -> None:
    from abt.commands.config_show import resolve_effective_config_lines

    _write_minimal_project(tmp_path, recursion_limit=77)
    lines = resolve_effective_config_lines(project_root=tmp_path, agent_name="a")

    by_key = {line.key: line for line in lines}
    assert by_key["recursion_limit.top_level"].value == 77
    assert by_key["recursion_limit.top_level"].source == "recursion_limit.graph"


def test_resolve_effective_config_lines_top_level_reports_agent_frontmatter(tmp_path: Path) -> None:
    from abt.commands.config_show import resolve_effective_config_lines

    _write_minimal_project(tmp_path, recursion_limit=77)
    agent = tmp_path / "agents" / "a.md"
    agent.write_text(
        agent.read_text(encoding="utf-8").replace("---\n", "---\nrecursion_limit: 33\n", 1), encoding="utf-8"
    )
    lines = resolve_effective_config_lines(project_root=tmp_path, agent_name="a")

    by_key = {line.key: line for line in lines}
    assert by_key["recursion_limit.top_level"].value == 33
    assert by_key["recursion_limit.top_level"].source == "agent frontmatter (a)"
