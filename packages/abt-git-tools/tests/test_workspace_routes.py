"""Tests for abt-git-tools workspace route declaration."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from workspace_routes import get_routes


def test_get_routes_declares_repos_mount(tmp_path: Path) -> None:
    """The route's ``disk_path`` must be ``get_repos_root()`` -- not a ``workspace_dir``-derived
    path -- or it silently diverges from where ``git_clone``/``git_file_read``/``gh_pr_view`` actually
    read and write (see ``tests/unit/test_workspace_routes.py::test_backend_mounts_extra_routes``
    for the sibling bug this shares its root cause with)."""
    repos_root = tmp_path / "some" / "workflow-scoped" / "repos"
    with patch("workspace_routes.get_repos_root", return_value=repos_root):
        routes = get_routes(tmp_path)
    assert len(routes) == 1
    route = routes[0]
    assert route.virtual_prefix == "/workspace/repos/"
    assert route.disk_path == repos_root
    assert route.read_only is False
    assert route.promoting_tools == frozenset({"git_clone"})
