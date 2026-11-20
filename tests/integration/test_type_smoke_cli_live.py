"""Live ``abt`` CLI subprocess tests for ``tests/fixtures/stress_project`` (real model / tool calls).

Uses ``profiles.yaml`` next to the project (``--profiles-dir`` = project root). These tests are
skipped unless you opt in; they cost API usage and need valid credentials (e.g. Bedrock).

Run::

    ABT_INTEGRATION_TESTS=1 ABT_TYPE_SMOKE_CLI_LIVE=1 uv run pytest \\
        tests/integration/test_type_smoke_cli_live.py -m integration -q

Optional Slack E2E agent (needs Slack + thread env as in that agent)::

    ABT_INTEGRATION_TESTS=1 ABT_TYPE_SMOKE_CLI_LIVE=1 ABT_TYPE_SMOKE_SLACK_LIVE=1 uv run pytest \\
        tests/integration/test_type_smoke_cli_live.py::test_live_cli_run_e2e_slack_investigator_agent -m integration -q
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

_SKIP_CLI_LIVE = pytest.mark.skipif(
    os.environ.get("ABT_TYPE_SMOKE_CLI_LIVE") != "1",
    reason=(
        "Set ABT_TYPE_SMOKE_CLI_LIVE=1 (and ABT_INTEGRATION_TESTS=1) for real API calls using "
        "tests/fixtures/stress_project/profiles.yaml."
    ),
)


def _run_abt(
    repo_root: Path,
    args: list[str],
    *,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["uv", "run", "abt", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env={**os.environ, "NO_COLOR": "1"},
    )


@_SKIP_CLI_LIVE
def test_live_cli_run_agent_model_leaf(abt_repo_root: Path, type_smoke_root: Path) -> None:
    proc = _run_abt(
        abt_repo_root,
        [
            "run",
            "-s",
            "model-leaf",
            "-p",
            "Reply with exactly one word: ok",
            "--project-root",
            str(type_smoke_root),
            "--profiles-dir",
            str(type_smoke_root),
            "--no-show-llm-output",
        ],
        timeout=300,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out


@_SKIP_CLI_LIVE
def test_live_cli_run_retriever_smoke_agent(abt_repo_root: Path, type_smoke_root: Path) -> None:
    pytest.importorskip("ddgs", reason="retriever-smoke needs abt-core[web-search]")

    proc = _run_abt(
        abt_repo_root,
        [
            "dispatch",
            "-s",
            "retriever-smoke",
            "--project-root",
            str(type_smoke_root),
            "--profiles-dir",
            str(type_smoke_root),
            "--no-show-llm-output",
        ],
        timeout=600,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out


@_SKIP_CLI_LIVE
def test_live_cli_run_transform_smoke_agent(abt_repo_root: Path, type_smoke_root: Path) -> None:
    pytest.importorskip("ddgs", reason="transform-smoke needs abt-core[web-search]")

    proc = _run_abt(
        abt_repo_root,
        [
            "dispatch",
            "-s",
            "transform-smoke",
            "--project-root",
            str(type_smoke_root),
            "--profiles-dir",
            str(type_smoke_root),
            "--no-show-llm-output",
        ],
        timeout=600,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out


@_SKIP_CLI_LIVE
@pytest.mark.skipif(
    os.environ.get("ABT_TYPE_SMOKE_SLACK_LIVE") != "1",
    reason="Set ABT_TYPE_SMOKE_SLACK_LIVE=1 to run Slack-backed e2e-slack-investigator (credentials + thread).",
)
def test_live_cli_run_e2e_slack_investigator_agent(abt_repo_root: Path, type_smoke_root: Path) -> None:
    proc = _run_abt(
        abt_repo_root,
        [
            "dispatch",
            "-s",
            "e2e-slack-investigator",
            "--project-root",
            str(type_smoke_root),
            "--profiles-dir",
            str(type_smoke_root),
            "--no-show-llm-output",
        ],
        timeout=900,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out


@_SKIP_CLI_LIVE
def test_live_cli_test_model_leaf(abt_repo_root: Path, type_smoke_root: Path) -> None:
    proc = _run_abt(
        abt_repo_root,
        [
            "test",
            "-s",
            "model-leaf",
            "--project-root",
            str(type_smoke_root),
            "--profiles-dir",
            str(type_smoke_root),
        ],
        timeout=900,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
