"""Run-results / workspace propagation into Deep Agents composite backends."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from deepagents.backends.filesystem import FilesystemBackend

from abt.packages.workspace_routes import WorkspaceRoute
from abt.runtime import AgentConfig, create_agent_from_config
from abt.runtime.agent_backend import _BUILTIN_ROUTE_PREFIXES, skill_source_routes
from abt.runtime.agent_backend import build_agent_backend as _runtime_backend
from abt.skills.backend import SkillFilteringCompositeBackend


def _fake_package_layout(tmp_path: Path) -> tuple[Path, Path]:
    """Minimal tree so :func:`_runtime_backend` can build routes."""
    package_root = tmp_path / "package"
    package_root.mkdir()
    (package_root / ".agents").mkdir()
    external = tmp_path / "external"
    external.mkdir()
    return package_root, external


@pytest.mark.parametrize(
    "run_results_relative",
    [
        Path("workspace_base") / "target" / "run_results",
        Path("custom") / "nonstandard" / "run_output",
    ],
    ids=["standard_target_layout", "nonstandard_path"],
)
def test_backend_workspace_route_root_matches_run_results_dir(
    tmp_path: Path,
    run_results_relative: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``/workspace/`` must map to the given ``run_results_dir`` (resolved), not a default."""
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)
    package_root, external = _fake_package_layout(tmp_path)
    run_results_dir = (tmp_path / run_results_relative).resolve()
    run_results_dir.mkdir(parents=True)

    with patch("abt.runtime.agent_backend.get_package_root", return_value=package_root):
        with patch("abt.runtime.agent_backend.get_external_dir", return_value=external):
            composite = _runtime_backend(run_results_dir=run_results_dir)

    ws = composite.routes["/workspace/"]
    assert isinstance(ws, FilesystemBackend)
    assert ws.cwd == run_results_dir


def test_create_deep_agent_receives_workspace_rooted_at_custom_run_results(tmp_path: Path) -> None:
    """Factory must pass a composite whose ``/workspace/`` backend uses the explicit run-results path."""
    package_root, external = _fake_package_layout(tmp_path)
    custom_rr = (tmp_path / "my_workspace" / "target" / "run_results").resolve()
    custom_rr.mkdir(parents=True)
    expected_context = (tmp_path / "my_workspace" / "target" / "context").resolve()

    cfg = AgentConfig(
        name="deep",
        system_prompt="prompt",
        tools=["t1"],
        subagents=[{"name": "child"}],
        skills=[],
        skill_allowlist={"/.agents/skills": frozenset({"a"})},
    )

    with patch("abt.runtime.agent_backend.get_package_root", return_value=package_root):
        with patch("abt.runtime.agent_backend.get_external_dir", return_value=external):
            with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
                with patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()) as mock_deep:
                    with patch("abt.runtime.agent_factory.lc_create_agent"):
                        create_agent_from_config(cfg, run_results_dir=custom_rr, checkpointer=MagicMock())

    backend = mock_deep.call_args.kwargs["backend"]
    assert isinstance(backend, SkillFilteringCompositeBackend)
    # Keys are normalised, so a hand-built config without the trailing slash still filters.
    assert backend.skill_allowmap == {"/.agents/skills/": frozenset({"a"})}
    ws = backend.routes["/workspace/"]
    ctx = backend.routes["/workspace/context/"]
    assert isinstance(ws, FilesystemBackend)
    assert isinstance(ctx, FilesystemBackend)
    assert ws.cwd == custom_rr
    assert ctx.cwd == expected_context


