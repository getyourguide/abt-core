"""In-process, non-blocking subagent dispatch.

Subagents marked `mode: async` are excluded from deepagents' own `task`/`atask`
tools (see `agent_build.delegation_graph`/`agent_factory`) and routed here
instead. Dispatch uses a plain `asyncio.create_task()` — no LangGraph server,
no Agent-Protocol deployment. Two-tier state: the checkpointed
`_abt_background_tasks` dict (status/result the model can read across turns)
and a process-local registry (the live `asyncio.Task` plus its full metadata,
which cannot be checkpointed). A process restart loses the process-local
half; a `"running"` task with no live entry is reported `lost` rather than
left to hang forever.

Task ids are namespaced by the per-agent run id active at creation
(`bgtask-{run_id}-{tool_call_id}`), and each task's metadata also records the
stable id of its top-level `AbtRunner.ainvoke()` call (`invocation_id`).
`_LIVE_TASKS`/`_TASK_METADATA` are process-wide dicts, not per-invocation
ones — `check_subagent_task`/`cancel_subagent_task` match on `run_id` (a
task's own agent conversation), `drain_live_tasks` matches on `invocation_id`
(everything spawned anywhere during one invocation), so concurrent
invocations sharing this process never reap, drain, or notify about each
other's tasks.

`_TASK_METADATA` (not just the checkpointed `_abt_background_tasks` dict) is
the source of truth the tools read from. A code-interpreter's programmatic
tool call bridge (e.g. `langchain_quickjs`) invokes `tool.arun()` directly and
discards any `Command.update`, so a task started that way would otherwise be
invisible to `check_subagent_task`/`cancel_subagent_task`/the push notice.
Every tool still *also* returns a `Command` so the normal `ToolNode` path
keeps the checkpointed copy for cross-turn/compaction durability.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from typing import Any, cast

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware._utils import append_to_system_message
from deepagents.middleware.subagents import _EXCLUDED_STATE_KEYS, CompiledSubAgent
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain.tools import BaseTool, ToolRuntime, tool
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from langsmith.run_helpers import get_tracing_context, tracing_context

from abt.infra.llm.constants import START_SUBAGENT_TASK_TOOL
from abt.infra.run_identity import get_invocation_id, get_run_id
from abt.log import get_logger

logger = get_logger(__name__)

_SYSTEM_PROMPT_ADDENDUM = """You also have background subagent types available. Unlike `task`, these run \
asynchronously: `start_subagent_task` returns a `task_id` immediately without waiting for the subagent to \
finish. Keep working on other things or respond to the user, then call `check_subagent_task` later (a \
subsequent turn) to retrieve the result before finalizing anything that depends on it. Use \
`update_subagent_task` to interrupt a still-running task and restart it (same task_id) with extra \
instructions appended to the original task. Use `cancel_subagent_task` if the result is no longer needed. \
Every background task is force-stopped after a fixed timeout if nobody checks it first.

