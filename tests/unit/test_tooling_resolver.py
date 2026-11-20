"""Unit tests for :class:`~abt.runtime.tooling_resolver.ToolingResolver` (TDD for builder dedup)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from abt.runtime.agent_node import AgentNode
from abt.runtime.tool_registry import ToolLoadFailure, ToolModuleLoadError, ToolRegistry
from abt.runtime.tooling_resolver import FEW_SHOTS_LOAD_FROM_DISK, AgentTooling, ToolingResolver


def _minimal_node(**kwargs: object) -> AgentNode:
    base = {
        "name": "n1",
        "description": "d",
        "system_prompt": "sys",
        "agent_dir": Path("/tmp"),
        "source_path": Path("/tmp/a.md"),
    }
    base.update(kwargs)
    return AgentNode.model_validate(base)


@pytest.mark.asyncio
async def test_resolve_skills_none_returns_empty(tmp_path: Path) -> None:
    sources, allow = ToolingResolver.resolve_skills(
        None,
        "a",
        package_root=tmp_path,
        skill_run_results_dir=tmp_path / "ws",
    )
    assert sources == []
    assert allow is None


def test_resolve_skills_non_list_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be a list of strings"):
        ToolingResolver.resolve_skills(
            "not-a-list",  # type: ignore[arg-type]
            "bad",
            package_root=tmp_path,
            skill_run_results_dir=tmp_path / "ws",
        )


@pytest.mark.asyncio
async def test_aload_tools_skips_unknown_python_tools(tmp_path: Path) -> None:
    ok_tool = object()
    resolver = ToolingResolver(
        tools_registry={"ok": ok_tool},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
    )
    tools = await resolver.aload_tools(
        ["ok", "missing"],
        agent_name="agent",
        role="agent",
        run_results_dir=tmp_path / "rr",
    )
    assert len(tools) == 1
    assert tools[0] is ok_tool


def _resolver_with_failures(tmp_path: Path, *failures: ToolLoadFailure) -> ToolingResolver:
    registry = ToolRegistry()
    registry["ok"] = object()
    registry.load_errors.extend(failures)
    return ToolingResolver(
        tools_registry=registry,
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
    )


_BROKEN = ToolLoadFailure(
    message="Failed to import tool module 'tools/broken.py'. Original error: boom",
    tool_names=frozenset({"broken_tool"}),
)


@pytest.mark.asyncio
async def test_aload_tools_missing_tool_reports_module_import_failure(tmp_path: Path) -> None:
    resolver = _resolver_with_failures(tmp_path, _BROKEN)
    # An agent that only lists loaded tools is unaffected by the broken module.
    assert len(await resolver.aload_tools(["ok"], agent_name="healthy", run_results_dir=tmp_path / "rr")) == 1
    with pytest.raises(ToolModuleLoadError, match=r"(?s)'broken_tool'.*tools/broken\.py.*boom"):
        await resolver.aload_tools(["broken_tool"], agent_name="bad", run_results_dir=tmp_path / "rr")


@pytest.mark.asyncio
async def test_aload_tools_typo_unrelated_to_broken_module_is_still_skipped(tmp_path: Path) -> None:
    resolver = _resolver_with_failures(tmp_path, _BROKEN)
    tools = await resolver.aload_tools(["ok", "typo_tool"], agent_name="a", run_results_dir=tmp_path / "rr")
    assert len(tools) == 1


@pytest.mark.asyncio
async def test_aload_tools_failure_with_unknown_tool_names_explains_any_missing_tool(tmp_path: Path) -> None:
    unparsable = ToolLoadFailure(message="SyntaxError in tools/x.py", tool_names=frozenset())
    resolver = _resolver_with_failures(tmp_path, unparsable)
    with pytest.raises(ToolModuleLoadError, match="SyntaxError in tools/x.py"):
        await resolver.aload_tools(["whatever"], agent_name="a", run_results_dir=tmp_path / "rr")


@pytest.mark.asyncio
async def test_aload_tools_error_lists_only_the_failures_that_match(tmp_path: Path) -> None:
    other = ToolLoadFailure(message="other module failed", tool_names=frozenset({"other_tool"}))
    resolver = _resolver_with_failures(tmp_path, _BROKEN, other)
    with pytest.raises(ToolModuleLoadError) as exc:
        await resolver.aload_tools(["broken_tool"], agent_name="a", run_results_dir=tmp_path / "rr")
    assert "boom" in str(exc.value)
    assert "other module failed" not in str(exc.value)


@pytest.mark.asyncio
async def test_aload_tools_merges_mcp_tools(tmp_path: Path) -> None:
    mcp = MagicMock()
    mcp.aload_tools = AsyncMock(return_value=[object(), object()])
    resolver = ToolingResolver(
        tools_registry={},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
        get_mcp_registry=lambda: mcp,
    )
    rr = tmp_path / "rr"
    tools = await resolver.aload_tools(
        ["mcp__echo__ping"],
        agent_name="agent",
        run_results_dir=rr,
    )
    assert len(tools) == 2
    mcp.aload_tools.assert_awaited_once_with(["mcp__echo__ping"])


@pytest.mark.asyncio
async def test_aload_tools_raises_on_blocked_write_specs(tmp_path: Path) -> None:
    from abt.packages.errors import PackageWriteViolation

    git_root = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools"
    pkg_install = tmp_path / ".abt_packages" / "abt-git-tools"
    pkg_install.parent.mkdir(parents=True, exist_ok=True)
    pkg_install.symlink_to(git_root, target_is_directory=True)
    (tmp_path / "abt.yaml").write_text(
        "config:\n  packages:\n    abt-git-tools:\n      allow_writes: false\n",
        encoding="utf-8",
    )
    resolver = ToolingResolver(
        tools_registry={},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
        get_mcp_registry=lambda: MagicMock(source_names=[], aload_tools=AsyncMock(return_value=[])),
    )
    with pytest.raises(PackageWriteViolation, match="git__git_push"):
        await resolver.aload_tools(
            ["git__git_push"],
            agent_name="blocked-agent",
            run_results_dir=tmp_path / "rr",
        )


@pytest.mark.asyncio
async def test_aload_tools_resolves_bare_local_tool_without_package_expansion(tmp_path: Path) -> None:
    git_root = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools"
    pkg_install = tmp_path / ".abt_packages" / "abt-git-tools"
    pkg_install.parent.mkdir(parents=True, exist_ok=True)
    pkg_install.symlink_to(git_root, target_is_directory=True)
    local_tool = object()
    resolver = ToolingResolver(
        tools_registry={"my_local_tool": local_tool},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
        get_mcp_registry=lambda: MagicMock(source_names=[], aload_tools=AsyncMock(return_value=[])),
    )
    loaded = await resolver.aload_tools(
        ["my_local_tool"],
        agent_name="local-agent",
        run_results_dir=tmp_path / "rr",
    )
    assert loaded == [local_tool]


@pytest.mark.asyncio
async def test_resolve_uses_preloaded_few_shots_when_passed(tmp_path: Path) -> None:
    resolver = ToolingResolver(
        tools_registry={},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=tmp_path / "few",
        get_mcp_registry=lambda: MagicMock(aload_tools=AsyncMock(return_value=[])),
    )
    node = _minimal_node(few_shots=["missing.yaml"])
    out = await resolver.resolve(
        node,
        agent_label="x",
        skill_run_results_dir=tmp_path / "ws",
        run_results_dir=tmp_path / "rr",
        few_shot_bodies=[],
    )
    assert isinstance(out, AgentTooling)
    assert out.few_shots == []


@pytest.mark.asyncio
async def test_resolve_loads_few_shots_from_disk_when_sentinel(tmp_path: Path) -> None:
    few_dir = tmp_path / "few_shots"
    few_dir.mkdir()
    (few_dir / "t.yaml").write_text(
        "- human: hello\n",
        encoding="utf-8",
    )
    resolver = ToolingResolver(
        tools_registry={},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=few_dir,
        get_mcp_registry=lambda: MagicMock(aload_tools=AsyncMock(return_value=[])),
    )
    node = _minimal_node(few_shots=["t.yaml"])
    out = await resolver.resolve(
        node,
        agent_label="x",
        skill_run_results_dir=tmp_path / "ws",
        run_results_dir=tmp_path / "rr",
        few_shot_bodies=FEW_SHOTS_LOAD_FROM_DISK,
    )
    assert len(out.few_shots) >= 1


def test_few_shots_load_from_disk_sentinel_is_distinct() -> None:
    assert FEW_SHOTS_LOAD_FROM_DISK is not None
    assert FEW_SHOTS_LOAD_FROM_DISK != []


@pytest.mark.asyncio
async def test_load_few_shot_bodies_skips_path_outside_few_shots_dir(tmp_path: Path) -> None:
    few_dir = tmp_path / "few_shots"
    few_dir.mkdir()
    outside = tmp_path / "secret.yaml"
    outside.write_text("- human: leaked\n", encoding="utf-8")
    resolver = ToolingResolver(
        tools_registry={},
        package_root=tmp_path,
        project_root=tmp_path,
        few_shots_dir=few_dir,
    )
    node = _minimal_node(few_shots=["../secret.yaml"])
    bodies = resolver.load_few_shot_bodies_from_disk(node)
    assert bodies is None


@pytest.mark.asyncio
async def test_aload_tools_finds_packages_under_project_root_not_package_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: package tools live under ``<project_root>/.abt_packages`` even when the skills
    ``package_root`` resolves elsewhere (projects without ``.agents/``/``external/``)."""
    from langchain_core.tools import tool

    monkeypatch.delenv("ABT_PACKAGES_DIR", raising=False)

    git_root = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools"
    project_root = tmp_path / "project"
    pkg_install = project_root / ".abt_packages" / "abt-git-tools"
    pkg_install.parent.mkdir(parents=True, exist_ok=True)
    pkg_install.symlink_to(git_root, target_is_directory=True)
    (project_root / "abt.yaml").write_text("config: {}\n", encoding="utf-8")
    unrelated_package_root = tmp_path / "elsewhere"
    unrelated_package_root.mkdir()

    @tool
    def git_log(repo: str) -> str:
        """Fake tool."""
        return repo

    mcp = MagicMock(source_names=[], aload_tools=AsyncMock(return_value=[]))
    resolver = ToolingResolver(
        tools_registry={"git_log": git_log},
        package_root=unrelated_package_root,
        project_root=project_root,
        few_shots_dir=tmp_path / "few",
        get_mcp_registry=lambda: mcp,
    )
    out = await resolver.aload_tools(["git__git_log"], agent_name="a", run_results_dir=tmp_path / "rr")
    assert [t.name for t in out] == ["git_log"]
    mcp.aload_tools.assert_not_called()


