"""``@isolated_tool`` against a real ``uv`` and PyPI: catches drift in the uv flags the executor relies on."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from abt.contracts.tools import IsolatedRunScope, IsolatedToolCall, current_isolated_run
from abt.packages.isolated_tools import build_isolation
from abt.packages.tool_executors import UvExecutor

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed"),
    pytest.mark.skipif(sys.platform == "win32", reason="@isolated_tool is not supported on Windows"),
]

_TOOL = '''
from abt import isolated_tool


@isolated_tool(requires=["humanize>=4"])
def ago(seconds: int) -> str:
    """Say a duration in words."""
    import humanize

    return humanize.naturaldelta(seconds)
'''


def test_a_call_outside_a_run_against_real_uv(tmp_path: Path) -> None:
    tool_file = tmp_path / "ago.py"
    tool_file.write_text(_TOOL)
    iso = build_isolation({"requires": ["humanize>=4"]})
    executor = UvExecutor()

    executor.check()
    result = executor.run(iso, IsolatedToolCall(module_file=tool_file, tool_name="ago", arguments={"seconds": 3600}))

    assert result == "an hour"
    # The library lived in uv's environment, now gone; the interpreter running this test does not have it.
    assert subprocess.run([sys.executable, "-c", "import humanize"], check=False).returncode != 0


def test_a_run_shares_one_environment_and_wipes_it(tmp_path: Path) -> None:
    tool_file = tmp_path / "ago.py"
    tool_file.write_text(_TOOL)
    iso = build_isolation({"requires": ["humanize>=4"]})
    scope = IsolatedRunScope()
    token = current_isolated_run.set(scope)
    try:
        call = IsolatedToolCall(module_file=tool_file, tool_name="ago", arguments={"seconds": 60})
        assert [UvExecutor().run(iso, call) for _ in range(2)] == ["a minute", "a minute"]
        assert len([d for d in scope.directory().iterdir() if d.is_dir()]) == 1  # one environment; `.lock` is a file
    finally:
        current_isolated_run.reset(token)
        directory = scope.directory()
        scope.close()
    assert not directory.exists()
