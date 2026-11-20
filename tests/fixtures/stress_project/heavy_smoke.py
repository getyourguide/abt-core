#!/usr/bin/env python3
"""Broader smoke for ``tests/fixtures/stress_project``: ``sdk_smoke`` baseline plus runner paths for workflows, tags, selective compile, and sequential contracts.

This script **patches** ``run_agent`` / streams where noted so CI and local runs stay deterministic without calling Bedrock. The same project supports **real** LLM runs: with a valid ``profiles.yaml`` (and AWS/profile env as in that file), use ``uv run abt run|test|build|dispatch --project-root tests/fixtures/stress_project --profiles-dir tests/fixtures/stress_project``.

Run from **abt-core repo root**::

    uv run python tests/fixtures/stress_project/heavy_smoke.py

Exits ``0`` on success, ``1`` on failure.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import traceback
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from _smoke_helpers import tmp_workspace

PROJECT_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PROJECT_ROOT.parent.parent


def _run_sdk_smoke_baseline() -> None:
    """Run ``sdk_smoke`` checks in-process (same as subprocess with ``PYTHONPATH=src``)."""
    src = str(REPO_ROOT / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    spec = importlib.util.spec_from_file_location("abt_type_smoke_sdk_smoke", PROJECT_ROOT / "sdk_smoke.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    mod.run_sdk_smoke_checks()


def _main() -> None:
    _run_sdk_smoke_baseline()
    print("ok: sdk_smoke baseline")

    from abt import AbtRunner, AgentBuildTool
    from abt.commands.list import AgentWiringView
    from abt.core.components.stream_processor import StreamRunOutcome
    from abt.core.orchestrator import RunResult

    runner = AbtRunner(project_root=str(PROJECT_ROOT))

    doc_all = runner.invoke(["doctor"])
    assert doc_all.success, (doc_all.exception, doc_all.result)
    print("ok: doctor (full project)")

    doc_wf = runner.invoke(["doctor", "-s", "e2e-slack-investigator"])
    assert doc_wf.success, doc_wf.exception
    print("ok: doctor (-s e2e-slack-investigator)")

    tags = runner.invoke(["list", "--tags"])
    assert tags.success, tags.exception
    assert isinstance(tags.result, dict)
    assert "e2e" in tags.result
    assert "e2e-slack-investigator" in tags.result["e2e"]
    print("ok: list --tags")

    wf = runner.invoke(["list", "--agent", "e2e-slack-investigator"])
    assert wf.success, wf.exception
    assert isinstance(wf.result, AgentWiringView)
    assert wf.result.stem == "e2e-slack-investigator"
    assert wf.result.agent == "e2e-slack-investigator"
    c_full = runner.invoke(["compile"])
    assert c_full.success and c_full.result is not None
    prompt_node = c_full.result.prompts["e2e_slack_roundtrip"]
    assert "slack" in prompt_node.compiled_content.lower()
    print("ok: list --agent e2e-slack-investigator")

    for sel in ("stg-mixed", "e2e-slack-investigator"):
        sc = runner.invoke(["compile", "-s", sel])
        assert sc.success, (sel, sc.exception)
        assert sc.result is not None
        assert sel in sc.result.agents
    sc_seq = runner.invoke(["compile", "-s", "contract-seq-head"])
    assert sc_seq.success, sc_seq.exception
    assert sc_seq.result is not None
    assert "contract-seq-head" in sc_seq.result.agents
    sc_par = runner.invoke(["compile", "-s", "par-smoke-head-acc"])
    assert sc_par.success, sc_par.exception
    assert sc_par.result is not None
    assert "par-smoke-head-acc" in sc_par.result.agents
    assert "par-smoke-leaf-a" in sc_par.result.agents
    # Selective compile keeps only the seed + template closure; upstream deps may be omitted (warned).
    print("ok: compile (-s selective closures + par-smoke-head-acc)")

    fake = RunResult(ok=True, text="heavy-smoke-run")
    with (
        patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake),
        patch("abt.runtime.create_agent_from_config", return_value=MagicMock()),
    ):
        r1 = runner.invoke(["run", "-s", "stg-mixed", "-p", "ping"])
    assert r1.success, r1.exception
    print("ok: run (-s stg-mixed, full subagents: closure, mocked)")

    with (
        patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake),
        patch("abt.runtime.create_agent_from_config", return_value=MagicMock()),
    ):
        r_plus = runner.invoke(["run", "-s", "contract-seq-head", "-p", "ping"])
    assert r_plus.success, r_plus.exception
    print("ok: run (-s contract-seq-head, mocked; full upstream closure for sequential)")

    c = runner.invoke(["compile"])
    assert c.success and c.result is not None
    stream_i = {"n": 0}

    async def _two_step_stream(**_kwargs):
        n = stream_i["n"]
        stream_i["n"] = n + 1
        body = '{"message": "heavy_leaf", "score": 0.1}' if n == 0 else '{"message": "heavy_head", "score": 0.9}'
        return StreamRunOutcome(True, "", body, False, (), 0, 0)

    with tmp_workspace("abt-heavy-contract-seq-") as ws:
        factory = AgentBuildTool(project_root=str(PROJECT_ROOT), manifest=c.result)
        with (
            patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()),
            patch("abt.runtime.create_agent_from_config", return_value=MagicMock()),
            patch(
                "abt.core.components.stream_processor.run_agent_stream",
                new=AsyncMock(side_effect=_two_step_stream),
            ),
        ):
            # contract-seq-head's own model call is the only stream invocation now — its
            # ``contract-seq-leaf`` subagent is LLM-decided delegation (mocked away above),
            # not an auto-injected upstream turn.
            seq_r = asyncio.run(factory.run_by_name("contract-seq-head", "ping"))
        assert seq_r.ok is True, (seq_r.error, seq_r.text)
        assert seq_r.structured == {"message": "heavy_leaf", "score": 0.1}
        assert stream_i["n"] == 1
        rr_dir = ws / "target" / "run_results"
        run_subdirs = sorted([p for p in rr_dir.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime)
        assert run_subdirs, f"No per-run subdir found under {rr_dir}"
        run_dir = run_subdirs[-1]
        payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
        assert payload["result"]["structured"] == {"message": "heavy_leaf", "score": 0.1}
    print("ok: contract-seq-head (structured contract, artifacts)")

    print("heavy_smoke: all checks passed")


def main() -> int:
    try:
        _main()
    except AssertionError as exc:
        print("heavy_smoke FAILED:", exc, file=sys.stderr)
        traceback.print_exc()
        return 1
    except Exception:
        print("heavy_smoke ERROR:", file=sys.stderr)
        traceback.print_exc()
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