def _manifest_resolver(tmp_path: Path) -> ToolingResolver:
    from abt.contracts.tools import ToolIsolation, ToolResource
    from abt.runtime.tool_registry import ManifestToolRegistry

    resources = {
        "plain": ToolResource(name="plain", description="d", args_schema={}, origin="project", file="plain.py"),
        "heavy": ToolResource(
            name="heavy",
            description="d",
            args_schema={},
            origin="project",
            file="heavy.py",
            isolation=ToolIsolation(requires=("humanize>=4",)),
        ),
    }
    registry = ManifestToolRegistry(resources, [], tools_dir=tmp_path / "tools", packages_dir=tmp_path / "pk")
    registry["plain"] = object()  # already loaded, so no module import is needed
    return ToolingResolver(
        tools_registry=registry, package_root=tmp_path, project_root=tmp_path, few_shots_dir=tmp_path / "few"
    )


@pytest.mark.asyncio
async def test_an_agent_with_an_isolated_tool_needs_uv_before_any_tool_module_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from abt.packages import tool_executors
    from abt.packages.errors import IsolatedToolError

    monkeypatch.setattr(tool_executors.shutil, "which", lambda name: None)
    resolver = _manifest_resolver(tmp_path)
    with pytest.raises(IsolatedToolError, match="need `uv` on PATH"):
        await resolver.aload_tools(["plain", "heavy"], agent_name="a", run_results_dir=tmp_path / "rr")
    # An agent that lists no isolated tool does not need uv.
    assert len(await resolver.aload_tools(["plain"], agent_name="b", run_results_dir=tmp_path / "rr")) == 1
