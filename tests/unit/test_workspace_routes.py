"""Tests for package-declared workspace routes and agent factory wiring."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from abt.packages.workspace_routes import (
    WorkspaceRoute,
    collect_workspace_routes,
    needs_filesystem_middleware,
    resolve_filesystem_middleware,
)
from abt.runtime.agent_backend import build_agent_backend as _backend
from abt.runtime.agent_factory import _read_only_route_globs


def test_workspace_route_normalizes_virtual_prefix() -> None:
    wr = WorkspaceRoute(virtual_prefix="workspace/repos", disk_path=Path("/tmp/repos"))
    assert wr.virtual_prefix == "/workspace/repos/"


def test_needs_filesystem_middleware_false_without_routes() -> None:
    tool = SimpleNamespace(name="clone_repo")
    assert needs_filesystem_middleware([tool], []) is False


def test_needs_filesystem_middleware_true_on_promoting_tool() -> None:
    tool = SimpleNamespace(name="git_exec")
    routes = [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=Path("/tmp/repos"),
            promoting_tools=frozenset({"clone_repo", "git_exec"}),
        )
    ]
    assert needs_filesystem_middleware([tool], routes) is True


def test_needs_filesystem_middleware_false_for_unrelated_tools() -> None:
    tool = SimpleNamespace(name="other_tool")
    routes = [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=Path("/tmp/repos"),
            promoting_tools=frozenset({"clone_repo"}),
        )
    ]
    assert needs_filesystem_middleware([tool], routes) is False


def test_resolve_filesystem_middleware_leaf_default_hides_tools() -> None:
    tool = SimpleNamespace(name="clone_repo")
    routes = [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=Path("/tmp/repos"),
            promoting_tools=frozenset({"clone_repo"}),
        )
    ]
    mount, surface = resolve_filesystem_middleware(
        role="leaf_subagent",
        declared_tools=[tool],
        workspace_routes=routes,
        expose_fs_tools=None,
    )
    assert mount is True
    assert surface is False


def test_resolve_filesystem_middleware_supervisor_surfaces_tools() -> None:
    tool = SimpleNamespace(name="git_exec")
    routes = [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=Path("/tmp/repos"),
            promoting_tools=frozenset({"git_exec"}),
        )
    ]
    mount, surface = resolve_filesystem_middleware(
        role="supervisor",
        declared_tools=[tool],
        workspace_routes=routes,
        expose_fs_tools=None,
    )
    assert mount is True
    assert surface is True


def test_resolve_filesystem_middleware_frontmatter_override() -> None:
    mount, surface = resolve_filesystem_middleware(
        role="leaf_subagent",
        declared_tools=[SimpleNamespace(name="clone_repo")],
        workspace_routes=[
            WorkspaceRoute(
                virtual_prefix="/workspace/repos/",
                disk_path=Path("/tmp/repos"),
                promoting_tools=frozenset({"clone_repo"}),
            )
        ],
        expose_fs_tools=True,
    )
    assert mount is True
    assert surface is True


def test_collect_workspace_routes_from_installed_package(tmp_path: Path) -> None:
    pkg = tmp_path / ".abt_packages" / "demo-pkg"
    pkg.mkdir(parents=True)
    (pkg / "workspace_routes.py").write_text(
        "from pathlib import Path\n"
        "from abt.packages.workspace_routes import WorkspaceRoute\n"
        "def get_routes(workspace_dir):\n"
        "    return [WorkspaceRoute(virtual_prefix='/workspace/demo/', "
        "disk_path=workspace_dir / 'demo', promoting_tools=frozenset({'demo_tool'}))]\n",
        encoding="utf-8",
    )
    ws = tmp_path / "workspace"
    ws.mkdir()
    routes = collect_workspace_routes(tmp_path, ws)
    assert len(routes) == 1
    assert routes[0].virtual_prefix == "/workspace/demo/"
    assert routes[0].disk_path == ws / "demo"
    assert routes[0].promoting_tools == frozenset({"demo_tool"})


def test_read_only_route_globs_includes_package_read_only_prefix() -> None:
    routes = [
        WorkspaceRoute(
            virtual_prefix="/workspace/readonly/",
            disk_path=Path("/tmp/ro"),
            read_only=True,
        )
    ]
    globs = _read_only_route_globs(routes)
    assert "/workspace/readonly/**" in globs


def test_backend_mounts_extra_routes(tmp_path: Path) -> None:
    """A package-declared writable ``/workspace/repos/`` route must actually mount.

    Regression: a writable ``/workspace/``-prefixed extra route must not be skipped by ``build_agent_backend``.
    Otherwise a package's own browse path (e.g. ``read_file``/``ls`` under ``/workspace/repos/``) falls through
    to the catch-all ``/workspace/`` route instead of the directory the package actually wrote to.
    """
    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    repos = tmp_path / "target" / "repos"
    repos.mkdir(parents=True)
    (repos / "marker.txt").write_text("ok", encoding="utf-8")
    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)

    extra = [
        WorkspaceRoute(
            virtual_prefix="/workspace/repos/",
            disk_path=repos,
            read_only=False,
        )
    ]
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        backend = _backend(run_results_dir=run_results, extra_routes=extra)
    assert "/workspace/" in backend.routes
    assert "/workspace/repos/" in backend.routes
    assert backend.routes["/workspace/repos/"].cwd == repos.resolve()


def test_backend_extra_route_cannot_override_the_catch_all(tmp_path: Path) -> None:
    """A package declaring the exact ``/workspace/`` prefix must not shadow the catch-all."""
    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    rogue = tmp_path / "rogue"
    rogue.mkdir()
    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)

    extra = [WorkspaceRoute(virtual_prefix="/workspace/", disk_path=rogue, read_only=False)]
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        backend = _backend(run_results_dir=run_results, extra_routes=extra)
    assert backend.routes["/workspace/"].cwd == run_results.resolve()


@pytest.mark.asyncio
async def test_clone_repos_route_resolves_to_where_clone_actually_writes(tmp_path: Path) -> None:
    """End-to-end proof of the fix: a file placed at ``get_repos_root()`` (what ``clone``
    actually writes to) must be readable by the generic ``FilesystemMiddleware`` backend
    under the virtual path (``/workspace/repos/...``) that ``clone``'s own tool description
    tells the model to browse with. Uses the real ``abt-git-tools`` ``workspace_routes.py``
    (copied verbatim, not re-typed) so a regression in either file fails this test.
    """
    import shutil

    from deepagents.middleware.filesystem import FilesystemMiddleware

    from abt.infra.io.workspace import get_repos_root, workflow_run_id_var
    from abt.runtime.agent_factory import create_agent_from_config
    from abt.runtime.config import AgentConfig

    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)

    # The subagent's own per-turn run dir -- deliberately NOT the workflow-scoped repos
    # dir `clone` actually writes to, mirroring a delegated subagent (e.g. "governance")
    # invoked mid-workflow: reproduces the real divergence this bug depends on.
    run_results = tmp_path / "target" / "run_results" / "governance-turn-1"
    run_results.mkdir(parents=True)

    pkg = tmp_path / ".abt_packages" / "git-tools"
    pkg.mkdir(parents=True)
    real_workspace_routes = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools" / "workspace_routes.py"
    shutil.copy(real_workspace_routes, pkg / "workspace_routes.py")

    clone_tool = MagicMock()
    clone_tool.name = "git_clone"

    cfg = AgentConfig(
        name="governance",
        system_prompt="test",
        tools=[clone_tool],
        subagents=[],
        model_id="openai:gpt-4o-mini",
    )

    workflow_token = workflow_run_id_var.set("workflow-abc")
    try:
        with patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}):
            repos_root = get_repos_root()
        assert repos_root != run_results / "repos", "test must exercise the workflow-vs-own-run-dir divergence"
        (repos_root / "mock-repo-nu" / "pull-1005").mkdir(parents=True)
        (repos_root / "mock-repo-nu" / "pull-1005" / "diff.txt").write_text("grant ALL_PRIVILEGES", encoding="utf-8")

        with (
            patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}),
            patch("abt.runtime.agent_factory.get_model") as mock_model,
            patch("abt.runtime.agent_factory.lc_create_agent") as mock_create,
            patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
            patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
        ):
            mock_model.return_value = MagicMock()
            mock_create.return_value = MagicMock()
            create_agent_from_config(cfg, run_results_dir=run_results)

        middleware = mock_create.call_args.kwargs["middleware"]
        fs_mw = next((m for m in middleware if isinstance(m, FilesystemMiddleware)), None)
        assert fs_mw is not None, f"no FilesystemMiddleware in {middleware!r}"
        with patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}):
            result = fs_mw.backend.read("/workspace/repos/mock-repo-nu/pull-1005/diff.txt")
    finally:
        workflow_run_id_var.reset(workflow_token)

    assert result.error is None, result.error
    assert result.file_data is not None
    assert "grant ALL_PRIVILEGES" in result.file_data["content"]


@pytest.mark.asyncio
async def test_leaf_agent_with_git_tools_gets_filesystem_middleware(tmp_path: Path) -> None:
    from deepagents.middleware.filesystem import FilesystemMiddleware

    from abt.runtime.agent_factory import create_agent_from_config
    from abt.runtime.config import AgentConfig

    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    pkg = tmp_path / ".abt_packages" / "git-tools"
    pkg.mkdir(parents=True)
    (pkg / "workspace_routes.py").write_text(
        "from pathlib import Path\n"
        "from abt.packages.workspace_routes import WorkspaceRoute\n"
        "def get_routes(workspace_dir):\n"
        "    return [WorkspaceRoute(virtual_prefix='/workspace/repos/', "
        "disk_path=workspace_dir / 'target' / 'repos', "
        "promoting_tools=frozenset({'clone_repo', 'git_exec'}))]\n",
        encoding="utf-8",
    )

    clone_tool = MagicMock()
    clone_tool.name = "clone_repo"

    cfg = AgentConfig(
        name="pipeline-specialist",
        system_prompt="test",
        tools=[clone_tool],
        subagents=[],
        model_id="openai:gpt-4o-mini",
    )

    (tmp_path / ".agents").mkdir()
    (tmp_path / "external").mkdir()
    (tmp_path / "target" / "context").mkdir(parents=True)

    with (
        patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}),
        patch("abt.runtime.agent_factory.get_model") as mock_model,
        patch("abt.runtime.agent_factory.lc_create_agent") as mock_create,
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        mock_model.return_value = MagicMock()
        mock_create.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_results)

    middleware = mock_create.call_args.kwargs["middleware"]
    assert any(isinstance(m, FilesystemMiddleware) for m in middleware)


@pytest.mark.asyncio
async def test_leaf_agent_without_promoting_tools_skips_filesystem_middleware(tmp_path: Path) -> None:
    from deepagents.middleware.filesystem import FilesystemMiddleware

    from abt.runtime.agent_factory import create_agent_from_config
    from abt.runtime.config import AgentConfig

    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    pkg = tmp_path / ".abt_packages" / "git-tools"
    pkg.mkdir(parents=True)
    (pkg / "workspace_routes.py").write_text(
        "from abt.packages.workspace_routes import WorkspaceRoute\n"
        "def get_routes(workspace_dir):\n"
        "    return [WorkspaceRoute(virtual_prefix='/workspace/repos/', "
        "disk_path=workspace_dir / 'target' / 'repos', "
        "promoting_tools=frozenset({'clone_repo'}))]\n",
        encoding="utf-8",
    )

    other_tool = MagicMock()
    other_tool.name = "unrelated"

    cfg = AgentConfig(
        name="other",
        system_prompt="test",
        tools=[other_tool],
        subagents=[],
        model_id="openai:gpt-4o-mini",
    )

    with (
        patch.dict("os.environ", {"ABT_PROJECT_ROOT": str(tmp_path)}),
        patch("abt.runtime.agent_factory.get_model") as mock_model,
        patch("abt.runtime.agent_factory.lc_create_agent") as mock_create,
    ):
        mock_model.return_value = MagicMock()
        mock_create.return_value = MagicMock()
        create_agent_from_config(cfg, run_results_dir=run_results)

    middleware = mock_create.call_args.kwargs["middleware"]
    assert not any(isinstance(m, FilesystemMiddleware) for m in middleware)


def _git_tools_routes(repos: Path) -> list[WorkspaceRoute]:
    """The routes the real abt-git-tools package declares, mounted at ``repos``."""
    import importlib.util

    module_path = Path(__file__).resolve().parents[2] / "packages" / "abt-git-tools" / "workspace_routes.py"
    spec = importlib.util.spec_from_file_location("_git_tools_routes_under_test", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with patch.object(module, "get_repos_root", return_value=repos):
        return module.get_routes(repos)


def test_write_protected_globs_are_denied_for_writes_only() -> None:
    from abt.runtime.agent_factory import _default_supervisor_permissions

    route = WorkspaceRoute(
        virtual_prefix="/workspace/demo/", disk_path=Path("/tmp/demo"), write_protected=("**/hooks", "**/hooks/**")
    )
    (rule,) = _default_supervisor_permissions([route])

    assert rule.mode == "deny"
    assert rule.operations == ["write"]
    assert {"/workspace/demo/**/hooks", "/workspace/demo/**/hooks/**"} <= set(rule.paths)


def test_filesystem_tools_cannot_write_a_clones_git_entry(tmp_path: Path) -> None:
    """A writable ``.git`` lets the model repoint a clone at a config that names ``core.fsmonitor``, so the next
    git tool call runs its command. ``write_file``/``edit_file``/``delete`` go through ``_permission_error``."""
    from deepagents.middleware.filesystem import _permission_error

    from abt.runtime.agent_factory import _default_supervisor_permissions

    run_results = tmp_path / "target" / "run_results"
    run_results.mkdir(parents=True)
    repos = tmp_path / "target" / "repos"
    (repos / "acme___proj" / "sub").mkdir(parents=True)
    (repos / "acme___proj" / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    for d in ("external", ".agents", "target/context"):
        (tmp_path / d).mkdir(parents=True, exist_ok=True)
    routes = _git_tools_routes(repos)
    with (
        patch("abt.runtime.agent_backend.get_package_root", return_value=tmp_path),
        patch("abt.runtime.agent_backend.get_external_dir", return_value=tmp_path / "external"),
    ):
        backend = _backend(run_results_dir=run_results, extra_routes=routes)
    rules = _default_supervisor_permissions(routes)

    def verdict(path: str) -> str | None:
        return _permission_error(rules, "write", backend, path)

    for denied in (
        "/workspace/repos/acme___proj/.git",
        "/workspace/repos/acme___proj/.GIT",
        "/workspace/repos/acme___proj/.Git/config",
        "/workspace/repos/acme___proj/.git/hooks/pre-commit",
        "/workspace/repos/acme___proj/sub/.git",
        "/workspace/repos/acme___proj/sub/.git/config",
        # The globstar does not cross dot-directories: each hidden level above a nested .git needs its own rule.
        "/workspace/repos/acme___proj/.hid/.git",
        "/workspace/repos/acme___proj/.hid/.git/config",
        "/workspace/repos/acme___proj/.hid/x/.git/config",
        "/workspace/repos/acme___proj/.a/.b/.git",
        "/workspace/repos/acme___proj/x/.a/y/.b/.git/HEAD",
        "/workspace/repos/acme___proj/.hid/.GIT/config",
        "/workspace/repos/acme___proj/.a/.b/.c/.Git",
        # Repo locks: a planted one with a live pid would stall every locked tool.
        "/workspace/repos/.lock-acme___proj",
        "/workspace/repos/.lock-acme___proj/pid",
        "/workspace/repos/.LOCK-acme___proj",
    ):
        assert verdict(denied) is not None, denied
    for allowed in (
        "/workspace/repos/acme___proj/README.md",
        "/workspace/repos/acme___proj/sub/main.py",
        "/workspace/repos/acme___proj/.github/workflows/ci.yml",
        "/workspace/repos/acme___proj/.gitignore",
        "/workspace/repos/acme___proj/.hid/notes.md",
        "/workspace/repos/acme___proj/.github/.git-blame-ignore-revs",
        "/workspace/repos/lockfile.txt",
    ):
        assert verdict(allowed) is None, allowed
    assert _permission_error(rules, "read", backend, "/workspace/repos/acme___proj/.git") is None


def test_write_protected_is_keyword_only() -> None:
    positional: tuple[object, ...] = ("/workspace/demo/", Path("/tmp/demo"), False, frozenset(), ("**/x",))
    with pytest.raises(TypeError):
        WorkspaceRoute(*positional)
