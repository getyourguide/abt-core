"""CLI helpers for ``--stateless`` runs and invocation flag scope."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from abt.commands.flags import invocation_flags_scope, require_invocation_flags
from abt.infra.stateless_run import stateless_invocation


@contextmanager
def cli_stateless_scope(
    *,
    project_root: str,
    workspace: str | None,
    command: str,
    cli_overrides: dict[str, Any] | None = None,
) -> Iterator[str | None]:
    """Yield the workspace path bootstrap/run commands should use."""
    with invocation_flags_scope(project_root=project_root, command=command, cli=cli_overrides):
        flags = require_invocation_flags()
        with stateless_invocation(
            project_root=project_root,
            workspace=workspace,
            stateless=flags.stateless,
        ) as exec_ws:
            yield exec_ws


__all__ = ["cli_stateless_scope"]
