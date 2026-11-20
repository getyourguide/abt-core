#!/usr/bin/env python3
"""Strict real-path smoke for ``--stateless`` against ``stress_project``.

Hermetic runner paths mock the LLM. With ABT_SMOKE_REAL_LLM=1, CLI dispatch also makes a
real Bedrock call on the ``chat_smoke`` workflow. Verifies project ``target/`` is not mutated,
``--workspace`` is ignored when ``--stateless`` is set, and workspace env is
restored after runner invocations.

Run from abt-core repo root::

    uv run python tests/fixtures/stress_project/stateless_strict_smoke.py

Exits ``0`` on success, ``1`` on failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from unittest.mock import AsyncMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PROJECT_ROOT.parent.parent


def _snapshot_project_target() -> dict[str, float]:
    target = PROJECT_ROOT / "target"
    if not target.is_dir():
        return {}
    return {str(p.relative_to(target)): p.stat().st_mtime for p in target.rglob("*") if p.is_file()}


def _assert_project_target_unchanged(before: dict[str, float]) -> None:
    after = _snapshot_project_target()
    added = set(after) - set(before)
    removed = set(before) - set(after)
    changed = {p for p in before if p in after and before[p] != after[p]}
    assert not added and not removed and not changed, (
        f"project target/ changed: +{len(added)} -{len(removed)} ~{len(changed)} files"
    )


def _runner_stateless_mocked() -> None:
    from abt import AbtRunner
    from abt.core.orchestrator import RunResult

    os.environ.setdefault("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    os.environ.setdefault("MONTECARLO_MCP_TOKEN", "smoke-test-placeholder")
    os.environ["ABT_CHECKPOINT_BACKEND"] = "memory"
    persistent_ws = str(PROJECT_ROOT.resolve())
    os.environ["AGENT_WORKSPACE_DIR"] = persistent_ws
    os.environ["ABT_TARGET_DIR"] = str(PROJECT_ROOT / "target")

    runner = AbtRunner(project_root=str(PROJECT_ROOT))
    fake = RunResult(ok=True, text="stateless-runner-ok")

    user_ws = Path(tempfile.mkdtemp(prefix="abt-stateless-ws-"))
    probe = user_ws / "probe.txt"
    probe.write_text("unchanged", encoding="utf-8")

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=fake)):
        r = runner.invoke(
            ["run", "-s", "model-leaf", "-p", "ping", "--stateless", "--workspace", str(user_ws)],
        )
    assert r.success, (r.exception, r.result)
    assert probe.read_text(encoding="utf-8") == "unchanged"
    assert not (user_ws / "target").exists(), "--workspace must be ignored when --stateless is set"
    shutil.rmtree(user_ws)
    assert os.environ.get("AGENT_WORKSPACE_DIR") == persistent_ws
    print("ok: runner run --stateless ignores --workspace (mocked LLM, env restored)")

    with patch("abt._tool.run_agent", new=AsyncMock(return_value=fake)):
        r = runner.invoke(["run", "-s", "model-leaf", "-p", "ping", "--stateless"])
    assert r.success, (r.exception, r.result)
    assert os.environ.get("AGENT_WORKSPACE_DIR") == persistent_ws
    print("ok: runner run --stateless (mocked LLM, env restored)")

    with (
        patch("abt._tool.run_agent", new=AsyncMock(return_value=fake)),
        patch(
            "abt.commands.dispatch_run.run_manifest_workflow",
            new=AsyncMock(return_value=fake),
        ),
    ):
        d = runner.invoke(
            ["dispatch", "-s", "chat_smoke", "-p", "ping", "--stateless", "--skip-sources"],
        )
    assert d.success, (d.exception, d.result)
    print("ok: runner dispatch --stateless (mocked workflow)")


def _cli_dispatch_real(*, use_env: bool) -> None:
    env = os.environ.copy()
    env.setdefault("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    thread = f"stateless-strict-{'env' if use_env else 'flag'}"
    if use_env:
        env["ABT_STATELESS"] = "1"
        cmd = [
            "uv",
            "run",
            "abt",
            "dispatch",
            "-s",
            "chat_smoke",
            "-p",
            "ping",
            "--ephemeral",
            "--no-progress",
            "--thread-id",
            thread,
        ]
    else:
        env.pop("ABT_STATELESS", None)
        cmd = [
            "uv",
            "run",
            "abt",
            "dispatch",
            "-s",
            "chat_smoke",
            "-p",
            "ping",
            "--stateless",
            "--ephemeral",
            "--no-progress",
            "--thread-id",
            thread,
        ]
    proc = subprocess.run(
        cmd,
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(proc.stdout, file=sys.stderr)
        print(proc.stderr, file=sys.stderr)
        raise AssertionError(f"CLI dispatch failed exit={proc.returncode}")
    label = "ABT_STATELESS=1" if use_env else "--stateless"
    print(f"ok: CLI dispatch chat_smoke ({label}, real LLM)")


def _main() -> None:
    os.environ.setdefault("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    os.environ.setdefault("MONTECARLO_MCP_TOKEN", "smoke-test-placeholder")

    from abt import AbtRunner

    runner = AbtRunner(project_root=str(PROJECT_ROOT))
    c = runner.invoke(["compile"])
    assert c.success, c.exception
    print("ok: compile baseline")

    before = _snapshot_project_target()

    _runner_stateless_mocked()
    _assert_project_target_unchanged(before)

    if os.environ.get("ABT_SMOKE_REAL_LLM") == "1":
        _cli_dispatch_real(use_env=False)
        _assert_project_target_unchanged(before)

        _cli_dispatch_real(use_env=True)
        _assert_project_target_unchanged(before)
    else:
        print("skipped: real-model CLI dispatch steps (set ABT_SMOKE_REAL_LLM=1 to run them)")

    print("stateless_strict_smoke: all checks passed")


def main() -> int:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        _main()
    except AssertionError as exc:
        print("stateless_strict_smoke FAILED:", exc, file=sys.stderr)
        traceback.print_exc()
        return 1
    except Exception:
        print("stateless_strict_smoke ERROR:", file=sys.stderr)
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
