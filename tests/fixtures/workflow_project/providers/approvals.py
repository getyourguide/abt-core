"""``providers/`` example: approve/deny an ``abt.external_approvals`` request
by editing a local JSON file. No external service — for local HITL
development. ``@external_approval_for`` decorates the class directly (the
approvals runtime instantiates it itself, unlike the other groups here).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.models import ApprovalDecision, ApprovalPollResult, EmptyOptions
from abt.infra.approvals.registry import external_approval_for

if TYPE_CHECKING:
    from abt.contracts.confirmation import ConfirmationRequest


class LocalFileApprovalConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    dir: str = "target/local_approvals"


@external_approval_for("local_file")
class LocalFileExternalApproval(BaseExternalApproval):
    ConfigSchema = LocalFileApprovalConfig
    OptionsSchema = EmptyOptions

    async def post(
        self,
        req: ConfirmationRequest,
        approval_id: str,
        *,
        config: LocalFileApprovalConfig,
        options: EmptyOptions,
    ) -> dict:
        directory = Path(config.dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{approval_id}.json"
        path.write_text(
            json.dumps(
                {
                    "status": "pending",
                    "agent_name": req.agent_name,
                    "tool_name": req.tool_name,
                    "tool_args": req.tool_args,
                    "decision": None,
                    "decided_by": None,
                }
            ),
            encoding="utf-8",
        )
        return {"path": str(path)}

    async def fetch_decision(
        self,
        handle: dict,
        *,
        config: LocalFileApprovalConfig,
        options: EmptyOptions,
    ) -> ApprovalPollResult:
        data = json.loads(Path(handle["path"]).read_text(encoding="utf-8"))
        decision = data.get("decision")
        if decision not in ("approved", "denied"):
            return ApprovalPollResult.pending()
        return ApprovalPollResult.decided(
            approved=decision == "approved",
            decided_by=str(data.get("decided_by") or "local-user"),
        )

    async def update_resolved(
        self,
        handle: dict,
        decision: ApprovalDecision,
        decided_by: str,
        *,
        config: LocalFileApprovalConfig,
        options: EmptyOptions | None,
    ) -> None:
        path = Path(handle["path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        data["status"] = "resolved"
        data["resolution"] = str(decision)
        data["resolved_by"] = decided_by
        path.write_text(json.dumps(data), encoding="utf-8")