def test_skill_source_routes_mount_only_unserved_existing_roots(tmp_path: Path) -> None:
    """``paths.skills``/package roots get a read-only mount; already-routed ones don't."""
    for rel in ("team_skills/a", "team_skills/nested/b", ".abt_packages/pkg/skills/c", ".agents/skills/d"):
        (tmp_path / rel).mkdir(parents=True)
    repos = WorkspaceRoute(virtual_prefix="/workspace/repos/", disk_path=tmp_path / "repos")
    with patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path):
        routes = skill_source_routes(
            [
                "/.agents/skills/",
                "/external/x/skills/",
                "/team_skills/",
                "/team_skills/nested/",
                "/.packages/pkg/skills/",
                "/missing/",
                "/repos-like/",
            ],
            run_results_dir=tmp_path / "rr",
            extra_routes=[repos],
        )
    assert [(r.virtual_prefix, r.disk_path, r.read_only) for r in routes] == [
        ("/team_skills/", tmp_path / "team_skills", True),
        ("/.packages/pkg/skills/", tmp_path / ".abt_packages" / "pkg" / "skills", True),
    ]


def test_supervisor_mounts_custom_skill_root_read_only(tmp_path: Path) -> None:
    package_root, external = _fake_package_layout(tmp_path)
    (package_root / "team_skills" / "a").mkdir(parents=True)
    rr = tmp_path / "ws" / "target" / "run_results"
    rr.mkdir(parents=True)
    cfg = AgentConfig(name="deep", system_prompt="p", subagents=[{"name": "child"}], skills=["/team_skills/"])

    with patch("abt.runtime.agent_backend.get_package_root", return_value=package_root):
        with patch("abt.runtime.agent_backend.get_external_dir", return_value=external):
            with patch("abt.runtime.agent_factory.get_model", return_value="MODEL"):
                with patch("abt.runtime.agent_factory.create_deep_agent", return_value=MagicMock()) as mock_deep:
                    create_agent_from_config(cfg, run_results_dir=rr, checkpointer=MagicMock())

    kwargs = mock_deep.call_args.kwargs
    team = kwargs["backend"].routes["/team_skills/"]
    assert isinstance(team, FilesystemBackend)
    assert team.cwd == (package_root / "team_skills").absolute()
    assert kwargs["skills"] == ["/team_skills/"]
    denied = {g for rule in kwargs["permissions"] if rule.mode == "deny" for g in rule.paths}
    assert "/team_skills/**" in denied


def test_builtin_route_prefixes_match_the_backend(tmp_path: Path) -> None:
    """``skill_source_routes`` skips these as already served; they must not drift from the route table."""
    package_root, external = _fake_package_layout(tmp_path)
    rr = tmp_path / "ws" / "target" / "run_results"
    rr.mkdir(parents=True)
    with patch("abt.runtime.agent_backend.get_package_root", return_value=package_root):
        with patch("abt.runtime.agent_backend.get_external_dir", return_value=external):
            backend = _runtime_backend(rr)
    assert set(_BUILTIN_ROUTE_PREFIXES) <= set(backend.routes)


def test_skill_mount_follows_git_sync_rotation(tmp_path: Path) -> None:
    """The route keeps the logical (symlinked) root, so the next run's backend serves the new worktree."""
    for wt, name in (("wt_a", "old"), ("wt_b", "new")):
        (tmp_path / wt / "team_skills" / name).mkdir(parents=True)
        (tmp_path / wt / ".agents").mkdir()
    link = tmp_path / "repo"
    link.symlink_to(tmp_path / "wt_a", target_is_directory=True)
    rr = tmp_path / "ws" / "target" / "run_results"
    rr.mkdir(parents=True)

    def skill_dirs() -> set[str]:
        with patch("abt.runtime.agent_backend.get_package_root", return_value=link):
            with patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "ext"):
                routes = skill_source_routes(["/team_skills/"], run_results_dir=rr)
                assert routes[0].disk_path == link / "team_skills"
                backend = _runtime_backend(rr, extra_routes=routes)
        return {e["path"] for e in backend.ls("/team_skills/").entries or []}

    assert skill_dirs() == {"/team_skills/old/"}
    link.unlink()
    link.symlink_to(tmp_path / "wt_b", target_is_directory=True)
    import shutil

    shutil.rmtree(tmp_path / "wt_a")
    assert skill_dirs() == {"/team_skills/new/"}
