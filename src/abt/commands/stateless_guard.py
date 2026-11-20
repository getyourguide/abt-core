"""Stateless-run compatibility checks for commands and CLI."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.exceptions import AbtError
from abt.infra.approvals.bypass import resolve_approval_mode
from abt.infra.approvals.models import ApprovalMode

if TYPE_CHECKING:
    from abt.artifacts import WritableManifest
    from abt.artifacts.run_config import EntryKind
    from abt.checkpoint import CheckpointSpec

# Backends whose state lives outside the stateless scratch workspace.
_EXTERNAL_CHECKPOINT_BACKENDS = frozenset({"dynamodb", "bedrock_agentcore"})


def assert_stateless_compatible_dispatch(
    manifest: WritableManifest,
    name: str,
    project_root: str | Path,
    *,
    kind: EntryKind,
    workspace: str | Path | None = None,
    checkpoint_backend: str | None = None,
    checkpoint_ephemeral: bool = False,
) -> None:
    """Fail fast when HITL cannot resume because state lives only in scratch/memory."""
    from abt.artifacts.run_config import resolve_checkpoint_spec, resolve_entry_agent
    from abt.infra.config.settings import get_settings

    # A workflow is gated by its entry agent node's ``approvals:``.
    agent = resolve_entry_agent(manifest, name, kind=kind)
    if agent is None or agent.approvals is None:
        return

    root = Path(project_root).resolve()
    scratch = Path(workspace).expanduser().resolve() if workspace else None
    project_approvals: dict[str, Any] = manifest.project_config.approvals or {}
    agent_approvals_raw = agent.approvals
    settings = get_settings()

    enabled = bool(project_approvals.get("enabled", False))
    if settings.approvals_enabled is not None:
        enabled = settings.approvals_enabled

    mode = resolve_approval_mode(
        approvals_enabled=enabled,
        cli_bypass=None,
        env_bypass=settings.bypass_approvals,
        workflow_bypass=agent_approvals_raw.get("bypass"),
        project_bypass=project_approvals.get("bypass"),
    )
    if not enabled or mode != ApprovalMode.NORMAL:
        return

    spec = resolve_checkpoint_spec(
        manifest,
        name,
        kind=kind,
        cli_backend=checkpoint_backend,
        ephemeral=checkpoint_ephemeral,
    )
    if not _checkpoint_survives_stateless(spec, scratch=scratch, project_root=root):
        raise AbtError(
            "Stateless mode cannot resume PAUSED approval workflows when the checkpoint "
            "backend stores state in memory or the auto-deleted temp workspace "
            f"(backend={spec.backend!r}). Use an external checkpoint backend "
            "(e.g. dynamodb) or omit --ephemeral.",
            code="E_STATELESS_APPROVALS",
        )

    if not _approval_store_survives_stateless(root, project_approvals, scratch=scratch):
        raise AbtError(
            "Stateless mode cannot resume PAUSED approval workflows when the approval store "
            "is in-memory or writes under the project checkout "
            "(default sqlite at target/approvals/approvals.sqlite). Configure "
            "approvals.store.backend to dynamodb, or set approvals.store.config.path "
            "to a file outside the project target/ tree.",
            code="E_STATELESS_APPROVALS",
        )


def _checkpoint_survives_stateless(
    spec: CheckpointSpec,
    *,
    scratch: Path | None,
    project_root: Path,
) -> bool:
    backend = (spec.backend or "memory").strip().lower()
    if backend == "memory":
        return False
    if backend in _EXTERNAL_CHECKPOINT_BACKENDS:
        return True
    if backend == "sqlite":
        raw_path = spec.config.get("path")
        if not raw_path:
            # Default SQLite lives under the temp scratch workspace → deleted on exit.
            return False
        path = Path(str(raw_path)).expanduser()
        if not path.is_absolute():
            base = scratch if scratch is not None else project_root
            path = (base / path).resolve()
        else:
            path = path.resolve()
        if _path_is_under(path, project_root / "target"):
            return False
        return scratch is None or not _path_is_under(path, scratch)
    # Unknown/plugin backends: assume external unless explicitly memory-like.
    return backend not in {"memory", "inmemory", "in_memory"}


def _resolve_approval_store_path(project_root: Path, config: dict[str, Any]) -> Path:
    raw_path = config.get("path")
    if raw_path:
        path = Path(str(raw_path)).expanduser()
        if not path.is_absolute():
            path = project_root / path
    else:
        path = project_root / "target" / "approvals" / "approvals.sqlite"
    return path.resolve()


def _approval_store_survives_stateless(
    project_root: Path, project_approvals: dict[str, Any], *, scratch: Path | None
) -> bool:
    from abt.infra.approvals.store import store_spec_from_approvals

    backend, config = store_spec_from_approvals(project_approvals)
    normalized = backend.strip().lower()
    if normalized in {"memory", "inmemory", "in_memory"}:
        return False
    if normalized == "sqlite":
        path = _resolve_approval_store_path(project_root, config)
        if _path_is_under(path, project_root / "target"):
            return False
        if scratch is not None and _path_is_under(path, scratch):
            return False
    return True


def _path_is_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent.resolve())
    except ValueError:
        return False
    return True


__all__ = ["assert_stateless_compatible_dispatch"]
