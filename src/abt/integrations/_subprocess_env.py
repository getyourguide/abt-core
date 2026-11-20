"""Shared subprocess environment for git/gh package tools."""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Sequence

from abt.adapters.github.client import get_github_token
from abt.infra.subprocess_policy import scrubbed_env

# Scoped to https://github.com/ (never plain http, never a look-alike host) and kept out of argv and
# .git/config by passing it through GIT_CONFIG_* instead of ``-c``.
_GITHUB_EXTRAHEADER_KEY = "http.https://github.com/.extraheader"
_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
# Subcommands that talk to the remote. Every other git call is local, and the programs a local call can spawn
# (repo hooks, textconv and filter drivers, credential helpers) would inherit a credential they never need.
_NETWORK_GIT_SUBCOMMANDS = frozenset({"clone", "fetch", "pull", "push", "ls-remote", "lfs"})
_NETWORK_GIT_ACTIONS: dict[str, frozenset[str]] = {
    "submodule": frozenset({"update"}),
    "remote": frozenset({"update", "show", "prune"}),
}
# Global options that consume the next token, so the subcommand is found after them.
_GIT_GLOBAL_OPTS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
# Command-scope settings, which beat every repository's own config, for every git call the tools make. A repo
# that is not the clone (planted under it with the filesystem tools, or an embedded repo that `git add .`
# turned into a gitlink, which status and diff then enter in a child process) otherwise decides what runs.
# Left out on purpose: `core.sshCommand=` (an empty value makes ssh unusable) and `credential.helper=` (it would
# reset the operator's own helpers); `core.pager` and `core.editor` already lose to GIT_PAGER and GIT_EDITOR.
# Variables that point git at a repository, worktree or object store. Inherited from abt's own environment they
# would send a tool's git call to a different repository than the clone it validated.
_GIT_LOCATION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
    "GIT_NAMESPACE",
    "GIT_SHALLOW_FILE",
    "GIT_GRAFT_FILE",
    "GIT_REPLACE_REF_BASE",
    "GIT_NO_REPLACE_OBJECTS",
)
_GIT_CONFIG_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("protocol.ext.allow", "never"),
    ("protocol.file.allow", "never"),
    ("diff.ignoreSubmodules", "all"),
    ("fetch.recurseSubmodules", "false"),
    ("submodule.recurse", "false"),
    # A public URL that redirects to an internal address is not followed, even on the first request.
    ("http.followRedirects", "false"),
)


def _add_git_config(env: dict[str, str], key: str, value: str) -> None:
    try:
        index = max(int(env.get("GIT_CONFIG_COUNT") or 0), 0)
    except ValueError:
        index = 0
    env[f"GIT_CONFIG_KEY_{index}"] = key
    env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(index + 1)


def split_git_args(args: Sequence[str]) -> tuple[list[tuple[str, str | None]], int]:
    """Split git's arguments (without the program) into its leading global options and the subcommand position.

    Returns ``([(option, value or None), ...], index)``: *value* is the next token for an option that takes one
    (``-C dir``, not the attached ``-Cdir``), and *index* is where the subcommand starts (``len(args)`` if none).
    """
    options: list[tuple[str, str | None]] = []
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] in _GIT_GLOBAL_OPTS_WITH_VALUE:
            options.append((args[i], args[i + 1] if i + 1 < len(args) else None))
            i += 2
        else:
            options.append((args[i], None))
            i += 1
    return options, min(i, len(args))


def _is_network_git(args: Sequence[str]) -> bool:
    _, i = split_git_args(args)
    if i >= len(args):
        return False
    sub, rest = args[i], args[i + 1 :]
    if sub in _NETWORK_GIT_SUBCOMMANDS:
        return True
    return next((t for t in rest if not t.startswith("-")), None) in _NETWORK_GIT_ACTIONS.get(sub, frozenset())


_BLOCKED_TRANSPORT = re.compile(r"transport '([A-Za-z0-9+.-]+)' not allowed")


def blocked_transport_message(git_output: str) -> str | None:
    """A one-line fix when git refused a transport because of ``GIT_ALLOW_PROTOCOL``, else ``None``.

    The usual cause is a ``url.<base>.insteadOf`` rewrite that turns an https URL into ssh: git then fails with
    ``transport 'ssh' not allowed``, which does not say that abt's default is the reason.
    """
    if not (match := _BLOCKED_TRANSPORT.search(git_output)):
        return None
    transport = match.group(1)
    return (
        f"git refused the {transport} transport: abt allows https only. If your git config rewrites https URLs to "
        f"{transport} (url.<base>.insteadOf), start abt with GIT_ALLOW_PROTOCOL=https:{transport}."
    )


def git_gh_subprocess_env(*, program: str, args: Sequence[str] = ()) -> dict[str, str]:
    """Build env for a git/gh/other subprocess; *program* and *args* are what it will run.

    The token comes from :func:`abt.adapters.github.client.get_github_token` (profile, then ``GITHUB_TOKEN``,
    then ``GH_TOKEN``) and reaches only the process that needs it. ``gh`` gets it in both ``GH_TOKEN`` and
    ``GITHUB_TOKEN``, so the child never sees two different values. ``git`` ignores both variables, so a
    *network* git call (clone, fetch, pull, push, ls-remote, lfs, ``submodule update``, ``remote update``) gets an
    HTTP ``Authorization`` header for ``https://github.com/`` only. Any other git call, any other host and every
    other program gets no token. Every git call also gets :data:`_GIT_CONFIG_OVERRIDES`.
    """
    env = {
        **scrubbed_env(),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_LFS_SKIP_SMUDGE": "1",
        # No interactive pager/editor: these subprocesses run unattended and
        # capture stdout, so a pager would hang and an editor would never open.
        "GIT_PAGER": "cat",
        "PAGER": "cat",
        "GIT_EDITOR": "true",
    }
    for var in _TOKEN_VARS:
        env.pop(var, None)
    name = os.path.basename(program)
    if name == "gh":
        if token := get_github_token():
            env.update({var: token for var in _TOKEN_VARS})
    elif name == "git":
        for var in _GIT_LOCATION_VARS:
            env.pop(var, None)
        for key, value in _GIT_CONFIG_OVERRIDES:
            _add_git_config(env, key, value)
        if _is_network_git(args):
            # The tools only clone https URLs; this keeps an `insteadOf` rewrite from reaching file:// or ssh.
            # An operator who sets GIT_ALLOW_PROTOCOL themselves keeps their value.
            env.setdefault("GIT_ALLOW_PROTOCOL", "https")
            if token := get_github_token():
                credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
                _add_git_config(env, _GITHUB_EXTRAHEADER_KEY, f"Authorization: Basic {credentials}")
    return env


__all__ = ["blocked_transport_message", "git_gh_subprocess_env", "split_git_args"]
