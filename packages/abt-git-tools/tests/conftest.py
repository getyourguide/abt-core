"""Ensure the abt-git-tools package root is importable when pytest runs from the monorepo."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_PKG_ROOT = Path(__file__).resolve().parent.parent
_root = str(_PKG_ROOT)
if _root in sys.path:
    sys.path.remove(_root)
sys.path.insert(0, _root)


@pytest.fixture(scope="session", autouse=True)
def _local_repos_behind_an_https_host(tmp_path_factory: pytest.TempPathFactory):
    """Serve local fixture repositories as ``https://fixtures.test/<absolute path>``.

    ``git_clone`` refuses local paths and ``file://``, so tests clone through a URL that git's ``insteadOf``
    rewrites to the path on disk. ``GIT_CONFIG_GLOBAL`` is inherited by every git the tools start.
    """
    config = tmp_path_factory.mktemp("gitconfig") / "fixtures.gitconfig"
    config.write_text('[url "file:///"]\n\tinsteadOf = https://fixtures.test/\n', encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GIT_CONFIG_GLOBAL", str(config))
        # The tools default to https only; the fixture host is rewritten to file://, so the tests opt in.
        mp.setenv("GIT_ALLOW_PROTOCOL", "https:file")
        yield
