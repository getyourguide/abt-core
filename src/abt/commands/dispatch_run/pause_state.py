"""Where a paused workflow walk stood, so the approval-resume dispatch can replay it exactly.

Written when a node pauses for approval (``execute_workflow(on_pause=...)``), read by the next
dispatch on the same approval thread, cleared once a resumed dispatch no longer pauses.

Stored in the workflow's **checkpoint backend**, under its own thread
(``abt-workflow-pause::<approval thread>``) — the same durable store the paused node's own
LangGraph state lives in, so it survives exactly when a resume is possible at all: across a
``--stateless`` temp workspace being deleted, or a different watch worker/pod picking up the
approval. A ``target/`` file would not.

The payload is the executor's ordered completion log (one entry per node *execution*, so a
pause inside a cycle replays every earlier iteration too — see
:func:`~abt.core.orchestrator.workflow_executor.execute_workflow`).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.contracts.types import RunResult, RunStop
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.checkpoint.spec import CheckpointSpec

logger = get_logger(__name__)

_FIELDS = ("ok", "text", "structured", "agent_name", "warning", "run_id", "workspace_run_id", "exposures_withheld")
_CHANNEL = "abt_workflow_pause"


def _result_to_fields(result: RunResult) -> dict[str, Any]:
    fields = {f: getattr(result, f) for f in _FIELDS}
    fields["stop"] = (
        {"kind": result.stop.kind, "detector": result.stop.detector, "reason": result.stop.reason}
        if result.stop
        else None
    )
    return fields


def _result_from_fields(fields: dict[str, Any]) -> RunResult:
    # A resumed downstream agent must still be told its upstream was stopped.
    stop = fields.get("stop")
    return RunResult(
        **{f: v for f, v in fields.items() if f in _FIELDS},
        stop=RunStop(**{k: str(stop.get(k, "")) for k in ("kind", "detector", "reason")}) if stop else None,
    )


@dataclass(frozen=True, slots=True)
class WorkflowPause:
    paused_node: str
    #: ``(node, result)`` per completed node execution, in walk order.
    completions: list[tuple[str, RunResult]]


@dataclass(frozen=True, slots=True)
class WorkflowPauseStore:
    """Pause state for one approval thread, kept in *spec*'s checkpoint backend."""

    spec: CheckpointSpec
    workspace_dir: Path | None
    approval_thread_id: str

    async def save(self, *, workflow: str, paused_node: str, completions: list[tuple[str, RunResult]]) -> None:
        await self._put(
            {
                "workflow": workflow,
                "paused_node": paused_node,
                "completions": [[node, _result_to_fields(r)] for node, r in completions],
            }
        )

    async def load(self, *, workflow: str) -> WorkflowPause | None:
        """The saved pause for *workflow*, or ``None`` (none saved, cleared, or another workflow's)."""
        raw = await self._get()
        if not isinstance(raw, dict) or raw.get("workflow") != workflow or not raw.get("paused_node"):
            return None
        completions = [(str(node), _result_from_fields(fields)) for node, fields in raw.get("completions", [])]
        return WorkflowPause(paused_node=str(raw["paused_node"]), completions=completions)

    async def clear(self) -> None:
        """Tombstone the saved pause (a newer, empty checkpoint) — portable across every saver."""
        await self._put(None)

    # -- checkpoint plumbing ------------------------------------------------------------------

    def _configurable(self, backend: Any) -> dict[str, Any]:
        thread_id = f"abt-workflow-pause::{self.approval_thread_id}"
        normalizer = getattr(backend, "normalize_thread_id", None)
        if normalizer is not None:
            thread_id = normalizer(thread_id)
        return {"thread_id": thread_id, "checkpoint_ns": "", **backend.extra_configurable(self.spec.config)}

    async def _put(self, payload: dict[str, Any] | None) -> None:
        from langgraph.checkpoint.base import empty_checkpoint

        from abt.checkpoint import get_backend

        backend = get_backend(self.spec.backend)
        async with backend.build(spec_config=self.spec.config, workspace_dir=self.workspace_dir) as saver:
            checkpoint = empty_checkpoint()
            version = saver.get_next_version(None, None)
            checkpoint["channel_values"] = {_CHANNEL: payload}
            checkpoint["channel_versions"] = {_CHANNEL: version}
            await saver.aput(
                {"configurable": self._configurable(backend)},
                checkpoint,
                {"source": "update", "step": -1, "parents": {}},
                {_CHANNEL: version},
            )

    async def _get(self) -> Any:
        from abt.checkpoint import get_backend

        backend = get_backend(self.spec.backend)
        async with backend.build(spec_config=self.spec.config, workspace_dir=self.workspace_dir) as saver:
            found = await saver.aget_tuple({"configurable": self._configurable(backend)})
        if found is None:
            return None
        return found.checkpoint.get("channel_values", {}).get(_CHANNEL)
