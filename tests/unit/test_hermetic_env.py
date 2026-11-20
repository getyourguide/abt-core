"""``tests/conftest.py`` must keep process env that ``abt`` publishes from leaking between tests."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"

_TESTS = """
import os


def test_a_leaks_what_abt_publishes():
    os.environ["AGENT_WORKSPACE_DIR"] = "/leaked/workspace"
    os.environ["ABT_PROJECT_ROOT"] = "/leaked/root"
    os.environ["ABT_BRAND_NEW_PUBLISHED_VAR"] = "1"


def test_b_starts_clean():
    assert "AGENT_WORKSPACE_DIR" not in os.environ
    assert "ABT_PROJECT_ROOT" not in os.environ
    assert "ABT_BRAND_NEW_PUBLISHED_VAR" not in os.environ


def test_c_monkeypatch_records_a_value_it_just_leaked(monkeypatch):
    # tests/unit/test_project_root_symlink_rotation.py does this: publish, then setenv(k, os.environ[k]).
    os.environ["ABT_PROJECT_ROOT"] = "/leaked/symlink"
    monkeypatch.setenv("ABT_PROJECT_ROOT", os.environ["ABT_PROJECT_ROOT"])


def test_d_does_not_inherit_it():
    assert "ABT_PROJECT_ROOT" not in os.environ
"""


def test_env_published_by_one_test_does_not_reach_the_next(tmp_path: Path) -> None:
    session = tmp_path / "session"
    session.mkdir()
    (session / "conftest.py").write_text(_CONFTEST.read_text(encoding="utf-8"), encoding="utf-8")
    (session / "test_leak.py").write_text(_TESTS, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly", str(session)],
        capture_output=True,
        text=True,
        cwd=session,
        env={k: v for k, v in __import__("os").environ.items() if not k.startswith(("ABT_", "AGENT_"))},
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "4 passed" in proc.stdout
