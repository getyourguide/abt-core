"""``abt.context_providers`` entry point for GitHub repository files.

Registered in ``pyproject.toml`` under::

    [project.entry-points."abt.context_providers"]
    github = "abt.adapters.github.context_provider:github_context_provider"
"""

from __future__ import annotations

from pathlib import Path

from abt.adapters.github.context_fetch import fetch_file
from abt.context.refs import ContextRef


class GitHubContextProvider:
    """Compile-time fetch of a single GitHub file for ``{{ context.github(...) }}``.

    Use for small, stable docs (README, runbooks) baked into the agent prompt.
    For search, history, PRs, or CI logs at runtime, use abt-git-tools ``git_clone`` and
    granular investigation/github tools, or ``read_file`` on ``/workspace/repos/...``.
    """

    def fetch(self, *, ref: ContextRef, project_root: Path) -> str:
        ref_kw = str(ref.kwargs.get("ref", "")).strip() or None
        return fetch_file(
            repo=str(ref.kwargs.get("repo", "")).strip(),
            path=str(ref.kwargs.get("path", "")).strip(),
            ref=ref_kw,
            token=str(ref.kwargs.get("token", "")).strip() or None,
        )

    def source_string(self, ref: ContextRef) -> str:
        repo = ref.kwargs.get("repo", "")
        path = ref.kwargs.get("path", "")
        ref_s = str(ref.kwargs.get("ref", "")).strip() or "HEAD"
        return f"github:{repo}/{path}@{ref_s}"


github_context_provider = GitHubContextProvider()

__all__ = ["GitHubContextProvider", "github_context_provider"]
