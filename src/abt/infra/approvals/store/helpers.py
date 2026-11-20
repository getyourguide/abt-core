"""Shared helpers for approval store backends."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalStatus,
)

_ISO = "%Y-%m-%dT%H:%M:%S.%f"


def now() -> datetime:
    return datetime.now(tz=UTC)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.strftime(_ISO)


def parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, _ISO).replace(tzinfo=UTC)
    except ValueError:
        return None


def row_to_approval(row: dict[str, Any]) -> Approval:
    handle_raw = row.get("handle_json")
    handle: dict[str, Any] | None = json.loads(handle_raw) if handle_raw else None
    return Approval(
        approval_id=row["approval_id"],
        thread_id=row["thread_id"],
        workflow_name=row["workflow_name"],
        interrupt_id=row.get("interrupt_id") or "",
        tool_call_id=row.get("tool_call_id") or "",
        tool_name=row["tool_name"],
        tool_args_hash=row.get("tool_args_hash") or "",
        resource_name=row.get("resource_name") or "",
        resource_type=row.get("resource_type") or "",
        status=ApprovalStatus(row["status"]),
        handle=handle,
        config_nonsecret_json=row.get("config_nonsecret_json") or "{}",
        config_hash=row.get("config_hash") or "",
        prompt_index=int(row.get("prompt_index") or 0),
        created_at=parse_dt(row.get("created_at")) or now(),
        decided_at=parse_dt(row.get("decided_at")),
        decided_by=row.get("decided_by"),
        decision=ApprovalDecision(row["decision"]) if row.get("decision") else None,
    )


def canonical_config_hash(config_dict: dict[str, Any]) -> str:
    """SHA-256 over stable JSON of *config_dict* (incl. secret values)."""
    canonical = json.dumps(config_dict, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def strip_secrets(config_dict: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with ``SecretStr`` values replaced by ``"<secret>"``."""
    from pydantic import BaseModel, SecretStr

    def _walk(v: Any) -> Any:
        if isinstance(v, SecretStr):
            return "<secret>"
        if isinstance(v, BaseModel):
            return _walk(v.model_dump())
        if isinstance(v, dict):
            return {k: _walk(item) for k, item in v.items()}
        if isinstance(v, list):
            return [_walk(item) for item in v]
        if isinstance(v, tuple):
            return tuple(_walk(item) for item in v)
        if isinstance(v, set):
            return {_walk(item) for item in v}
        return v

    return {k: _walk(v) for k, v in config_dict.items()}
