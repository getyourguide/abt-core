#!/usr/bin/env python3
"""Smoke-test :class:`abt.runner.AbtRunner` in **sync** mode (:meth:`~abt.runner.AbtRunner.invoke`) against this fixture (compile, doctor, list, selective compile ``-s``, run/test ``-s``, manifest cache).

``run`` / ``test`` steps **mock** the LLM so this passes without credentials. For real Bedrock (or other) calls, use the CLI with ``profiles.yaml`` in this directory: ``uv run abt … --project-root tests/fixtures/stress_project --profiles-dir tests/fixtures/stress_project``.

Run from the **abt-core repository root** with the package importable, for example::

    uv run python tests/fixtures/stress_project/sdk_smoke.py

Exits ``0`` on success, ``1`` on failure.
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from _smoke_helpers import tmp_workspace

# This directory is the ABT project root for the smoke run.
PROJECT_ROOT = Path(__file__).resolve().parent


def _expected_agent_count() -> int:
    """Count ``agents/*.md`` so the smoke script tracks fixture growth."""
    return len(list(PROJECT_ROOT.glob("agents/*.md")))


def _mock_test_run_agent(config, prompt, **_kwargs):  # type: ignore[no-untyped-def]
    """Return deterministic text per agent for hermetic ``abt test`` runs."""
    from abt.core.orchestrator import RunResult

    default_json = '{"ok":true,"tag":"sdk-smoke-leaf"}'
    by_agent = {
        "phase2-inherit-leaf-smoke": "PHASE2_INHERIT_OK",
        "phase2-per-detector-smoke": "smoke",
        "on-critical-synthesize-smoke": "ON_CRITICAL_SYNTH_OK",
        "on-critical-per-detector-smoke": "ON_CRITICAL_PER_DET_OK",
    }
    return RunResult(ok=True, text=by_agent.get(config.name, default_json))


def _main() -> None:
    """Use synchronous :meth:`AbtRunner.invoke` (the usual entry for scripts)."""
    import os

    # Hermetic compile in CI: fixture prompts may reference GitHub/Confluence context.
    os.environ.setdefault("ABT_MOCK_EXTERNAL_CONTEXT", "1")
    os.environ.setdefault("MONTECARLO_MCP_TOKEN", "smoke-test-placeholder")

    from abt import AbtRunner, AgentBuildTool
    from abt.core.components.stream_processor import StreamRunOutcome
    from abt.core.orchestrator import RunResult
    from abt.testing.models import AssertionResult, TestCaseResult

    runner = AbtRunner(project_root=str(PROJECT_ROOT))

    # 1) Full compile
    c = runner.invoke(["compile"])
    assert c.success, (c.exception, getattr(c.exception, "__traceback__", None))
    assert c.result is not None
    assert len(c.result.agents) == _expected_agent_count()
    assert not c.result.agents["model-leaf"].activates
    assert [e.name for e in c.result.agents["model-chain"].activates] == ["model-leaf"]
    print("ok: compile (full project)")

    # 1b) Doctor (static rules; ``-s`` narrows to one agent's own delegation closure,
    # same flag on both the AbtRunner argv surface and the Click CLI.)
    doc = runner.invoke(["doctor", "-s", "e2e-slack-investigator"])
    assert doc.success, (doc.exception, getattr(doc.exception, "__traceback__", None))
    assert doc.result is not None
    print("ok: doctor (-s e2e-slack-investigator)")

    # 2) List agents
    lst = runner.invoke(["list"])
    assert lst.success, lst.exception
    assert isinstance(lst.result, list)
    assert "model-leaf" in lst.result
    assert "model-chain" in lst.result
    assert "contract-smoke-leaf" in lst.result
    assert "contract-seq-head" in lst.result
    assert "contract-seq-leaf" in lst.result
    assert "par-smoke-head-acc" in lst.result
    assert "seq-smoke-head-workflow" in lst.result
    print("ok: list")

    # 3) Selective compile (-s) — dbt-style narrowed compile
    sel = runner.invoke(["compile", "-s", "model-leaf"])
    assert sel.success, sel.exception
    assert sel.result is not None
    assert "model-leaf" in sel.result.agents
    print("ok: compile (-s model-leaf)")

    # 4) Run a leaf agent (no subagents: chain — nothing to isolate;
    # ``abt run -s <agent>`` always runs that agent's own subagents closure)
    fake_run = RunResult(ok=True, text="sdk-smoke")
    with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake_run):
        rr = runner.invoke(["run", "-s", "model-leaf", "-p", "ping"])
    assert rr.success, (rr.exception, rr.result)
    assert rr.result is not None
    assert rr.result.text == "sdk-smoke"
    print("ok: run (-s model-leaf -p ping)")

    # 5) Run with the full subagents: closure (default) — building the config eagerly
    # compiles model-leaf as a real bound subagent tool, so its model creation also
    # needs mocking (not just the top-level run_agent).
    with (
        patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake_run),
        patch("abt.runtime.create_agent_from_config", return_value=MagicMock()),
    ):
        ru = runner.invoke(["run", "-s", "model-chain", "-p", "ping"])
    assert ru.success, (ru.exception, ru.result)
    print("ok: run (-s model-chain -p ping, full closure)")

    # 6) Test command — every check and assertion type (contains, says, regex, json_schema, python); mocked

    async def _mock_judge(self, *, case_input, text, statements):
        return [(True, "")] * len(statements)

    with (
        patch("abt._tool.run_agent", new=AsyncMock(side_effect=_mock_test_run_agent)),
        patch("abt.runtime.create_agent_from_config", return_value=MagicMock()),
        patch("abt.evaluation.judge.Judge.check", _mock_judge),
    ):
        te = runner.invoke(["test"])
    assert te.success, te.exception
    assert te.result is not None
    # Project now includes schema.yaml tests and singular tests alongside smoke_assertions.yaml.
    assert len(te.result) >= 1
    by_name = {r.test_name: r for r in te.result}
    smoke_result = by_name["all_assertion_types"]
    assert smoke_result.agent == "model-leaf"
    assert smoke_result.passed
    types = [a.type for a in smoke_result.assertions]
    assert types == ["contains", "matches", "json_schema", "python", "says"]
    assert all(a.passed for a in smoke_result.assertions)
    # Schema YAML tests are also present.
    assert "schema_samba_check" in by_name
    assert "schema_budget_check" in by_name
    assert all(r.passed for r in te.result), [r for r in te.result if not r.passed]
    print("ok: test (all check types + schema YAML tests, mocked run + judge)")

    # 7) Test with -s model-leaf (selector filter: includes model-leaf generic + schema + conversation)
    with (
        patch("abt._tool.run_agent", new=AsyncMock(side_effect=_mock_test_run_agent)),
        patch("abt.evaluation.judge.Judge.check", _mock_judge),
    ):
        te2 = runner.invoke(["test", "-s", "model-leaf"])
    assert te2.success, te2.exception
    # model-leaf scope: smoke_assertions + 2 schema tests + conversation (2 turns) = 5
    assert len(te2.result) >= 1
    assert all(r.passed for r in te2.result)
    print("ok: test (-s model-leaf, all check types, mocked)")

    # 8) Test path with mocked judge workflow (non-empty result list)
    fake_case = TestCaseResult(
        agent="model-leaf",
        test_name="sdk_smoke",
        passed=True,
        assertions=[AssertionResult(type="says", passed=True, label='says "mock"')],
    )
    with (
        patch("abt.commands.test.load_test_suites", return_value=[MagicMock()]),
        patch("abt.commands.test.load_singular_tests", return_value=[]),
        patch("abt.commands.test.run_all_suites", new_callable=AsyncMock, return_value=[fake_case]),
        patch("abt.commands.test.run_singular_tests", new_callable=AsyncMock, return_value=[]),
    ):
        te3 = runner.invoke(["test", "-s", "model-leaf"])
    assert te3.success, te3.exception
    assert len(te3.result) == 1
    assert te3.result[0].agent == "model-leaf"
    assert te3.result[0].passed
    print("ok: test (-s model-leaf, mocked run_all_suites)")

    # 9b) contracts/ + output_schema — manifest string, Pydantic validation, structured in artifacts
    assert "contract-smoke-leaf" in c.result.agents
    assert c.result.agents["contract-smoke-leaf"].output_schema == "smoke_answer.SmokeAnswer"
    contract_json = '{"message": "sdk-smoke-contract", "score": 0.99}'
    with tmp_workspace("abt-contract-smoke-") as ws:
        factory = AgentBuildTool(project_root=str(PROJECT_ROOT), manifest=c.result)
        with (
            patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock()),
            patch(
                "abt.core.components.stream_processor.run_agent_stream",
                new=AsyncMock(return_value=StreamRunOutcome(True, "", contract_json, False, (), 0, 0)),
            ),
        ):
            cr = asyncio.run(factory.run_by_name("contract-smoke-leaf", "Return JSON only."))
        assert cr.ok is True, (cr.error, cr.text)
        assert cr.structured == {"message": "sdk-smoke-contract", "score": 0.99}
        rr_dir = ws / "target" / "run_results"
        # Artifacts now live in a per-run subdir (rr_dir/<run_id>/), not directly in rr_dir.
        run_subdirs = sorted([p for p in rr_dir.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime)
        assert run_subdirs, f"No per-run subdir found under {rr_dir}"
        run_dir = run_subdirs[-1]
        payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
        assert payload["result"]["structured"] == {"message": "sdk-smoke-contract", "score": 0.99}
        assert (ws / "logs" / "abt.log").is_file()
        assert (run_dir / "run.log").is_file()
    print("ok: contract-smoke-leaf (structured + target/run_results + logs)")

    # 10) Manifest cache: second runner with pre-loaded manifest skips compile_manifest on run bootstrap
    full = runner.invoke(["compile"])
    assert full.success and full.result is not None
    manifest = full.result
    runner2 = AbtRunner(project_root=str(PROJECT_ROOT), manifest=manifest)
    with patch("abt.artifacts.compile_manifest") as mock_cm:
        with patch("abt._tool.run_agent", new_callable=AsyncMock, return_value=fake_run):
            r3 = runner2.invoke(["run", "-s", "model-leaf", "-p", "ping"])
    assert r3.success, r3.exception
    mock_cm.assert_not_called()
    print("ok: manifest cache (run skips compile_manifest)")


def run_sdk_smoke_checks() -> None:
    """Same assertions as CLI ``main()``; for in-process reuse (e.g. ``heavy_smoke``)."""
    _main()


def main() -> int:
    try:
        run_sdk_smoke_checks()
    except AssertionError as exc:
        print("sdk_smoke FAILED:", exc, file=sys.stderr)
        traceback.print_exc()
        return 1
    except Exception:
        print("sdk_smoke ERROR:", file=sys.stderr)
        traceback.print_exc()
        return 1
    print("sdk_smoke: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
