"""Persist ``run_results.json`` and optional conversation JSON artifacts."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import orjson

from abt.core.components.types import FrozenRunGuardrailSummary, RunResult
from abt.infra.io.path_sanitize import safe_path_segment, safe_unicode_filename_stem
from abt.infra.redaction import redact_payload
from abt.log import get_logger

logger = get_logger(__name__)

_ORJSON_INDENT = orjson.OPT_INDENT_2


def _dump_json_file(payload: dict[str, Any]) -> str:
    """Serialize *payload* as pretty JSON with one redaction pass (C9).

    ``run_results.json`` / ``dag_summary.json`` / conversation snapshots all funnel
    through this helper so secret-looking dict keys and in-string tokens
    (``Bearer``, ``ghp_…``, ``xoxb-…``) are masked before anything lands on
    disk.
    """
    safe = redact_payload(payload)
    return orjson.dumps(safe, option=_ORJSON_INDENT).decode("utf-8") + "\n"


def _guardrails_to_jsonable(summary: FrozenRunGuardrailSummary) -> dict[str, Any]:
    return {
        "model_calls": summary.model_calls,
        "thread_chars_peak": summary.thread_chars_peak,
        "middleware_warning": summary.middleware_warning,
        "loop_events": [
            {"detector": event.detector, "level": event.level, "tool": event.tool} for event in summary.loop_events
        ],
        "tools_used_count": summary.tools_used_count,
    }


def run_result_to_jsonable(result: RunResult) -> dict[str, Any]:
    """Serialize a :class:`RunResult` including nested ``dep_results`` and chain totals.

    Chain totals are computed bottom-up so serialization stays O(n) in tree size (avoids
    recomputing recursive totals via properties at every node).
    """
    dep_json = [run_result_to_jsonable(d) for d in result.dep_results]
    tot_in = result.input_tokens + sum(d["total_input_tokens"] for d in dep_json)
    tot_out = result.output_tokens + sum(d["total_output_tokens"] for d in dep_json)
    payload: dict[str, Any] = {
        "ok": result.ok,
        "text": result.text,
        "footnote": result.footnote,
        "error": result.error,
        "warning": result.warning,
        "stop": (
            {"kind": result.stop.kind, "detector": result.stop.detector, "reason": result.stop.reason}
            if result.stop
            else None
        ),
        "tools_used": list(result.tools_used),
        "skills_used": list(result.skills_used),
        "agents_used": list(result.agents_used),
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "structured": result.structured,
        "agent_name": result.agent_name,
        "elapsed_seconds": round(result.elapsed_seconds, 6),
        "dep_results": dep_json,
        "total_input_tokens": tot_in,
        "total_output_tokens": tot_out,
        "handlers": [
            {
                "class_name": h.class_name,
                "event": h.event,
                "scope": h.scope,
                "ok": h.ok,
                "elapsed_ms": h.elapsed_ms,
                "error_code": h.error_code,
                "error_message": h.error_message,
                "source": h.source,
            }
            for h in result.handler_records
        ],
    }
    if result.guardrails is not None:
        payload["guardrails"] = _guardrails_to_jsonable(result.guardrails)
    elif result.warning:
        payload["guardrails"] = {"middleware_warning": result.warning}
    return payload


def _dag_summary_rows_and_chain_totals(result: RunResult) -> tuple[list[dict[str, Any]], int, int]:
    """One post-order walk: agent rows in execution order plus chain token totals."""
    rows: list[dict[str, Any]] = []
    chain_in = result.input_tokens
    chain_out = result.output_tokens
    for child in result.dep_results:
        child_rows, cin, cout = _dag_summary_rows_and_chain_totals(child)
        rows.extend(child_rows)
        chain_in += cin
        chain_out += cout
    rows.append(
        {
            "name": result.agent_name or "(unknown)",
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "ok": result.ok,
            "elapsed_s": round(result.elapsed_seconds, 6),
        }
    )
    return rows, chain_in, chain_out


def dag_summary_rows(result: RunResult) -> list[dict[str, Any]]:
    """Flatten dependency tree in execution order (upstream leaves first, then each head)."""
    rows, _, _ = _dag_summary_rows_and_chain_totals(result)
    return rows


def write_dag_summary_json(
    run_results_dir: Path,
    *,
    run_id: str,
    head_agent: str,
    result: RunResult,
) -> Path:
    agents, tot_in, tot_out = _dag_summary_rows_and_chain_totals(result)
    payload = {
        "run_id": run_id,
        "head_agent": head_agent,
        "agents": agents,
        "total_input_tokens": tot_in,
        "total_output_tokens": tot_out,
    }
    target = run_results_dir / "dag_summary.json"
    target.write_text(_dump_json_file(payload), encoding="utf-8")
    return target


def should_write_conversation_artifacts() -> bool:
    from abt.infra.config.settings import get_settings

    return get_settings().write_conversation_artifacts


def write_run_results_artifact(
    run_results_dir: Path,
    agent_name: str,
    result: RunResult,
    started_at: float,
    *,
    run_id: str,
) -> Path:
    payload = {
        "metadata": {
            "run_id": run_id,
            "agent_name": agent_name,
            "generated_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(time.monotonic() - started_at, 6),
        },
        "result": run_result_to_jsonable(result),
    }
    target = run_results_dir / "run_results.json"
    target.write_text(_dump_json_file(payload), encoding="utf-8")
    return target


def write_conversation_artifact(
    *,
    workspace_dir: Path,
    run_id: str,
    agent_name: str,
    prompt: str,
    result: RunResult,
    started_at: float,
    model_id: str | None,
) -> None:
    """Persist one turn under ``target/conversations/<run_id>/<agent>.json``."""
    safe_agent = safe_unicode_filename_stem(agent_name.replace("/", "_"))
    safe_run_id = safe_path_segment(run_id)
    out_dir = (workspace_dir / "target" / "conversations" / safe_run_id).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "v1",
        "metadata": {
            "run_id": safe_run_id,
            "agent_name": agent_name,
            "generated_at": datetime.now(UTC).isoformat(),
            "elapsed_seconds": round(time.monotonic() - started_at, 6),
            "model_id": model_id,
            "parent_run_id": None,
        },
        "prompt": prompt,
        "output": result.text,
        "ok": result.ok,
        "error": result.error,
        "token_usage": {
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "total_input_tokens": result.total_input_tokens,
            "total_output_tokens": result.total_output_tokens,
        },
    }
    path = out_dir / f"{safe_agent}.json"
    path.write_text(_dump_json_file(payload), encoding="utf-8")
    logger.debug("[ARTIFACT] wrote conversation artifact to %s", path)


class ArtifactWriter:
    """Writes run metadata and conversation snapshots for one invocation."""

    def write_artifacts(
        self,
        *,
        run_results_dir: Path,
        workspace_dir: Path,
        run_id: str,
        agent_name: str,
        prompt: str,
        result: RunResult,
        started_at: float,
        model_id: str | None,
        write_run_result_json: bool,
        announce: bool = True,
    ) -> None:
        """Write the run artifacts; *announce* False logs the paths at DEBUG (a later write supersedes them)."""
        level = logging.INFO if announce else logging.DEBUG
        if write_run_result_json:
            try:
                target = write_run_results_artifact(run_results_dir, agent_name, result, started_at, run_id=run_id)
                logger.log(level, "[ARTIFACT] wrote run_results.json to %s", target)
            except Exception:
                logger.exception("Failed to write run_results.json")
            try:
                target = write_dag_summary_json(
                    run_results_dir,
                    run_id=run_id,
                    head_agent=agent_name,
                    result=result,
                )
                logger.log(level, "[ARTIFACT] wrote dag_summary.json to %s", target)
            except Exception:
                logger.exception("Failed to write dag_summary.json")
            if should_write_conversation_artifacts():
                try:
                    write_conversation_artifact(
                        workspace_dir=workspace_dir,
                        run_id=run_id,
                        agent_name=agent_name,
                        prompt=prompt,
                        result=result,
                        started_at=started_at,
                        model_id=model_id,
                    )
                except Exception:
                    logger.exception("Failed to write conversation artifact")
