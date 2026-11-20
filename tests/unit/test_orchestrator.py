"""Tests for core.orchestrator regression guards."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.core.components.dependency_executor import xml_escape_text
from abt.core.components.stream_processor import (
    StreamProcessor,
    StreamRunOutcome,
    run_agent_stream,
)
from abt.core.components.types import RunResult
from abt.core.orchestrator import (
    dispatch_agent_handlers_if_configured,
    run_agent,
    run_agent_in_workspace,
)
from abt.infra.io.workspace import agent_run_dir_var


def _config(**overrides):
    cfg = SimpleNamespace(
        name="test_agent",
        system_prompt="test",
        few_shots=[],
        tools=[],
        subagents=[],
        mode="deepagent",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _assert_json_result_matches_nested(r: dict, returned: RunResult) -> None:
    assert r["ok"] == returned.ok
    assert r["text"] == returned.text
    assert r["footnote"] == returned.footnote
    assert r["error"] == returned.error
    assert r["warning"] == returned.warning
    assert tuple(r["tools_used"]) == returned.tools_used
    assert r["input_tokens"] == returned.input_tokens
    assert r["output_tokens"] == returned.output_tokens
    assert r.get("structured") == returned.structured
    assert r.get("agent_name") == returned.agent_name
    assert round(r.get("elapsed_seconds", 0.0), 6) == round(returned.elapsed_seconds, 6)
    assert r["total_input_tokens"] == returned.total_input_tokens
    assert r["total_output_tokens"] == returned.total_output_tokens
    dep_json = r.get("dep_results") or []
    assert len(dep_json) == len(returned.dep_results)
    for child_r, child_rr in zip(dep_json, returned.dep_results, strict=True):
        _assert_json_result_matches_nested(child_r, child_rr)


def _find_run_dir(run_results_dir: Path) -> Path:
    """Return the most-recent per-run subdirectory under ``run_results_dir``.

    After the per-run scoping change, artifacts are written to
    ``run_results_dir/<run_id>/``, not directly under ``run_results_dir``.
    When a test produces multiple run dirs (e.g. chained deps), the
    most-recently modified one is returned so single-agent assertions still
    work; multi-run tests should inspect subdirs directly.
    """
    subdirs = [p for p in run_results_dir.iterdir() if p.is_dir()] if run_results_dir.exists() else []
    assert len(subdirs) >= 1, f"Expected at least one per-run subdir under {run_results_dir}, got: {subdirs}"
    return max(subdirs, key=lambda p: p.stat().st_mtime)


def _assert_run_results_json_matches_returned(
    run_results_dir: Path,
    returned: RunResult,
    *,
    agent_name: str | None = None,
) -> None:
    """Invariant: ``finally`` must persist the same :class:`RunResult` the caller receives.

    Regression guard for returns that forgot to assign ``run_result`` before ``return``
    (artifacts would otherwise keep the default placeholder error).

    Artifacts live in ``run_results_dir/<run_id>/``.
    """
    run_dir = _find_run_dir(run_results_dir)
    artifact = run_dir / "run_results.json"
    assert artifact.is_file(), f"run_results.json must exist in per-run dir {run_dir}"
    dag = run_dir / "dag_summary.json"
    assert dag.is_file(), f"dag_summary.json must exist in per-run dir {run_dir}"
    payload = json.loads(artifact.read_text(encoding="utf-8"))
    r = payload["result"]
    _assert_json_result_matches_nested(r, returned)
    if agent_name is not None:
        assert payload["metadata"]["agent_name"] == agent_name
    dag_payload = json.loads(dag.read_text(encoding="utf-8"))
    assert dag_payload["total_input_tokens"] == returned.total_input_tokens
    assert dag_payload["total_output_tokens"] == returned.total_output_tokens
    dag_rows = dag_payload["agents"]
    flat = _flatten_dag_expected(returned)
    assert len(dag_rows) == len(flat)
    for row, (name, rr) in zip(dag_rows, flat, strict=True):
        assert row["name"] == name
        assert round(row["elapsed_s"], 6) == round(rr.elapsed_seconds, 6)


def _flatten_dag_expected(result: RunResult) -> list[tuple[str, RunResult]]:
    """Post-order names + nodes (matches artifact_writer._dag_summary_rows_and_chain_totals)."""
    out: list[tuple[str, RunResult]] = []
    for child in result.dep_results:
        out.extend(_flatten_dag_expected(child))
    out.append((result.agent_name or "(unknown)", result))
    return out


class TestNoInjectionSeams:
    def test_run_and_stream_impl_rejected(self):
        with pytest.raises(TypeError, match="run_and_stream_impl"):
            asyncio.run(
                run_agent(
                    _config(),
                    "hello",
                    run_and_stream_impl=lambda **kw: None,  # type: ignore[arg-type]
                )
            )

    def test_message_builder_rejected(self):
        with pytest.raises(TypeError, match="message_builder"):
            asyncio.run(
                run_agent(
                    _config(),
                    "hello",
                    message_builder=lambda *a, **kw: [],  # type: ignore[arg-type]
                )
            )

    def test_run_agent_signature_has_no_impl_params(self):
        sig = inspect.signature(run_agent)
        assert "run_and_stream_impl" not in sig.parameters
        assert "message_builder" not in sig.parameters

    def test_run_agent_accepts_optional_stream_processor(self):
        sig = inspect.signature(run_agent)
        assert "stream_processor" in sig.parameters
        assert sig.parameters["stream_processor"].default is None

    def test_run_agent_stream_accepts_deadline_check(self):
        sig = inspect.signature(run_agent_stream)
        assert "deadline_check" in sig.parameters
        assert "execution_policies" in sig.parameters

    def test_xml_escape_text_for_upstream_context(self):
        raw = "a<b>&c\"d'e"
        assert xml_escape_text(raw) == "a&lt;b&gt;&amp;c&quot;d&apos;e"


class TestStreamProcessorInjection:
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_agent_uses_injected_stream_processor(self, _mock_create, tmp_path: Path):
        custom = MagicMock(spec=StreamProcessor)
        custom.execute = AsyncMock(return_value=StreamRunOutcome(True, "", "custom_out", False, (), 0, 0))
        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-stream-inject",
                stream_processor=custom,
            )
        )
        custom.execute.assert_awaited_once()
        assert result.ok is True
        assert result.text == "custom_out"


class TestRunResultsJsonMirrorsReturnedRunResult:
    """Every orchestrator exit path must set ``run_result`` so ``run_results.json`` matches the return value."""

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_success_path(self, mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(True, "foot", "hello-body", False, ("tool_a",), 11, 22)
        run_results_dir = tmp_path / "target" / "run_results"
        result = asyncio.run(
            run_agent(
                _config(name="alpha"),
                "prompt-x",
                run_results_dir=run_results_dir,
            )
        )
        assert result.ok is True
        assert result.text == "hello-body"
        assert result.footnote == "foot"
        assert result.tools_used == ("tool_a",)
        assert result.input_tokens == 11
        assert result.output_tokens == 22
        _assert_run_results_json_matches_returned(run_results_dir, result, agent_name="alpha")

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_recursion_limited_path(self, mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(True, "fn", "partial text", True, ("t",), 5, 9)
        run_results_dir = tmp_path / "target" / "run_results"
        result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        assert result.ok is True
        assert result.warning == "recursion_limit"
        assert result.text == "partial text"
        _assert_run_results_json_matches_returned(run_results_dir, result)

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_empty_response_path(self, mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(False, "", "", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"
        result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        assert result.ok is False
        assert "Empty response" in result.error
        _assert_run_results_json_matches_returned(run_results_dir, result)

    @patch("abt.core.orchestrator.create_agent_from_config")
    def test_exception_before_stream_assigns_matching_artifact(self, mock_create, tmp_path: Path):
        mock_create.side_effect = RuntimeError("boom-before-stream")
        run_results_dir = tmp_path / "target" / "run_results"
        result = asyncio.run(run_agent(_config(name="crashy"), "x", run_results_dir=run_results_dir))
        assert result.ok is False
        assert "boom-before-stream" in result.error
        _assert_run_results_json_matches_returned(run_results_dir, result, agent_name="crashy")


class TestNodeSuccessSink:
    """The on-node-success choke point: ambient sink, fired once per
    successful node, never for a failed one, deduped on ``RunResult.run_id`` by the sink itself
    (this layer just guarantees the call happens with a populated ``run_id``)."""

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_sink_called_on_success_with_populated_run_id(self, mock_create, mock_stream, tmp_path: Path):
        from abt.contracts.sinks import current_node_success_sink

        mock_stream.return_value = StreamRunOutcome(True, "foot", "hello-body", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"
        calls: list[RunResult] = []

        async def _sink(rr: RunResult) -> RunResult | None:
            calls.append(rr)
            return None

        token = current_node_success_sink.set(_sink)
        try:
            result = asyncio.run(run_agent(_config(name="alpha"), "hi", run_results_dir=run_results_dir))
        finally:
            current_node_success_sink.reset(token)

        assert len(calls) == 1
        assert calls[0].run_id
        assert calls[0].run_id == result.run_id
        assert calls[0].agent_name == "alpha"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_sink_not_called_on_failure(self, mock_create, mock_stream, tmp_path: Path):
        from abt.contracts.sinks import current_node_success_sink

        mock_stream.return_value = StreamRunOutcome(False, "", "", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"
        calls: list[RunResult] = []

        async def _sink(rr: RunResult) -> RunResult | None:
            calls.append(rr)
            return None

        token = current_node_success_sink.set(_sink)
        try:
            result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        finally:
            current_node_success_sink.reset(token)

        assert result.ok is False
        assert calls == []

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_no_ambient_sink_is_a_noop(self, mock_create, mock_stream, tmp_path: Path):
        """``abt run`` never binds a sink — zero side effects by design."""
        mock_stream.return_value = StreamRunOutcome(True, "foot", "hello-body", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"
        result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        assert result.ok is True  # no sink bound -> nothing to assert beyond "did not raise"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_sink_exception_does_not_fail_the_run(self, mock_create, mock_stream, tmp_path: Path):
        """Fire-and-forget by contract: a raising sink must not surface as a run failure."""
        from abt.contracts.sinks import current_node_success_sink

        mock_stream.return_value = StreamRunOutcome(True, "foot", "hello-body", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"

        async def _boom(rr: RunResult) -> RunResult | None:
            raise RuntimeError("exposure dispatch exploded")

        token = current_node_success_sink.set(_boom)
        try:
            result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        finally:
            current_node_success_sink.reset(token)

        assert result.ok is True
        assert result.text == "hello-body"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_sink_transformed_result_propagated(self, mock_create, mock_stream, tmp_path: Path):
        """When the sink returns a RunResult (transformer applied), the caller uses it."""
        from abt.contracts.sinks import current_node_success_sink

        mock_stream.return_value = StreamRunOutcome(True, "foot", '{"text":"hi","cat":"x"}', False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"

        async def _transform_sink(rr: RunResult) -> RunResult | None:
            from dataclasses import replace

            return replace(rr, text="transformed-text")

        token = current_node_success_sink.set(_transform_sink)
        try:
            result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        finally:
            current_node_success_sink.reset(token)

        assert result.ok is True
        assert result.text == "transformed-text"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_sink_returning_none_preserves_original(self, mock_create, mock_stream, tmp_path: Path):
        """When the sink returns None (no transform), the original result is preserved."""
        from abt.contracts.sinks import current_node_success_sink

        mock_stream.return_value = StreamRunOutcome(True, "foot", "original-body", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"

        async def _noop_sink(rr: RunResult) -> RunResult | None:
            return None

        token = current_node_success_sink.set(_noop_sink)
        try:
            result = asyncio.run(run_agent(_config(), "hi", run_results_dir=run_results_dir))
        finally:
            current_node_success_sink.reset(token)

        assert result.ok is True
        assert result.text == "original-body"


class TestRunResultsDirPropagation:
    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_create_agent_receives_per_run_subdir(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        """create_agent_from_config must receive the per-run subdir, not the shared parent."""
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        workspace = tmp_path / "test-workspace-explicit"

        asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=workspace,
            )
        )

        mock_create.assert_called_once()
        actual = mock_create.call_args.kwargs["run_results_dir"]
        # Must be a subdirectory of workspace, not workspace itself
        assert actual != workspace
        assert str(actual).startswith(str(workspace)), f"{actual} must be under {workspace}"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_agent_run_dir_var_set_during_run(self, mock_create, mock_stream, tmp_path: Path):
        """agent_run_dir_var must be set to the per-run subdir during the agent invocation."""
        captured_dirs: list[Path] = []

        def capture_dir(config, **kwargs):
            captured_dirs.append(agent_run_dir_var.get())
            return MagicMock()

        mock_create.side_effect = capture_dir
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        workspace = tmp_path / "test-workspace-contextvar"

        asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=workspace,
            )
        )

        assert len(captured_dirs) == 1
        captured = captured_dirs[0]
        # Must be a subdirectory of workspace (the per-run dir)
        assert captured is not None
        assert str(captured).startswith(str(workspace.resolve()))

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_auto_temp_dir_when_workspace_not_provided(self, mock_create, mock_stream):
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)

        asyncio.run(run_agent(_config(), "hello"))

        mock_create.assert_called_once()
        actual_dir = mock_create.call_args.kwargs["run_results_dir"]
        assert "agent-factory-" in str(actual_dir)

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_deadline_check_forwarded_to_run_and_stream(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)

        def sentinel() -> bool:
            return False

        asyncio.run(
            run_agent(
                _config(),
                "hello",
                deadline_check=sentinel,
                run_results_dir=tmp_path / "test-deadline",
            )
        )

        mock_stream.assert_awaited_once()
        assert mock_stream.call_args.kwargs["deadline_check"] is sentinel

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_writes_run_results_json_and_logs(self, _mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(True, "fn", "ok", False, ("tool_x",), 10, 5)
        run_results_dir = tmp_path / "target" / "run_results"

        result = asyncio.run(run_agent(_config(name="alpha"), "hello", run_results_dir=run_results_dir))

        assert result.ok is True
        # Artifacts live inside the per-run subdir, not directly in run_results_dir.
        run_dir = _find_run_dir(run_results_dir)
        assert (run_dir / "run_results.json").is_file()
        assert (run_dir / "dag_summary.json").is_file()
        assert (run_dir / "run.log").is_file()
        assert (tmp_path / "logs" / "abt.log").is_file()

        payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
        assert payload["metadata"]["agent_name"] == "alpha"
        assert "run_id" in payload["metadata"]
        assert payload["result"]["ok"] is True
        assert payload["result"]["tools_used"] == ["tool_x"]

        rid = payload["metadata"]["run_id"]
        conv = tmp_path / "target" / "conversations" / rid / "alpha.json"
        assert conv.is_file()
        conv_data = json.loads(conv.read_text(encoding="utf-8"))
        assert conv_data["schema_version"] == "v1"
        assert conv_data["prompt"] == "hello"
        assert conv_data["output"] == "ok"
        assert conv_data["metadata"]["run_id"] == rid

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_conversation_artifact_skipped_when_env_disabled(
        self,
        _mock_create,
        mock_stream,
        tmp_path: Path,
        monkeypatch,
    ):
        monkeypatch.setenv("ABT_WRITE_CONVERSATION_ARTIFACTS", "0")
        mock_stream.return_value = StreamRunOutcome(True, "fn", "ok", False, ("tool_x",), 10, 5)
        run_results_dir = tmp_path / "target" / "run_results"

        asyncio.run(run_agent(_config(name="alpha"), "hello", run_results_dir=run_results_dir))

        run_dir = _find_run_dir(run_results_dir)
        payload = json.loads((run_dir / "run_results.json").read_text(encoding="utf-8"))
        rid = payload["metadata"]["run_id"]
        conv = tmp_path / "target" / "conversations" / rid / "alpha.json"
        assert not conv.is_file()

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_id_sanitized_for_conversation_directory(
        self,
        _mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        mock_stream.return_value = StreamRunOutcome(True, "fn", "ok", False, (), 0, 0)
        run_results_dir = tmp_path / "target" / "run_results"
        malicious = ".._evil"

        asyncio.run(
            run_agent_in_workspace(
                _config(name="alpha"),
                "hello",
                thread_context=None,
                output_sink=None,
                deadline_check=None,
                thread_id=None,
                run_results_dir=run_results_dir,
                run_id=malicious,
            )
        )

        safe = "_evil"
        conv = tmp_path / "target" / "conversations" / safe / "alpha.json"
        assert conv.is_file()
        conv_data = json.loads(conv.read_text(encoding="utf-8"))
        assert conv_data["metadata"]["run_id"] == safe
        assert not (tmp_path / "target" / "conversations" / malicious).exists()

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_abt_log_accumulates_across_runs(self, _mock_create, mock_stream, tmp_path: Path):
        run_results_dir = tmp_path / "target" / "run_results"
        log_path = tmp_path / "logs" / "abt.log"
        marker_state = {"count": 0}

        async def _stream_side_effect(**_kwargs):
            marker_state["count"] += 1
            logging.getLogger("abt.runtime").info("RUN_MARKER_%d", marker_state["count"])
            return StreamRunOutcome(True, "", "ok", False, (), 0, 0)

        mock_stream.side_effect = _stream_side_effect

        asyncio.run(run_agent(_config(name="first"), "hello", run_results_dir=run_results_dir))
        asyncio.run(run_agent(_config(name="second"), "hello", run_results_dir=run_results_dir))

        content = log_path.read_text(encoding="utf-8")
        assert "RUN_MARKER_1" in content
        assert "RUN_MARKER_2" in content

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_artifacts_exist_when_agent_handlers_fire(self, _mock_create, mock_stream, tmp_path: Path):
        """``UploadArtifacts`` and other agent handlers read the run dir, so the run files must already be there."""
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 3, 2)
        seen: list[set[str]] = []

        async def _handler_dispatch(_config, result, *, run_results_dir, **_kwargs):
            seen.append({p.name for p in Path(run_results_dir).iterdir()})
            return result

        with patch("abt.core.orchestrator.dispatch_agent_handlers_if_configured", new=_handler_dispatch):
            asyncio.run(run_agent(_config(name="alpha"), "hello", run_results_dir=tmp_path / "target" / "run_results"))

        assert len(seen) == 1
        assert {"run_results.json", "dag_summary.json"} <= seen[0]


class TestStreamResultPaths:
    """Cover the recursion_limited and empty_response code paths in run_agent_in_workspace."""

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_recursion_limited_returns_ok_with_warning(
        self,
        _mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        mock_stream.return_value = StreamRunOutcome(True, "fn", "partial text", True, ("tool_x",), 10, 5)

        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-recursion",
            )
        )

        assert result.ok is True
        assert result.warning == "recursion_limit"
        assert result.text == "partial text"
        assert result.tools_used == ("tool_x",)

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_empty_response_returns_error(self, _mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(False, "", "", False, (), 0, 0)

        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-empty-response",
            )
        )

        assert result.ok is False
        assert "Empty response" in result.error

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_timeout_without_text_returns_error(self, _mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(
            False,
            "",
            "",
            False,
            (),
            0,
            0,
            "timeout",
        )

        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-timeout-no-text",
            )
        )

        assert result.ok is False
        assert "timeout" in result.error
        assert result.warning == "timeout"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_budget_exhausted_without_text_returns_error(self, _mock_create, mock_stream, tmp_path: Path):
        mock_stream.return_value = StreamRunOutcome(
            False,
            "",
            "",
            False,
            (),
            0,
            0,
            "budget_exhausted",
        )

        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-budget-no-text",
            )
        )

        assert result.ok is False
        assert "budget_exhausted" in result.error
        assert result.warning == "budget_exhausted"

    @patch("abt.core.orchestrator.create_agent_from_config")
    def test_exception_during_run_returns_error(self, mock_create, tmp_path: Path):
        mock_create.side_effect = RuntimeError("agent crashed")

        result = asyncio.run(
            run_agent(
                _config(),
                "hello",
                run_results_dir=tmp_path / "test-exception",
            )
        )

        assert result.ok is False
        assert "invocation failed" in result.error.lower()


class TestContextVarLifecycle:
    """Regression: ensure agent_run_dir_var is always cleaned up."""

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_context_var_reset_after_successful_run(
        self,
        _mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        workspace = tmp_path / "test-var-reset-success"

        assert agent_run_dir_var.get() is None
        asyncio.run(run_agent(_config(), "hello", run_results_dir=workspace))
        assert agent_run_dir_var.get() is None

    @patch("abt.core.orchestrator.create_agent_from_config")
    def test_context_var_reset_after_failed_run(self, mock_create, tmp_path: Path):
        mock_create.side_effect = RuntimeError("crash")

        assert agent_run_dir_var.get() is None
        asyncio.run(run_agent(_config(), "hello", run_results_dir=tmp_path / "test-var-reset-fail"))
        assert agent_run_dir_var.get() is None

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_context_var_is_set_to_per_run_subdir(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        """agent_run_dir_var must hold the per-run subdir, not the shared run_results_dir."""
        captured: list[Path | None] = []

        def capture(config, **kwargs):
            captured.append(agent_run_dir_var.get())
            return MagicMock()

        mock_create.side_effect = capture
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        rr = tmp_path / "test-var-is-rr" / "target" / "run_results"

        asyncio.run(run_agent(_config(), "hello", run_results_dir=rr))

        assert len(captured) == 1
        captured_dir = captured[0]
        assert captured_dir is not None
        # Must be a subdirectory of rr (the per-run dir), not rr itself
        assert captured_dir != rr.resolve()
        assert str(captured_dir).startswith(str(rr.resolve()))


class TestRunAgentPathInvariants:
    """run_agent must pass run_results_dir (not workspace) to create_agent_from_config."""

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_create_agent_gets_run_results_dir_kwarg_pointing_to_per_run_subdir(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
    ):
        """Kwarg name is 'run_results_dir', but its value is the per-run subdir."""
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        rr = tmp_path / "test-kwarg-name"

        asyncio.run(run_agent(_config(), "hello", run_results_dir=rr))

        mock_create.assert_called_once()
        assert "run_results_dir" in mock_create.call_args.kwargs
        assert "workspace_dir" not in mock_create.call_args.kwargs
        actual = mock_create.call_args.kwargs["run_results_dir"]
        # Value is the per-run subdir
        assert str(actual).startswith(str(rr.resolve()))

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_temp_dir_used_when_no_run_results_dir(self, mock_create, mock_stream):
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)

        asyncio.run(run_agent(_config(), "hello"))

        actual = mock_create.call_args.kwargs["run_results_dir"]
        # The per-run subdir (run_dir) is under the temp dir; "agent-factory-" must appear in its path.
        assert "agent-factory-" in str(actual)


class TestRunAgentContextBridge:
    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_agent_does_not_mirror_context_under_run_results(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
    ) -> None:
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        rr = tmp_path / "target" / "run_results"
        rr.mkdir(parents=True)
        ctx_dir = tmp_path / "target" / "context" / "local"
        ctx_dir.mkdir(parents=True)
        (ctx_dir / "probe.md").write_text("bridge-ok", encoding="utf-8")

        asyncio.run(run_agent(_config(), "hello", run_results_dir=rr))

        assert not (rr / "context").exists()
        assert (tmp_path / "target" / "context" / "local" / "probe.md").read_text(encoding="utf-8") == "bridge-ok"

    @patch("abt.core.components.stream_processor.run_agent_stream", new_callable=AsyncMock)
    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_run_agent_nonstandard_run_results_does_not_mirror_context(
        self,
        mock_create,
        mock_stream,
        tmp_path: Path,
        monkeypatch,
    ) -> None:
        mock_stream.return_value = StreamRunOutcome(True, "", "ok", False, (), 0, 0)
        ws = tmp_path / "w"
        (ws / "target" / "context" / "local").mkdir(parents=True)
        (ws / "target" / "context" / "local" / "probe.md").write_text("orphan-rr", encoding="utf-8")
        monkeypatch.setenv("AGENT_WORKSPACE_DIR", str(ws))

        rr = tmp_path / "rr_custom" / "run_results"
        rr.mkdir(parents=True)

        asyncio.run(run_agent(_config(), "hello", run_results_dir=rr))

        assert not (rr / "context").exists()
        assert (ws / "target" / "context" / "local" / "probe.md").read_text(encoding="utf-8") == "orphan-rr"


class TestHandlerRunIdCorrelation:
    """Handlers must see the same ``run_id`` the rest of the run records.

    Regression guard: ``dispatch_agent_handlers_if_configured`` must reuse the run's id; a fresh id per call
    would leave the handler-visible ``context["run_id"]`` unjoinable with ``run_results.json`` metadata or
    ``logs/abt.log``.
    """

    def test_run_id_is_threaded_into_dispatch(self) -> None:
        cfg = _config(
            name="agent_x",
            on_success=("sentinel_ref",),
            on_failure=(),
        )
        result = RunResult(ok=True, text="done", agent_name="agent_x")
        expected_run_id = "rid-20260101-abc123"

        with (
            patch(
                "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
                new_callable=AsyncMock,
                return_value=(),
            ) as mock_dispatch,
            patch(
                "abt.runtime.project_runtime.get_active_manifest",
                return_value=None,
            ),
        ):
            asyncio.run(dispatch_agent_handlers_if_configured(cfg, result, run_id=expected_run_id))
        mock_dispatch.assert_awaited_once()
        assert mock_dispatch.await_args.kwargs["run_id"] == expected_run_id
        assert mock_dispatch.await_args.kwargs["agent_name"] == "agent_x"
        assert mock_dispatch.await_args.kwargs["event"] == "on_success"

    def test_run_id_kwarg_is_required(self) -> None:
        """``run_id`` is keyword-only and must be passed — guards against
        accidental positional drift that would silently re-introduce random IDs.
        """
        sig = inspect.signature(dispatch_agent_handlers_if_configured)
        assert "run_id" in sig.parameters
        assert sig.parameters["run_id"].kind is inspect.Parameter.KEYWORD_ONLY
        assert sig.parameters["run_id"].default is inspect.Parameter.empty


class TestHandlerEscalationPreservesOriginalError:
    """A raising ``on_failure`` handler must never paint over the agent's real
    failure reason — that's the root cause the user needs to see in
    ``run_results.json`` / the CLI.
    """

    @staticmethod
    def _raising_record():
        from abt.core.handlers.records import HandlerExecutionRecord

        return HandlerExecutionRecord(
            class_name="SlackPager",
            event="on_failure",
            scope="agent",
            ok=False,
            elapsed_ms=1.0,
            error_code="E_HANDLER_FAILED",
            error_message="slack 500",
            fail_silent=False,
        )

    def test_failed_agent_run_keeps_original_error_after_handler_failure(self) -> None:
        cfg = _config(name="agent_x", on_success=(), on_failure=("ref",))
        agent_error = "Agent invocation failed: model timeout"
        failed_result = RunResult(ok=False, error=agent_error, agent_name="agent_x")

        with (
            patch(
                "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
                new_callable=AsyncMock,
                return_value=(self._raising_record(),),
            ),
            patch(
                "abt.runtime.project_runtime.get_active_manifest",
                return_value=None,
            ),
            patch(
                "abt.core.orchestrator.resolve_fail_fast",
                return_value=True,
            ),
        ):
            out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, failed_result, run_id="rid-123"))

        assert out.ok is False
        assert out.error == agent_error, "handler failure must not overwrite agent error"
        assert len(out.handler_records) == 1
        assert out.handler_records[0].class_name == "SlackPager"

    def test_successful_agent_run_still_escalates_to_handler_failure(self) -> None:
        """Companion: on the happy path, handler escalation still works as before."""
        cfg = _config(name="agent_x", on_success=("ref",), on_failure=())
        ok_result = RunResult(ok=True, text="done", agent_name="agent_x")

        with (
            patch(
                "abt.core.orchestrator.dispatch_agent_lifecycle_handlers",
                new_callable=AsyncMock,
                return_value=(self._raising_record(),),
            ),
            patch(
                "abt.runtime.project_runtime.get_active_manifest",
                return_value=None,
            ),
            patch(
                "abt.core.orchestrator.resolve_fail_fast",
                return_value=True,
            ),
        ):
            out = asyncio.run(dispatch_agent_handlers_if_configured(cfg, ok_result, run_id="rid-123"))

        assert out.ok is False
        assert "SlackPager" in out.error
        assert "slack 500" in out.error


class TestSkipHooksFlag:
    """``skip_handlers=True`` must prevent handler dispatch during ``abt test`` runs."""

    def test_run_agent_signature_has_skip_handlers(self) -> None:
        sig = inspect.signature(run_agent)
        assert "skip_handlers" in sig.parameters
        assert sig.parameters["skip_handlers"].default is False

    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_skip_handlers_prevents_dispatch(self, _mock_create, tmp_path: Path) -> None:
        """Handler dispatcher must not be called at all when skip_handlers=True."""
        stream_mock = MagicMock(spec=StreamProcessor)
        stream_mock.execute = AsyncMock(return_value=StreamRunOutcome(True, "", "ok", False, (), 10, 5))
        cfg = _config(name="agent_x", on_success=("notify",), on_failure=())

        with patch(
            "abt.core.orchestrator.dispatch_agent_handlers_if_configured",
            new_callable=AsyncMock,
        ) as mock_dispatch:
            asyncio.run(
                run_agent(
                    cfg,
                    "hello",
                    run_results_dir=tmp_path,
                    stream_processor=stream_mock,
                    skip_handlers=True,
                )
            )
            mock_dispatch.assert_not_called()

    @patch("abt.core.orchestrator.create_agent_from_config", return_value=MagicMock())
    def test_hooks_fire_normally_without_flag(self, _mock_create, tmp_path: Path) -> None:
        """Sanity check: without skip_hooks the dispatcher is still invoked."""
        stream_mock = MagicMock(spec=StreamProcessor)
        stream_mock.execute = AsyncMock(return_value=StreamRunOutcome(True, "", "ok", False, (), 10, 5))
        cfg = _config(name="agent_x", on_success=("notify",), on_failure=())

        with patch(
            "abt.core.orchestrator.dispatch_agent_handlers_if_configured",
            new_callable=AsyncMock,
            return_value=RunResult(ok=True, agent_name="agent_x"),
        ) as mock_dispatch:
            asyncio.run(
                run_agent(
                    cfg,
                    "hello",
                    run_results_dir=tmp_path,
                    stream_processor=stream_mock,
                )
            )
            mock_dispatch.assert_called_once()
