"""Re-export shared execution helpers from abt.packages.tool_exec."""

from abt.packages.tool_exec import (
    EXEC_TIMEOUT,
    allowed_commands,
    deepen_clone,
    is_shallow,
    option_like_error,
    repo_search_command,
    repos_root,
    resolve_repo_dir,
    run_in_repo,
    shlex_quote,
    truncate_output,
    unshallow,
    validate_command,
)

MAX_OUTPUT_BYTES = 100_000

__all__ = [
    "EXEC_TIMEOUT",
    "MAX_OUTPUT_BYTES",
    "allowed_commands",
    "deepen_clone",
    "is_shallow",
    "option_like_error",
    "repo_search_command",
    "repos_root",
    "resolve_repo_dir",
    "run_in_repo",
    "shlex_quote",
    "truncate_output",
    "unshallow",
    "validate_command",
]
