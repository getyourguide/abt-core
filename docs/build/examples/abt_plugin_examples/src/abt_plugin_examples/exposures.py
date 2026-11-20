"""``abt.exposure_dispatchers`` example: append every run result to a local JSONL audit log.

Real dispatchers post to Slack/Jira/Confluence; this one just proves the
contract and gives you a genuinely useful local audit trail — one line per
dispatch, easy to `tail -f` or feed into `jq`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from abt.contracts.types import RunResult


class JsonlAuditLogDispatcher:
    def send(
        self,
        *,
        result: RunResult,
        config: dict[str, Any],
        credentials: dict[str, str],
    ) -> None:
        path = Path(str(config.get("path", "target/audit_log.jsonl")))
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"agent": result.agent_name, "ok": result.ok, "text": result.text, "error": result.error}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")


jsonl_audit_log_dispatcher = JsonlAuditLogDispatcher()

__all__ = ["JsonlAuditLogDispatcher", "jsonl_audit_log_dispatcher"]
