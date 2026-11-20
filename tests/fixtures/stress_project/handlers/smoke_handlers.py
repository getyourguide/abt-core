"""Smoke-project handlers — file-writing audit + async notifier + project counter.

These are the handlers discovered by the ``stress_project`` fixture under
``paths.handlers``. They exercise the full runtime dispatch workflow end-to-end:

- :class:`SmokeAuditHandler` is synchronous and writes a JSON audit line per
  invocation. Matches the "datadog-metric" pattern most users will reach for.
- :class:`SmokeAsyncNotifyHandler` is asynchronous — exercises the
  ``asyncio.wait_for`` + coroutine branch in the dispatcher.
- :class:`SmokeRunCountHandler` is the ``config.handlers.agent_defaults`` handler; it
  proves that project-level defaults merge on top of frontmatter and run on
  every agent success.

All three read their output directory from the ``ABT_SMOKE_HANDLER_OUTPUT_DIR``
env var (falling back to ``<workspace>/target/smoke_handlers`` via
:func:`abt.contracts.workspace.resolve_workspace_target_dir`) so ``handlers_smoke.py``
can assert against their artifacts in a hermetic tmp workspace.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from abt.sdk import Handler


def _output_dir() -> Path:
    """Resolve the shared handler artifact directory (env override wins)."""
    raw = os.environ.get("ABT_SMOKE_HANDLER_OUTPUT_DIR", "").strip()
    if raw:
        path = Path(raw).expanduser()
    else:
        from abt.contracts.workspace import resolve_workspace_target_dir

        root = os.environ.get("ABT_PROJECT_ROOT", ".")
        path = resolve_workspace_target_dir(project_root=root) / "smoke_handlers"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    """Append *payload* as a single JSON line — the universal audit-sink shape."""
    line = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


class SmokeAuditHandler(Handler):
    """Write one audit record per invocation to ``<out>/audit.jsonl``.

    Matches the typical "ship an event to Datadog / an audit lake" shape: one
    structured line per fire, capturing scope + agent/workflow + status +
    elapsed time. Body is intentionally tiny so handler-timeout tests (5 s) have
    no chance of flaking.
    """

    timeout_seconds: float | None = 5.0
    fail_silent: bool = True

    def __init__(self, label: str = "audit", level: str = "info") -> None:
        self.label = label
        self.level = level

    def run(self, **context: Any) -> None:
        api = context["abt"]
        payload = {
            "label": self.label,
            "level": self.level,
            "event": context.get("event"),
            "scope": context.get("scope"),
            "agent_name": context.get("agent_name"),
            "workflow_name": context.get("workflow_name"),
            "run_id": context.get("run_id"),
            "status": context.get("status"),
            "elapsed_seconds": context.get("elapsed_seconds"),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        _append_jsonl(_output_dir() / "audit.jsonl", payload)
        msg = f"SmokeAuditHandler wrote audit label={self.label} scope={payload['scope']}"
        if self.level == "warning":
            api.log.warning(msg)
        else:
            api.log.info(msg)


class SmokeAsyncNotifyHandler(Handler):
    """Async handler that writes a "notification" record after yielding once.

    The ``await asyncio.sleep(0)`` yields control back to the event loop, so a
    smoke run confirms that async handlers are scheduled on the same loop as the
    parent run without blocking.
    """

    timeout_seconds: float | None = 5.0
    fail_silent: bool = True

    def __init__(self, channel: str = "#smoke") -> None:
        self.channel = channel

    async def run(self, **context: Any) -> None:
        api = context["abt"]
        await asyncio.sleep(0)
        payload = {
            "channel": self.channel,
            "event": context.get("event"),
            "scope": context.get("scope"),
            "agent_name": context.get("agent_name"),
            "workflow_name": context.get("workflow_name"),
            "run_id": context.get("run_id"),
            "timestamp": datetime.now(UTC).isoformat(),
        }
        _append_jsonl(_output_dir() / "notify.jsonl", payload)
        api.log.info(f"SmokeAsyncNotifyHandler wrote notify channel={self.channel}")


class SmokeRunCountHandler(Handler):
    """Project-default handler — bumps a process-local counter + persists a total.

    Wired via ``config.handlers.agent_defaults.on_success`` in :file:`abt.yaml` so
    every successful agent run increments ``<out>/run_count.json`` (atomic
    write, no-op on workflow/run lifecycle events). Demonstrates merge
    precedence: the handler fires *before* any frontmatter-declared handlers.
    """

    fail_silent: bool = True
    _lock: threading.Lock = threading.Lock()
    _counter: int = 0

    def run(self, **context: Any) -> None:
        if context.get("scope") != "agent":
            return
        with type(self)._lock:
            type(self)._counter += 1
            current = type(self)._counter
        out = _output_dir() / "run_count.json"
        out.write_text(
            json.dumps({"agent_success_count": current}, indent=2),
            encoding="utf-8",
        )
        context["abt"].log.debug(f"SmokeRunCountHandler count={current}")


class HelloWorldHandler(Handler):
    """Minimal demo handler: prints ``hello world`` + a snapshot of abt runtime metadata.

    Wire this into any agent's ``on_success`` to visually confirm the handler
    workflow is firing. It prints to stdout (so you see it under ``abt run``)
    *and* logs the same line through ``abt.log.info`` (so it also lands in
    ``logs/abt.log`` via the redacting formatter).

    Metadata surfaced (all sourced from the :class:`abt.sdk.HandlerContext`):
    scope, event, agent / workflow name, status, run_id, elapsed_seconds,
    token_usage.
    """

    timeout_seconds: float | None = 5.0
    fail_silent: bool = True

    def __init__(self, greeting: str = "hello world") -> None:
        self.greeting = greeting

    def run(self, **context: Any) -> None:
        api = context["abt"]
        target = context.get("agent_name") or context.get("workflow_name") or "run"
        banner = (
            f"[HelloWorldHandler] {self.greeting}! "
            f"scope={context.get('scope')} "
            f"event={context.get('event')} "
            f"target={target} "
            f"status={context.get('status')} "
            f"run_id={context.get('run_id')} "
            f"elapsed_seconds={context.get('elapsed_seconds')} "
            f"token_usage={context.get('token_usage') or {}}"
        )
        print(banner, flush=True)
        api.log.info(banner)


class SmokeBoomHandler(Handler):
    """Handler that deliberately raises — exercises failure-isolation path.

    With the default ``fail_silent=True`` the parent run stays green and the
    failure shows up as one :class:`HandlerExecutionRecord` with ``ok=False`` in
    ``run_results.json``. Flip ``ABT_HANDLERS_FAIL_FAST=1`` or pass
    ``--fail-on-handler-error`` to see it escalate to an ``E_HANDLER_FAILED``
    parent-run failure.
    """

    timeout_seconds: float | None = 5.0
    fail_silent: bool = True

    def __init__(self, message: str = "smoke boom") -> None:
        self.message = message

    def run(self, **context: Any) -> None:
        context["abt"].log.warning(f"SmokeBoomHandler about to raise ({self.message})")
        raise RuntimeError(self.message)