Available background subagent types:
{available_agents}"""

# Process-local registries: not part of graph state, lost on process restart.
# ponytail: two single global dicts, per-process asyncio event loop guarantees
# no concurrent-mutation races here; task ids are namespaced by run id (see
# module docstring) so concurrent invocations in one process don't collide.
_LIVE_TASKS: dict[str, asyncio.Task] = {}
_TASK_METADATA: dict[str, dict] = {}


def _task_id_for(run_id: str, tool_call_id: str) -> str:
    return f"bgtask-{run_id}-{tool_call_id}"


def compute_private_state_keys(*, state_schema: type[object], middleware: Sequence[Any]) -> frozenset[str]:
    """State keys marked ``PrivateStateAttr`` across *state_schema* and *middleware*.

    Same formula deepagents uses in ``deepagents/graph.py`` to populate
    ``SubAgentMiddleware.private_state_keys`` (graph state schema + every
    attached middleware's own ``state_schema``). Keys in the result must not
    cross the parent↔subagent boundary in either direction: abt middleware use
    private fields as control-flow flags (``run_timeout_synthesis_requested``,
    ``loop_detection_*``), and merging a subagent's flag into the
    parent would end the *parent's* run misattributed as its own.
    """
    schemas: list[type[object]] = [state_schema]
    schemas.extend(mw.state_schema for mw in middleware if getattr(mw, "state_schema", None) is not None)
    return private_state_field_names(*schemas)


def _reap_finished_tasks(checkpointed: dict) -> None:
    """Drop process-local entries for finished tasks already in a terminal status.

    ``_LIVE_TASKS`` is keyed by tool-call id and only popped on the check/cancel
    paths, so any task the model starts and then abandons (or whose status was
    flipped to ``lost``) keeps its ``asyncio.Task`` alive forever. A ``done()``
    task whose checkpointed status is no longer ``"running"`` can never be read
    again — reap it. A ``done()`` task still marked ``"running"`` is kept: its
    result is exactly what the next ``check_subagent_task`` returns.
    """
    for task_id, task in list(_LIVE_TASKS.items()):
        if not task.done():
            continue
        entry = _TASK_METADATA.get(task_id) or checkpointed.get(task_id)
        if entry is not None and entry.get("status") != "running":
            _LIVE_TASKS.pop(task_id, None)


def _subagent_tracing_context():
    current = get_tracing_context()
    merged_metadata = {**(current.get("metadata") or {}), "ls_agent_type": "subagent"}
    return tracing_context(**{**current, "metadata": merged_metadata})


async def drain_live_tasks(run_id: str | None = None) -> None:
    """Await every in-flight background subagent task to completion.

    Called once per top-level CLI invocation, right before it returns, scoped
    to that invocation's own id — draining a different, still-running
    invocation's tasks out from under it would make it report them ``lost``.
    ``run_id=None`` drains everything (used by tests and any caller outside an
    invocation context). ``asyncio.run()`` cancels any task still pending in
    its loop at shutdown — without this, a background subagent the parent
    never checked would be killed mid-flight rather than merely unread. This
    is a hard wait, not a timeout: the only sanctioned way to skip it is a
    genuine process interrupt (Ctrl-C / SIGTERM), which cancels the drain
    along with everything else.

    Scoping matches ``_TASK_METADATA[tid]["invocation_id"]``, the stable id of
    the top-level invocation recorded at task-creation time — a task's
    ``task_id`` itself is namespaced by whatever per-agent run id was active
    when `start_subagent_task` ran, which is not the same id.

    Then forgets the invocation's ``_TASK_METADATA`` entries (see :func:`_forget_invocation`),
    so the registry — scanned on every model call — doesn't grow for the life of the process.

    Repeats until no scoped task remains: a task being gathered may itself
    call ``start_subagent_task`` and register a *new* entry in ``_LIVE_TASKS``
    mid-gather (a nested/investigator subagent spawning its own background
    work). A single gather pass would return before that nested task
    finishes, leaving it to be torn down by the loop shutdown that follows.
    """
    try:
        await _drain(run_id)
    finally:
        _forget_invocation(run_id)


def _forget_invocation(run_id: str | None) -> None:
    """Drop the invocation's process-local task metadata (it holds full result strings).

    Nothing reads it after the invocation ends — a resumed thread sees its checkpointed
    ``_abt_background_tasks`` entries, and a ``running`` one with no live task reads as ``lost``.
    """
    for tid in [t for t, e in _TASK_METADATA.items() if run_id is None or e.get("invocation_id") == run_id]:
        _TASK_METADATA.pop(tid, None)
        _LIVE_TASKS.pop(tid, None)


async def _drain(run_id: str | None) -> None:
    while True:
        scoped = {
            tid: task
            for tid, task in _LIVE_TASKS.items()
            if run_id is None or _TASK_METADATA.get(tid, {}).get("invocation_id") == run_id
        }
        if not scoped:
            return
        # Tasks already `done()` may belong to a closed event loop from a prior
        # CLI invocation (each `asyncio.run()` call gets its own loop) — awaiting
        # or gathering those raises "future belongs to a different loop". Only
        # tasks still pending are guaranteed to belong to *this* loop.
        for task_id in [tid for tid, task in scoped.items() if task.done()]:
            _LIVE_TASKS.pop(task_id, None)
            scoped.pop(task_id, None)
        pending = list(scoped.items())
        if not pending:
            return
        logger.warning(
            "Draining %d in-flight background subagent task(s) before exit — the model finished without checking them: %s",
            len(pending),
            [task_id for task_id, _ in pending],
        )
        results = await asyncio.gather(*(task for _, task in pending), return_exceptions=True)
        for (task_id, _), result in zip(pending, results, strict=True):
            _LIVE_TASKS.pop(task_id, None)
            if isinstance(result, BaseException):
                logger.warning("Drained background task %s ended with an error: %s", task_id, result)
            else:
                logger.warning("Drained background task %s finished (result was never retrieved): %r", task_id, result)


class BackgroundSubagentMiddleware(AgentMiddleware):
    """Provides start/check/update/cancel tools for `mode: async` subagents."""

    def __init__(
        self,
        subagents: list[CompiledSubAgent],
        *,
        private_state_keys: frozenset[str] = frozenset(),
        timeout_seconds: float | None = 900.0,
    ) -> None:
        super().__init__()
        if not subagents:
            msg = "At least one background subagent must be specified"
            raise ValueError(msg)
        self._subagents_by_name: dict[str, CompiledSubAgent] = {s["name"]: s for s in subagents}
        #: Middleware-private state keys stripped in both directions — see
        #: :func:`compute_private_state_keys`.
        self._excluded_state_keys: frozenset[str] = frozenset(_EXCLUDED_STATE_KEYS) | private_state_keys
        #: Hard wall-clock cap per subagent run — see
        #: `abt.runtime.effective_config.resolve_subagent_timeout_seconds`.
        self._timeout_seconds = timeout_seconds

        agents_desc = "\n".join(f"- {s['name']}: {s['description']}" for s in subagents)
        self.system_prompt = _SYSTEM_PROMPT_ADDENDUM.format(available_agents=agents_desc)
        self.tools: list[BaseTool] = [
            self._build_start_tool(),
            self._build_check_tool(),
            self._build_update_tool(),
            self._build_cancel_tool(),
        ]

    def _pending_notice(self, state: dict) -> str | None:
        """Per-turn reminder, mandatory — read-only, never touches state.

        The actual status transition (``running`` -> ``success``/``error``) only
        happens inside `check_subagent_task`; this just peeks at the process-local
        `_LIVE_TASKS` registry to tell the model whether it's worth calling.
        """
        run_id = get_run_id()
        running = {tid for tid, entry in state.get("_abt_background_tasks", {}).items() if entry["status"] == "running"}
        running |= {
            tid
            for tid, entry in _TASK_METADATA.items()
            if entry["status"] == "running" and entry.get("run_id") == run_id
        }
        if not running:
            return None
        finished = [tid for tid in running if (task := _LIVE_TASKS.get(tid)) is not None and task.done()]
        still_running = [tid for tid in running if tid not in finished]
        lines = []
        if finished:
            lines.append(f"Background task(s) finished — retrieve now with check_subagent_task: {', '.join(finished)}")
        if still_running:
            lines.append(
                f"Background task(s) still running — do not finalize your response until checked: "
                f"{', '.join(still_running)}"
            )
        return "\n".join(lines)

    def wrap_model_call(self, request: ModelRequest, handler) -> ModelResponse:
        system_message = request.system_message
        if self.system_prompt is not None:
            system_message = append_to_system_message(system_message, self.system_prompt)
        notice = self._pending_notice(request.state)
        if notice is not None:
            system_message = append_to_system_message(system_message, notice)
        if system_message is request.system_message:
            return handler(request)
        return handler(request.override(system_message=system_message))

    async def awrap_model_call(self, request: ModelRequest, handler) -> ModelResponse:
        system_message = request.system_message
        if self.system_prompt is not None:
            system_message = append_to_system_message(system_message, self.system_prompt)
        notice = self._pending_notice(request.state)
        if notice is not None:
            system_message = append_to_system_message(system_message, notice)
        if system_message is request.system_message:
            return await handler(request)
        return await handler(request.override(system_message=system_message))

    def _run_subagent_coro(self, subagent, subagent_state: dict, subagent_config: RunnableConfig):
        async def _run() -> dict:
            with _subagent_tracing_context():
                coro = subagent.ainvoke(subagent_state, subagent_config)
                if self._timeout_seconds is not None:
                    return await asyncio.wait_for(coro, timeout=self._timeout_seconds)
                return await coro

        return _run()

    def _build_start_tool(self) -> BaseTool:
        subagents_by_name = self._subagents_by_name
        excluded_state_keys = self._excluded_state_keys

        async def start_subagent_task(description: str, subagent_type: str, runtime: ToolRuntime) -> str | Command:
            _reap_finished_tasks(runtime.state.get("_abt_background_tasks", {}))
            if subagent_type not in subagents_by_name:
                allowed = ", ".join(f"`{k}`" for k in subagents_by_name)
                return f"We cannot invoke subagent {subagent_type} because it does not exist, the only allowed types are {allowed}"
            if not runtime.tool_call_id:
                raise ValueError("Tool call ID is required for subagent invocation")

            subagent = subagents_by_name[subagent_type]["runnable"]
            subagent_state = {k: v for k, v in runtime.state.items() if k not in excluded_state_keys}
            subagent_state["messages"] = [HumanMessage(content=description)]
            subagent_config: RunnableConfig = {"configurable": {"ls_agent_type": "subagent"}}

            run_id = get_run_id() or "norun"
            task_id = _task_id_for(run_id, runtime.tool_call_id)
            now = time.time()
            entry = {
                "agent_name": subagent_type,
                "status": "running",
                "created_at": now,
                "last_checked_at": None,
                "last_updated_at": now,
                "result": None,
                "description": description,
                "run_id": run_id,
                "invocation_id": get_invocation_id() or run_id,
            }
            _TASK_METADATA[task_id] = entry
            _LIVE_TASKS[task_id] = asyncio.create_task(
                self._run_subagent_coro(subagent, subagent_state, subagent_config)
            )

            return Command(
                update={
                    "_abt_background_tasks": {task_id: entry},
                    "messages": [
                        ToolMessage(content=f"Started background task {task_id}", tool_call_id=runtime.tool_call_id)
                    ],
                }
            )

        return tool(
            START_SUBAGENT_TASK_TOOL,
            description=(
                "Start a background subagent. Returns immediately with a task_id — "
                "does NOT wait for the subagent to finish. Poll with check_subagent_task."
            ),
        )(start_subagent_task)

    def _build_check_tool(self) -> BaseTool:
        excluded_state_keys = self._excluded_state_keys

        def _extract_content(result: dict) -> str:
            structured = result.get("structured_response")
            if structured is not None:
                if hasattr(structured, "model_dump_json"):
                    return cast(str, structured.model_dump_json())
                return str(structured)
            for msg in reversed(result.get("messages", [])):
                if isinstance(msg, AIMessage):
                    raw = msg.text if hasattr(msg, "text") else msg.content
                    text = raw.rstrip() if isinstance(raw, str) else ""
                    if text:
                        return text
            return ""

        async def check_subagent_task(task_id: str, runtime: ToolRuntime) -> str | Command:
            if not runtime.tool_call_id:
                raise ValueError("Tool call ID is required for subagent invocation")
            tasks = runtime.state.get("_abt_background_tasks", {})
            _reap_finished_tasks(tasks)
            entry = _TASK_METADATA.get(task_id) or tasks.get(task_id)
            if entry is None:
                return f"No such task_id: {task_id}"
            now = time.time()
            entry = {**entry, "last_checked_at": now}
            _TASK_METADATA[task_id] = entry

            if entry["status"] != "running":
                return Command(
                    update={
                        "_abt_background_tasks": {task_id: entry},
                        "messages": [
                            ToolMessage(
                                content=f"Task {task_id} ({entry['agent_name']}): {entry['status']} — {entry.get('result') or ''}",
                                tool_call_id=runtime.tool_call_id,
                            )
                        ],
                    }
                )

            live = _LIVE_TASKS.get(task_id)
            if live is None:
                entry = {**entry, "status": "lost", "last_updated_at": now}
                _TASK_METADATA[task_id] = entry
                return Command(
                    update={
                        "_abt_background_tasks": {task_id: entry},
                        "messages": [
                            ToolMessage(
                                content=f"Task {task_id} is lost (process restarted mid-flight) — retry the work.",
                                tool_call_id=runtime.tool_call_id,
                            )
                        ],
                    }
                )
            if not live.done():
                return f"Task {task_id} ({entry['agent_name']}) is still running."

            try:
                result = live.result()
            except TimeoutError as exc:
                entry = {
                    **entry,
                    "status": "timeout",
                    "result": str(exc) or "hard timeout exceeded",
                    "last_updated_at": now,
                }
                _TASK_METADATA[task_id] = entry
                return Command(
                    update={
                        "_abt_background_tasks": {task_id: entry},
                        "messages": [
                            ToolMessage(
                                content=f"Task {task_id} timed out: {entry['result']}",
                                tool_call_id=runtime.tool_call_id,
                            )
                        ],
                    }
                )
            except Exception as exc:
                entry = {**entry, "status": "error", "result": str(exc), "last_updated_at": now}
                _TASK_METADATA[task_id] = entry
                return Command(
                    update={
                        "_abt_background_tasks": {task_id: entry},
                        "messages": [
                            ToolMessage(content=f"Task {task_id} failed: {exc}", tool_call_id=runtime.tool_call_id)
                        ],
                    }
                )
            finally:
                _LIVE_TASKS.pop(task_id, None)

            content = _extract_content(result)
            state_update = {k: v for k, v in result.items() if k not in excluded_state_keys}
            entry = {**entry, "status": "success", "result": content, "last_updated_at": now}
            _TASK_METADATA[task_id] = entry
            return Command(
                update={
                    **state_update,
                    "_abt_background_tasks": {task_id: entry},
                    "messages": [ToolMessage(content=content, tool_call_id=runtime.tool_call_id)],
                }
            )

        return tool(
            "check_subagent_task",
            description="Non-blocking poll for a background subagent task started with start_subagent_task.",
        )(check_subagent_task)

    def _build_update_tool(self) -> BaseTool:
        subagents_by_name = self._subagents_by_name
        excluded_state_keys = self._excluded_state_keys

        async def update_subagent_task(
            task_id: str, additional_instructions: str, runtime: ToolRuntime
        ) -> str | Command:
            if not runtime.tool_call_id:
                raise ValueError("Tool call ID is required for subagent invocation")
            tasks = runtime.state.get("_abt_background_tasks", {})
            _reap_finished_tasks(tasks)
            entry = _TASK_METADATA.get(task_id) or tasks.get(task_id)
            if entry is None:
                return f"No such task_id: {task_id}"
            if entry["status"] != "running":
                return f"Task {task_id} ({entry['agent_name']}) is not running (status={entry['status']}) — start a new task instead."

            subagent_type = entry["agent_name"]
            if subagent_type not in subagents_by_name:
                return f"Subagent type {subagent_type} for task {task_id} is no longer available."

            live = _LIVE_TASKS.pop(task_id, None)
            if live is not None:
                live.cancel()

            combined_description = f"{entry['description']}\n\nAdditional instructions: {additional_instructions}"
            subagent = subagents_by_name[subagent_type]["runnable"]
            subagent_state = {k: v for k, v in runtime.state.items() if k not in excluded_state_keys}
            subagent_state["messages"] = [HumanMessage(content=combined_description)]
            subagent_config: RunnableConfig = {"configurable": {"ls_agent_type": "subagent"}}

            _LIVE_TASKS[task_id] = asyncio.create_task(
                self._run_subagent_coro(subagent, subagent_state, subagent_config)
            )
            now = time.time()
            entry = {
                **entry,
                "description": combined_description,
                "result": None,
                "last_updated_at": now,
                # A task entry restored via `tasks.get(task_id)` above may lack this field;
                # stamp it so the restarted task is still matched by `drain_live_tasks`
                # instead of being cancelled at `asyncio.run()` shutdown.
                "invocation_id": entry.get("invocation_id") or get_invocation_id() or entry.get("run_id"),
            }
            _TASK_METADATA[task_id] = entry

            return Command(
                update={
                    "_abt_background_tasks": {task_id: entry},
                    "messages": [
                        ToolMessage(
                            content=f"Updated task {task_id} with new instructions; still running.",
                            tool_call_id=runtime.tool_call_id,
                        )
                    ],
                }
            )

        return tool(
            "update_subagent_task",
            description=(
                "Interrupt a running background subagent and restart it — same task_id — with "
                "additional_instructions appended to its original task."
            ),
        )(update_subagent_task)

    def _build_cancel_tool(self) -> BaseTool:
        # `async def` (like the other tools): `Task.cancel()` is not
        # thread-safe, and a sync tool body is dispatched via
        # `run_in_executor`, off the event-loop thread that owns the task.
        async def cancel_subagent_task(task_id: str, runtime: ToolRuntime) -> str | Command:
            if not runtime.tool_call_id:
                raise ValueError("Tool call ID is required for subagent invocation")
            tasks = runtime.state.get("_abt_background_tasks", {})
            _reap_finished_tasks(tasks)
            live = _LIVE_TASKS.pop(task_id, None)
            if live is not None:
                live.cancel()
            entry = _TASK_METADATA.get(task_id) or tasks.get(
                task_id, {"agent_name": "unknown", "created_at": time.time()}
            )
            entry = {**entry, "status": "cancelled", "result": None, "last_updated_at": time.time()}
            _TASK_METADATA[task_id] = entry
            return Command(
                update={
                    "_abt_background_tasks": {task_id: entry},
                    "messages": [ToolMessage(content=f"Cancelled task {task_id}", tool_call_id=runtime.tool_call_id)],
                }
            )

        return tool(
            "cancel_subagent_task",
            description="Cancel a running background subagent task.",
        )(cancel_subagent_task)
