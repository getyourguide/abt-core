"""Shared tool output limits and truncation (SDK and CLI-backed tools)."""

from __future__ import annotations

import functools
import hashlib
import os
from pathlib import Path

from abt.infra.io.private_dir import per_user_private_dir
from abt.log import get_logger

logger = get_logger(__name__)

_DEFAULT_OUTPUT_BYTES = 500_000


def resolve_output_limit(*, default: int | None = None) -> int:
    """Return the output cap in bytes: ``ABT_TOOL_MAX_OUTPUT_BYTES``, else *default*, else 500 KB."""
    raw = os.environ.get("ABT_TOOL_MAX_OUTPUT_BYTES")
    if raw not in (None, ""):
        try:
            return max(1, int(raw))
        except ValueError:
            logger.warning("ABT_TOOL_MAX_OUTPUT_BYTES=%r is not a valid integer; ignoring", raw)
    return default or _DEFAULT_OUTPUT_BYTES


SAVED_OUTPUT_DIRNAME = "abt_tool_output"


def _save_full_output(text: str, *, env_prefix: str, save_dir: Path | None = None) -> Path:
    """Persist the untruncated *text* to disk so nothing is permanently lost to truncation.

    Keyed by content hash (not a timestamp) so repeated identical truncated outputs within a
    session dedupe onto the same file instead of piling up.

    *save_dir* overrides the default system-temp location. Repo-scoped callers pass a directory
    inside the cloned repo so the saved file is reachable by the repo-relative tools the agent
    already has (see :func:`truncate_tool_output`).
    """
    out_dir = save_dir if save_dir is not None else _private_temp_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
    path = out_dir / f"{env_prefix.lower()}_{digest}.txt"
    # O_EXCL|O_NOFOLLOW: never write through a symlink planted at the predictable name; 0o600 keeps the
    # output (Jira/Slack/Databricks content) unreadable to other local users on a shared /tmp.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return path
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


@functools.cache
def _private_temp_dir() -> Path:
    """This user's output dir under the system temp, or a fresh private one if it is not ours alone.

    Fixed for the process: when the per-user name is refused (planted symlink, loose permissions) every
    truncation would otherwise get its own new directory, with no dedupe and nothing reused.
    """
    return per_user_private_dir(SAVED_OUTPUT_DIRNAME)


def _recovery_hint(saved: Path, rel_root: Path | None) -> str:
    """Describe where the full output went, in terms the caller's agent can act on.

    Without *rel_root* the only honest thing to report is an absolute path. That path is NOT
    reachable from a repo-scoped tool (absolute paths are rejected by the git/gh command
    validator, and the system temp dir is not a mounted filesystem route), so the hint stays
    deliberately passive — narrowing the query is the only recovery available.

    With *rel_root* (a cloned repo root) the saved file sits inside the repo, so the hint names
    the repo-relative path and the tools that accept one. That is the difference between a
    recoverable truncation and a silent dead end.

    The suggested calls spell out every required argument, ``repo_name`` included. A hint that
    an agent has to correct before it runs is a hint that gets abandoned for a second guess at
    the original query, which is the failure this whole path exists to prevent. ``rel_root`` is
    the repo directory and its name is the ``repo_name`` the tools expect (``resolve_repo_dir``
    builds it as ``repos_root / repo_name``).
    """
    if rel_root is None:
        return f"full output saved to {saved} -- narrow your search or add filters"
    try:
        rel = saved.relative_to(rel_root)
    except ValueError:
        return f"full output saved to {saved} -- narrow your search or add filters"
    call_args = f"repo_name='{rel_root.name}', path='{rel}'"
    return (
        f"full output saved in this repo at {rel} -- recover it with "
        f"git_file_read({call_args}) (add start_line to page through it) or "
        f"git_repo_search(pattern=..., {call_args})"
    )


def truncate_tool_output(
    text: str,
    *,
    env_prefix: str = "ABT_TOOL",
    save_dir: Path | None = None,
    rel_root: Path | None = None,
    default_limit: int | None = None,
) -> str:
    """Truncate *text* per :func:`resolve_output_limit`.

    *default_limit* is the cap when ``ABT_TOOL_MAX_OUTPUT_BYTES`` is unset, for tools whose results are
    read by a model and so must stay well under the 500 KB generic default.

    *env_prefix* only names the saved full-output file (``<prefix>_<digest>.txt``) after the calling tool family.

    The full, untruncated text is always saved to disk first — truncation only caps what comes
    back in the tool-call response, never what's recoverable. The saved path is appended to the
    marker so a follow-up file read can retrieve everything that was cut.

    Truncation is logged at warning level: a silent cap is indistinguishable from a complete
    answer downstream, and an agent that loses the tail of a diff will happily reason from the
    head and report reduced confidence instead of an error. The log line is the only signal
    that the cap — not the data — shaped the conclusion.
    """
    limit = resolve_output_limit(default=default_limit)
    measured = text.encode("utf-8", errors="replace")
    if len(measured) <= limit:
        return text
    saved = _save_full_output(text, env_prefix=env_prefix, save_dir=save_dir)
    logger.warning(
        "tool output truncated: %s of %s bytes returned (%s%% dropped), full output saved to %s",
        limit,
        len(measured),
        round(100 * (1 - limit / len(measured))),
        saved,
    )
    head = measured[:limit].decode("utf-8", errors="replace")
    return f"{head}\n[OUTPUT TRUNCATED at {limit} bytes -- {_recovery_hint(saved, rel_root)}]"


def with_env_hint(message: str) -> str:
    """Add the environment hint to a ``gh`` error that reads like a missing login.

    gh finds a keyring or credential-helper login through host variables abt does not pass on by default
    (``GH_ENTERPRISE_TOKEN``, a helper's own settings, ...); naming them in ``ABT_TOOL_ENV_PASSTHROUGH`` hands them over.
    """
    lowered = message.lower()
    if "gh auth login" not in lowered and "not logged" not in lowered:
        return message
    return (
        f"{message}\n[HINT] gh may be logged in through variables abt does not pass to tools. "
        "Name them in ABT_TOOL_ENV_PASSTHROUGH (comma-separated), for example GH_ENTERPRISE_TOKEN."
    )


def failed_exit_message(returncode: int, stdout: str | None, stderr: str | None) -> str:
    """Tool-result text for a command that exited non-zero.

    Always non-empty and ``[ERROR]``-marked, so a failure can never be read as a success: an empty
    result would let a silent failure pass for a success, and write tools turn an empty result into
    a success message. Stderr wins over stdout, but a blank stderr must not hide real stdout.
    """
    output = (stderr or "").strip() or (stdout or "").strip()
    if not output:
        return f"[ERROR] Command failed (exit {returncode}) with no output."
    if output.startswith("[ERROR]"):
        return output
    return f"[ERROR] Command failed (exit {returncode}):\n{output}"


def ok_if_silent(output: str, message: str) -> str:
    """Return *output*, or ``[OK] <message>`` when a write command succeeded without printing.

    Git and ``gh`` confirm on stderr, so a successful mutation has an empty stdout. An empty tool
    result tells the model nothing (it cannot tell "done" from "did nothing", and a retry would
    repeat the write) and is rejected by some providers. Only call this on a result that has
    already been through :func:`failed_exit_message` — a failure is never empty, so an empty
    *output* here really is a success.
    """
    return output if output.strip() else f"[OK] {message}"
