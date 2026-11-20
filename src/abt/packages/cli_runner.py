"""Subprocess helpers for CLI-backed abt packages (e.g. abt-git-tools)."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

from abt.infra.subprocess_policy import MAX_CAPTURE_BYTES, scrubbed_env
from abt.log import get_logger
from abt.packages.tool_executors import spawn_and_collect
from abt.packages.tool_output import failed_exit_message, resolve_output_limit, truncate_tool_output

logger = get_logger(__name__)


def ensure_binary(name: str, *, path_override: str | None = None) -> str | None:
    """Return an error message if the binary is not runnable, else ``None``."""
    binary = (path_override or name).strip()
    from shutil import which

    if "/" in binary or "\\" in binary:
        path = Path(binary)
        if path.is_file() and os.access(path, os.X_OK):
            return None
        return f"{binary}: command not found"
    if which(binary):
        return None
    return f"{binary}: command not found"


def format_cli_error(
    *,
    prefix: str = "ERROR",
    message: str,
) -> str:
    return f"[{prefix}] {message}"


@dataclass(frozen=True)
class CappedResult:
    """What :func:`run_capped` saw. ``returncode`` is the command's real status, including the kill when it was stopped."""

    returncode: int
    stdout: str
    stderr: str
    #: stdout passed the cap while the command was still running, so it was stopped and the rest dropped. Read-style
    #: callers still have a useful result then; anything that needs the command to finish (a fetch) must go by
    #: ``returncode``. A command that had already exited keeps its own status and this stays ``False``.
    truncated: bool = False


def run_capped(cmd: list[str], *, timeout: float, env: dict[str, str], cwd: str | None = None) -> CappedResult:
    """Run *cmd* without a shell and with ``/dev/null`` as stdin, reading at most ``max(10 MB, output limit)`` of stdout.

    Past that the command is stopped (its process group is killed). A command that ends by itself leaves the helpers
    it detached alone. stderr keeps its last 16 KB. Raises
    ``subprocess.TimeoutExpired``.
    """
    cap = max(MAX_CAPTURE_BYTES, resolve_output_limit())
    out, err, returncode = spawn_and_collect(
        cmd, env, None, max_output=cap, scope=None, timeout=timeout, cwd=cwd, kill_on_exit=False
    )
    stdout = bytes(out.data[:cap]).decode("utf-8", errors="replace")
    if out.overflowed:
        logger.warning("%s: stdout exceeded %s bytes; the command was stopped and the rest dropped", cmd[0], cap)
        stdout += f"\n[OUTPUT CAPPED at {cap} bytes: the command was stopped, the rest is not available]"
    status = returncode if returncode is not None else -1
    return CappedResult(status, stdout, err.data.decode("utf-8", errors="replace"), out.stopped_child)


def run_argv(
    cmd: list[str],
    *,
    timeout: float,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    env_prefix: str = "ABT_TOOL",
) -> str:
    """Run *cmd* without shell; return stdout or stderr text (truncated)."""
    try:
        result = run_capped(cmd, cwd=cwd, env={**scrubbed_env(), **(env or {})}, timeout=timeout)
    except subprocess.TimeoutExpired:
        return format_cli_error(prefix="TIMEOUT", message=f"Command exceeded {timeout}s.")
    if result.returncode != 0 and not result.truncated:
        return truncate_tool_output(
            failed_exit_message(result.returncode, result.stdout, result.stderr), env_prefix=env_prefix
        )
    return truncate_tool_output(result.stdout.strip(), env_prefix=env_prefix)
