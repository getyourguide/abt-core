"""Shared command execution helpers for git/gh package tools.

Single choke point for: repo resolution, command validation, subprocess
execution, shallow-clone handling, and worktree-aware git dir resolution.
Both abt-git-tools and abt-gh-tools import from here.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path

from abt.infra.io.repo_lock import MAX_REPO_NAME_BYTES, repo_lock
from abt.infra.io.workspace import get_repos_root
from abt.integrations._subprocess_env import blocked_transport_message, git_gh_subprocess_env, split_git_args
from abt.log import get_logger
from abt.packages.cli_runner import run_capped
from abt.packages.tool_output import SAVED_OUTPUT_DIRNAME, failed_exit_message, truncate_tool_output, with_env_hint

logger = get_logger(__name__)

# About 25k tokens at the ~3 characters per token measured for diffs and logs. The generic 500 KB cap is
# six times that: one `git diff` or Actions log would fill a context window.
RESPONSE_BYTES = 75_000

_DEFAULT_ALLOWED: tuple[str, ...] = (
    "git",
    "gh",
    "rg",
    "cat",
    "find",
    "head",
    "tail",
    "wc",
    "ls",
    "sed",
    "echo",
    "mkdir",
    "cp",
    "mv",
    "touch",
    "grep",
    "diff",
    "rm",
)


def _parse_exec_timeout() -> float:
    raw = os.environ.get("ABT_GIT_EXEC_TIMEOUT", "30")
    try:
        return float(raw)
    except ValueError:
        return 30.0


EXEC_TIMEOUT = _parse_exec_timeout()


def repos_root() -> Path:
    """Repos directory (worktrees from bare cache). Delegates to
    :func:`abt.infra.io.workspace.get_repos_root` — the ``git_clone`` tool
    (``repo_clone.py``) must resolve to this exact same directory, or a node
    other than the one that ran ``git_clone`` can't find the repo it just checked out.
    """
    return get_repos_root()


def allowed_commands() -> tuple[str, ...]:
    raw = os.environ.get("ABT_GIT_EXEC_ALLOWLIST", "")
    if raw.strip():
        return tuple(t.strip() for t in raw.split(",") if t.strip())
    return _DEFAULT_ALLOWED


_REGEX_HINT = re.compile(r"[\^${}+?\\]")
# Long flags whose value is a filter glob, not a path we read/write: naming ``.git`` there
# (e.g. ``--exclude-dir=.git``) excludes it rather than touching it.
# Exact names: ``--exclude-from=FILE`` shares the prefix but opens FILE.
_FILTER_FLAGS = frozenset({"--exclude", "--exclude-dir", "--include", "--glob", "--iglob"})
# ``-f/etc/passwd`` / ``-nf/etc/passwd``: a short-flag cluster with a path glued on.
_SHORT_FLAG_ATTACHED_PATH = re.compile(r"^-[A-Za-z]+(?P<value>[/~.].*)$")


def validate_command(command: str, allowed: tuple[str, ...]) -> str | None:
    """Return an error string, or None if the command is valid."""
    try:
        parts = shlex.split(command)
    except ValueError as exc:
        return f"Could not parse command: {exc}"
    if not parts:
        return "Empty command."
    if parts[0] not in allowed:
        return f"Command {parts[0]!r} is not allowed. Allowed first tokens: {', '.join(sorted(allowed))}."
    return _validate_paths(parts) or _validate_binary_specific(parts)


def _path_error(value: str, *, allow_git_dir: bool = False, pattern_ok: bool = False) -> str | None:
    """Reject *value* if, used as a path, it escapes the repository root or enters ``.git``.

    *pattern_ok*: the binary only reads, so an absolute token that looks like a regex under a missing top-level
    directory (sed ``/^foo$/p``) can be a pattern. For a binary that writes it is a path: ``mkdir /new-root/x+``
    creates a directory outside the repo whenever the process may create ``/new-root``.
    """
    segments = value.replace("\\", "/").split("/")
    if ".." in segments:
        return f"Path traversal ('..') is not allowed: {value!r}. All paths must be relative to the repository root."
    if value.startswith("~"):
        return f"Home-directory expansion is not allowed: {value!r}. All paths must be relative to the repository root."
    if value.startswith("/") and (not pattern_ok or not _REGEX_HINT.search(value) or Path("/", segments[1]).exists()):
        # Even for a reader, a regex-looking token is only a pattern when its top-level
        # directory doesn't exist — ``/tmp/pwn+`` names a real location.
        return f"Absolute paths are not allowed: {value!r}. All paths must be relative to the repository root."
    if not allow_git_dir and any(seg.casefold() == ".git" for seg in segments):
        return f"Paths inside .git are not allowed: {value!r}. Repository metadata is managed by abt."
    return None


def resolve_in_repo(repo_dir: Path, path: str, *, allow_git_dir: bool = False) -> Path | str:
    """Resolve repo-relative *path*, following symlinks, to a path inside *repo_dir*; else an error string.

    A cloned repo is attacker-controlled: it can commit a symlink to ``~/.ssh`` or to its own ``.git/hooks``, and
    a lexical ``..`` check cannot see through it. ``.git`` is refused unless *allow_git_dir*, because a file
    written to ``.git/hooks`` runs on the next commit. The comparison is case-insensitive for the same reason
    (``.GIT`` is the same directory on macOS and Windows).
    """
    segments = path.replace("\\", "/").split("/")
    if os.path.isabs(path) or path.startswith("~") or ".." in segments:
        return f"Path {path!r} must be relative to the repository root, without '..' or '~'."
    root = repo_dir.resolve()
    try:
        target = (root / path).resolve()
    except (OSError, RuntimeError, ValueError):
        return f"Path {path!r} cannot be resolved."
    try:
        inside = target.relative_to(root)
    except ValueError:
        return f"Path {path!r} resolves outside the repository (through a symlink). All paths must stay inside it."
    if not allow_git_dir and any(part.casefold() == ".git" for part in inside.parts):
        return f"Paths inside .git are not allowed: {path!r}. Repository metadata is managed by abt."
    return target


def _flag_value(token: str) -> str | None:
    """The path-like value carried inside a flag token (``--x=VALUE``, ``-fVALUE``), if any."""
    if token.startswith("--"):
        return token.partition("=")[2] or None
    m = _SHORT_FLAG_ATTACHED_PATH.match(token)
    return m.group("value") if m else None


# Binaries that only read their path arguments: naming ``.git`` there (``ls .git``,
# ``find . -not -path './.git/*'``) can't modify repository metadata. Everything else
# (cp/mv/rm/touch/mkdir, git, gh, ...) may write, so ``.git`` stays blocked.
_READ_ONLY_BINARIES = frozenset({"cat", "ls", "find", "rg", "grep", "head", "tail", "wc", "diff", "echo"})
# Short options of rg/grep that consume the next token — skipped when locating the pattern.
_SEARCH_VALUE_SHORT_FLAGS: dict[str, frozenset[str]] = {
    "rg": frozenset({"-A", "-B", "-C", "-m", "-g", "-t", "-T", "-E", "-M", "-j", "-r", "-f", "-e"}),
    "grep": frozenset({"-A", "-B", "-C", "-m", "-f", "-e", "-d", "-D"}),
}


def _writes_in_place(parts: list[str]) -> bool:
    """``sed -i`` / ``--in-place`` rewrites its file arguments."""
    return any(
        t.startswith("--in-place") or (t.startswith("-") and not t.startswith("--") and "i" in t[1:]) for t in parts[1:]
    )


def _first_value_letter(token: str, value_flags: frozenset[str]) -> str | None:
    """The first letter of a short-option cluster that takes a value; the rest of the token is that value."""
    return next((ch for ch in token[1:] if f"-{ch}" in value_flags), None)


def _sed_script_positions(parts: list[str]) -> set[int]:
    """Indices of sed scripts: a program, never a path (``sed -i '/^foo$/d' file``)."""
    positions: set[int] = set()
    explicit, first, options_done, i = False, None, False, 1
    while i < len(parts):
        arg = parts[i]
        if not options_done and arg == "--":
            options_done = True
        elif not options_done and arg in ("-e", "--expression"):
            explicit = True
            positions.add(i + 1)
            i += 1
        elif not options_done and arg in ("-f", "--file"):
            explicit = True  # the value is a path, left for the path checks
            i += 1
        elif not options_done and arg.startswith("-") and arg != "-":
            explicit = explicit or arg.startswith(("-e", "--expression=", "--file=", "-f"))
            # ``-ne SCRIPT``: a cluster ending in e takes the next token (but ``-ie`` is -i with suffix "e").
            if not arg.startswith("--") and arg.endswith("e") and "i" not in arg[1:-1]:
                explicit = True
                positions.add(i + 1)
                i += 1
        elif first is None:
            first = i
        i += 1
    if not explicit and first is not None:
        positions.add(first)
    return positions


def _pattern_positions(parts: list[str]) -> set[int]:
    """Indices of rg/grep pattern arguments — regexes, never paths (``rg -- '/usr/bin/env\\s' .``)."""
    if parts[0] == "sed":
        return _sed_script_positions(parts)
    value_flags = _SEARCH_VALUE_SHORT_FLAGS.get(parts[0])
    if value_flags is None:
        return set()
    patterns: set[int] = set()
    explicit = False  # -e/--regexp given: every positional is a path
    i, options_done = 1, False
    first_positional: int | None = None
    while i < len(parts):
        arg = parts[i]
        if not options_done and arg == "--":
            options_done = True
        elif not options_done and arg in ("-e", "--regexp"):
            explicit = True
            patterns.add(i + 1)
            i += 1
        elif (not options_done and arg in value_flags) or arg == "--file":
            explicit = explicit or arg in ("-f", "--file")  # patterns come from a file: every positional is a path
            i += 1
        elif not options_done and arg.startswith("-") and arg != "-":
            explicit = explicit or arg.startswith(("--regexp=", "--file="))
            letter = None if arg.startswith("--") else _first_value_letter(arg, value_flags)
            explicit = explicit or letter in ("e", "f")
            if letter == "e" and arg.endswith("e"):  # ``-ne PATTERN``
                patterns.add(i + 1)
                i += 1
        elif first_positional is None:
            first_positional = i
        i += 1
    if not explicit and first_positional is not None:
        patterns.add(first_positional)
    return patterns


# Options whose value is prose, never a path: a commit message or PR title that starts with "~" or "/", or
# mentions ".git/config", would otherwise be refused as an escape from the repository.
_TEXT_FLAGS: dict[str, frozenset[str]] = {
    "git": frozenset({"--message", "--grep", "--author", "--committer", "--since", "--until", "--after", "--before"}),
    "gh": frozenset({"--title", "--body", "--notes", "--search", "--subject", "--description"}),
}
# ``-m`` is the message only here; elsewhere it is a boolean (``git diff -m``) and the next token is a path.
_GIT_MESSAGE_SUBCOMMANDS = frozenset({"commit", "merge", "tag", "stash"})


def _git_subcommand(parts: list[str]) -> str | None:
    _, i = split_git_args(parts[1:])
    return parts[i + 1] if i + 1 < len(parts) else None


def _free_text_positions(parts: list[str]) -> set[int]:
    """Indices of tokens that are the value of a free-text option, which is not a path."""
    flags = _TEXT_FLAGS.get(parts[0])
    if flags is None:
        return set()
    short_message = parts[0] == "git" and _git_subcommand(parts) in _GIT_MESSAGE_SUBCOMMANDS
    positions: set[int] = set()
    for i, token in enumerate(parts[1:], start=1):
        name, equals, _ = token.partition("=")
        if name in flags or (short_message and name == "-m") or (parts[0] == "git" and name in ("-S", "-G")):
            positions.add(i if equals else i + 1)
    return positions


def _is_git_pickaxe(parts: list[str], token: str) -> bool:
    """``git log -S/foo+`` / ``-Gre``: the glued value is a search string."""
    return parts[0] == "git" and token[:2] in ("-S", "-G")


def _path_arguments(parts: list[str]) -> Iterator[tuple[str, bool, bool]]:
    """Each argument used as a path: ``(value, naming .git is harmless, value is only a filter glob)``."""
    patterns = _pattern_positions(parts) | _free_text_positions(parts)
    read_only = parts[0] in _READ_ONLY_BINARIES or (parts[0] == "sed" and not _writes_in_place(parts))
    for i, token in enumerate(parts[1:], start=1):
        if i in patterns:
            continue
        if not token.startswith("-"):
            yield token, read_only, False
        elif (value := _flag_value(token)) is not None and not _is_git_pickaxe(parts, token):
            is_filter = token.partition("=")[0] in _FILTER_FLAGS
            yield value, read_only or is_filter, is_filter


def _validate_paths(parts: list[str]) -> str | None:
    for value, allow_git_dir, _ in _path_arguments(parts):
        if err := _path_error(value, allow_git_dir=allow_git_dir, pattern_ok=allow_git_dir):
            return err
    return None


def _glued_short_values(parts: list[str]) -> Iterator[str]:
    """Every tail of a short-option cluster: ``-fkey``, ``-tleak`` and ``-rfkey`` may all carry a path glued on.

    Without a per-binary option table the value cannot be told from more flag letters, so each tail is checked.
    A repo can make a command fail by naming a symlink after a flag letter; that only costs it its own search.
    """
    skip = _pattern_positions(parts) | _free_text_positions(parts)
    value_flags = _SEARCH_VALUE_SHORT_FLAGS.get(parts[0])
    for i, token in enumerate(parts[1:], start=1):
        if i in skip or not token.startswith("-") or token.startswith("--") or _is_git_pickaxe(parts, token):
            continue
        if value_flags is not None:
            # rg/grep: the first letter that takes a value ends the cluster, and only -f's value is a path.
            letter = _first_value_letter(token, value_flags)
            if letter == "f" and (value := token[token.index("f", 1) + 1 :]):
                yield value
            continue
        yield from (token[at:] for at in range(2, len(token)))


def validate_paths_in_repo(parts: list[str], repo_dir: Path) -> str | None:
    """Reject a path argument that, once symlinks are followed, leaves *repo_dir* (the lexical check cannot)."""
    for value, allow_git_dir, is_filter in _path_arguments(parts):
        # A leading "~" or "/" was already judged lexically; a "/" token that got through is the regex of a
        # command that only reads (``allow_git_dir`` is set for exactly those), or a filter glob.
        if is_filter or value.startswith("~") or (allow_git_dir and value.startswith("/")):
            continue
        if isinstance(err := resolve_in_repo(repo_dir, value, allow_git_dir=allow_git_dir), str):
            return err
    for value in _glued_short_values(parts):
        if isinstance(err := resolve_in_repo(repo_dir, value, allow_git_dir=True), str):
            return err
    return None


_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_ARBITRARY_WRITE_FLAGS = frozenset({"-fprintf", "-fprint", "-fprint0", "-fls"})
_FIND_DESTRUCTIVE_FLAGS = frozenset({"-delete"})

# ponytail: heuristic denylist, not a real sed-script parser — catches the documented
# GTFOBins execute/write/read primitives (bare e/w/r/W/R commands and the trailing
# s///e or s///w flag, in any position among other s///-flags like g/p/i/digits). A legitimate
# script containing a bare e/w/r command token gets rejected too; upgrade path is a
# real sed-script tokenizer if that turns out to matter.
_SED_DANGEROUS_RE = re.compile(
    r"(?:^|[;\n{}])\s*[0-9,$\s]*[ewrWR](?:[\s;}]|$)"
    r"|/[a-zA-Z0-9]*e[a-zA-Z0-9]*(?:[;}]|$)"
    # s///w FILE: the w flag writes the matched lines to FILE. Any delimiter but backslash/newline is legal (even a
    # letter: ``sababaw out``), and an address (``1s/..``, ``2,3s/..``) may precede the s.
    r"|(?<![A-Za-z_])s([^\\\n])(?:\\.|(?!\1)[^\\])*\1(?:\\.|(?!\1)[^\\])*\1[0-9A-Za-z]*w"
)
_SED_LONG_EXPRESSION_RE = re.compile(r"^--expression=(.*)$", re.DOTALL)
# GNU sed short flags that take no argument — safe to skip over while walking a
# bundled cluster like -ne, -nsE, etc.
_SED_NOARG_SHORT_CHARS = frozenset("nsuzEr")


def _sed_short_cluster_verdict(token: str) -> str | None:
    """Walk a short-option cluster (``-n``, ``-ne``, ``-neSCRIPT``, ``-f``, ``-i.bak``, ...).

    GNU sed bundles single-letter flags, so the dangerous ``e``/``f`` primitives
    can be hiding behind an unrelated leading flag (``-ne...`` == ``-n -e ...``).
    Returns an error string for a dangerous or unproven-safe cluster, None if
    the whole token is provably safe.
    """
    body = token[1:]
    for i, ch in enumerate(body):
        if ch in _SED_NOARG_SHORT_CHARS:
            continue
        if ch == "i":
            return None  # rest of the token is -i's optional backup-suffix, not a script
        if ch == "f":
            return "sed -f/--file (script from file) is not allowed: its content can't be validated."
        if ch == "e":
            script = body[i + 1 :]
            if script and _SED_DANGEROUS_RE.search(script):
                return (
                    "sed scripts using e/w/r/W/R commands (or the s///e flag) are not allowed: "
                    "they execute or write/read arbitrary content."
                )
            return None
        remainder = body[i + 1 :]
        if remainder:
            # Unrecognized flag with something attached — could be a smuggled
            # script/path via a flag this heuristic doesn't know. Can't prove safe.
            return f"sed flag {token!r} is not recognized; use unbundled flags (e.g. -n -e '...')."
    return None


# git options (any position) that run a program, redirect output to an arbitrary file,
# or point git at another repository / config.
_GIT_DENIED_FLAGS = (
    "--config",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--exec-path",
    "--upload-pack",
    "--receive-pack",
    "--exec",
    "--ext-diff",
    "--textconv",
    "--output",
    "--output-directory",
    "--open-files-in-pager",
    "--template",
)
# Short flags that are only dangerous under a given subcommand (``-x`` is harmless for cherry-pick).
# Matched anywhere in a grouped cluster (``-nO'cmd'``, ``-kx``, ``-nu``).
_GIT_DENIED_SHORT_FLAGS: dict[str, str] = {
    "clone": "uc",
    "rebase": "x",
    "grep": "O",
    "format-patch": "o",
}
# Subcommands that write config or exist to run user-supplied programs.
_GIT_DENIED_SUBCOMMANDS = frozenset(
    {
        "config",
        "filter-branch",
        "difftool",
        "mergetool",
        "send-email",
        "daemon",
        "instaweb",
        "credential",
        "hook",
        # ``var -l`` prints every config value, including ones injected through GIT_CONFIG_*; ``env--helper``
        # echoes any environment variable.
        "var",
        "env--helper",
    }
)
_GIT_DENIED_SUBCOMMAND_ACTIONS: dict[str, frozenset[str]] = {
    "submodule": frozenset({"foreach"}),
    "bisect": frozenset({"run"}),
}
_RG_EXEC_FLAGS = ("--pre", "--pre-glob", "--hostname-bin")
_GH_DENIED_SUBCOMMANDS = frozenset({"alias", "extension", "ext"})
# Options that make a recursive walk (or a copy) follow symlinks: a symlink committed to the repo would then be
# traversed out of it, past the per-argument check. Without them none of these binaries follow links.
_FOLLOW_SYMLINK_LONG_FLAGS: dict[str, frozenset[str]] = {
    "rg": frozenset({"--follow"}),
    "grep": frozenset({"--dereference-recursive"}),
    "find": frozenset({"-follow", "-L", "-H"}),
    "cp": frozenset({"--dereference"}),
    "diff": frozenset({"--recursive"}),
    "ls": frozenset({"--dereference", "--dereference-command-line"}),
}
_FOLLOW_SYMLINK_SHORT_FLAGS: dict[str, str] = {"rg": "L", "grep": "RS", "cp": "LH", "diff": "r", "ls": "LH"}


def _first_flag_hit(tokens: list[str], flags: tuple[str, ...]) -> str | None:
    """First token that is one of *flags*, bare or as ``--flag=value``."""
    return next((t for t in tokens if t in flags or t.startswith(tuple(f"{f}=" for f in flags))), None)


def _git_denied_long_flag(tokens: list[str]) -> str | None:
    """First token naming a denied git long option — in full or by the unique-prefix abbreviation
    git's option parser accepts (``--open-files=`` for ``--open-files-in-pager``, ``--upload-p``)."""
    for token in tokens:
        name = token.partition("=")[0]
        if len(name) > 3 and name.startswith("--") and any(f.startswith(name) for f in _GIT_DENIED_FLAGS):
            return token
    return None


def _git_verdict(parts: list[str]) -> str | None:
    hit = _git_denied_long_flag(parts[1:])
    if hit:
        return (
            f"{hit!r} is not allowed for git: it can run arbitrary programs, write outside the "
            "repository, or point git at another repository/config."
        )
    options, i = split_git_args(parts[1:])
    for option, _ in options:
        if option.startswith("-c"):
            return (
                f"{option!r} is not allowed for git: config overrides can trigger arbitrary command "
                "execution (core.pager, core.editor, credential.helper, diff.external, etc.)."
            )
    if i >= len(parts) - 1:
        return None
    sub, rest = parts[i + 1], parts[i + 2 :]
    if sub in _GIT_DENIED_SUBCOMMANDS:
        return f"git {sub} is not allowed: it writes or prints git config, or runs arbitrary programs."
    action = next((t for t in rest if not t.startswith("-")), None)
    if action in _GIT_DENIED_SUBCOMMAND_ACTIONS.get(sub, frozenset()):
        return f"git {sub} {action} is not allowed: it runs arbitrary commands."
    short = _GIT_DENIED_SHORT_FLAGS.get(sub, "")
    hit = next((t for t in rest if t[:1] == "-" and t[1:2] != "-" and set(t[1:]) & set(short)), None) if short else None
    if hit:
        return f"{hit!r} is not allowed for git {sub}: it runs an arbitrary program or writes outside the repository."
    return None


def _follow_symlinks_flag(parts: list[str]) -> str | None:
    long_flags = _FOLLOW_SYMLINK_LONG_FLAGS.get(parts[0], frozenset())
    short_flags = _FOLLOW_SYMLINK_SHORT_FLAGS.get(parts[0], "")
    for arg in parts[1:]:
        if arg == "--":
            break
        # GNU getopt accepts any unambiguous prefix (``--deref``), as git's option parser does.
        name = arg.partition("=")[0]
        abbreviated = len(name) > 3 and name.startswith("--") and any(f.startswith(name) for f in long_flags)
        if (
            arg in long_flags
            or abbreviated
            or (short_flags and arg[:1] == "-" and arg[1:2] != "-" and set(arg[1:]) & set(short_flags))
        ):
            return arg
    return None


def _validate_binary_specific(parts: list[str]) -> str | None:
    """Allowlisting the binary isn't enough — some allowed binaries have their own
    arbitrary-exec/read/write primitives (GTFOBins-style), independent of the shell.
    """
    binary = parts[0]
    if hit := _follow_symlinks_flag(parts):
        return f"{hit!r} is not allowed for {binary}: it follows symlinks, which can lead out of the repository."
    if binary == "git":
        return _git_verdict(parts)
    if binary == "rg":
        hit = _first_flag_hit(parts[1:], _RG_EXEC_FLAGS)
        if hit:
            return f"{hit!r} is not allowed for rg: it runs an arbitrary program."
    elif binary == "gh":
        if len(parts) > 1 and parts[1] in _GH_DENIED_SUBCOMMANDS:
            return f"gh {parts[1]} is not allowed: it installs or defines commands that run arbitrary programs."
    if binary == "find":
        hit = next((t for t in parts[1:] if t in _FIND_EXEC_FLAGS), None)
        if hit:
            return f"{hit!r} is not allowed for find: it executes arbitrary commands."
        hit = next((t for t in parts[1:] if t in _FIND_ARBITRARY_WRITE_FLAGS), None)
        if hit:
            return f"{hit!r} is not allowed for find: it writes arbitrary content via a format string."
        hit = next((t for t in parts[1:] if t in _FIND_DESTRUCTIVE_FLAGS), None)
        if hit:
            return f"{hit!r} is not allowed for find: it can recursively delete the whole matched tree. Use rm on specific paths instead."
    elif binary == "sed":
        for token in parts[1:]:
            if token.startswith("--"):
                if token == "--file" or token.startswith("--file="):  # noqa: S105 -- a CLI flag name, not a secret
                    return "sed -f/--file (script from file) is not allowed: its content can't be validated."
                m = _SED_LONG_EXPRESSION_RE.match(token)
                if m and _SED_DANGEROUS_RE.search(m.group(1)):
                    return (
                        "sed scripts using e/w/r/W/R commands (or the s///e flag) are not allowed: "
                        "they execute or write/read arbitrary content."
                    )
                continue
            if token.startswith("-") and len(token) > 1:
                verdict = _sed_short_cluster_verdict(token)
                if verdict:
                    return verdict
                continue
            if _SED_DANGEROUS_RE.search(token):
                return (
                    "sed scripts using e/w/r/W/R commands (or the s///e flag) are not allowed: "
                    "they execute or write/read arbitrary content."
                )
    elif binary == "rm":
        targets = [t for t in parts[1:] if not t.startswith("-")]
        if not targets or any(t in ("", ".", "./") for t in targets):
            return "rm must target a specific relative path, not the current directory."
    return None


def _is_direct_child(repos_root_path: Path, repo_name: str) -> bool:
    """``repo_name`` is one path component and names a directory directly under ``repos_root_path``.

    Checked on the resolved path as well, because ``repo_name`` comes from the model and a symlink in the
    repos directory would otherwise lead anywhere on disk. The length cap is the filesystem's limit on a name,
    beyond which the lookups below raise instead of answering.
    """
    if not repo_name or repo_name in (".", "..") or "/" in repo_name or "\\" in repo_name or "\0" in repo_name:
        return False
    if len(repo_name.encode(errors="replace")) > MAX_REPO_NAME_BYTES:
        return False
    return (repos_root_path / repo_name).resolve().parent == repos_root_path.resolve()


def _available_repos(repos_root_path: Path) -> list[str]:
    if not repos_root_path.is_dir():
        return []
    return sorted(p.name for p in repos_root_path.iterdir() if (p / ".git").exists())


def resolve_repo_dir(repos_root_path: Path, repo_name: str) -> Path | str:
    """Find repo directory. Returns Path on success, error string on failure.

    The write tools reach files through this, so a ``repo_name`` that is a path (absolute, ``../``) is refused
    rather than resolved: only the ``owner___name`` value ``git_clone`` returns is accepted.
    """
    if not _is_direct_child(repos_root_path, repo_name):
        available = _available_repos(repos_root_path)
        slug = repo_name.replace("/", "___")
        suggestion = f" Did you mean {slug!r}?" if "/" in repo_name and slug in available else ""
        hint = f" Available repos: {', '.join(available)}." if available else " No repos cloned yet."
        shown = repo_name if len(repo_name) <= 80 else f"{repo_name[:80]}..."
        return (
            f"Invalid repo_name {shown!r}: use the repo_name value git_clone returned "
            f"(for example 'owner___name'), not a path.{suggestion}{hint}"
        )
    target = repos_root_path / repo_name
    if target.is_dir() and (target / ".git").exists():
        return target
    root_is_dir = repos_root_path.is_dir()
    available = _available_repos(repos_root_path)
    hint = f" Available repos: {', '.join(available)}." if available else " No repos cloned yet."
    # Diagnostic for the "clone reported success but the read tools can't find it"
    # class of bug: pid/thread pin down whether clone and this lookup ran in the
    # same worker thread, and the raw exists()/is_dir() checks distinguish "never
    # existed here" from "existed but not recognized as a git dir" without needing
    # to reproduce the failure to find out.
    logger.warning(
        "[repo-lookup-miss] pid=%d thread=%s repo_name=%r repos_root=%s root_is_dir=%s "
        "target=%s target_exists=%s dotgit_exists=%s available=%s",
        os.getpid(),
        threading.current_thread().name,
        repo_name,
        repos_root_path,
        root_is_dir,
        target,
        target.exists(),
        (target / ".git").exists() if target.exists() else False,
        available,
    )
    return f"Repository {repo_name!r} not found in {repos_root_path}.{hint} Use git_clone first."


def repo_lock_error(repos_root_path: Path, repo_name: str, exc: Exception) -> str:
    """Tool text for a repo lock that could not be taken.

    A name that is not a repo_name gets the same answer as everywhere else (what is wrong, what is available);
    a timeout or a filesystem failure keeps its own message.
    """
    if not _is_direct_child(repos_root_path, repo_name):
        return f"[ERROR] {resolve_repo_dir(repos_root_path, repo_name)}"
    return f"[ERROR] {exc}"


def truncate_output(text: str, *, repo_dir: Path | None = None) -> str:
    """Truncate a git/gh tool result, saving the full output where the agent can reach it.

    With *repo_dir*, the untruncated output is written inside that cloned repo (and git-excluded)
    so the truncation marker can point at a repo-relative path. That matters because a
    repo-scoped agent's only file tools (``git_file_read`` / ``git_repo_search``) take repo-relative
    paths and reject absolute ones — a marker pointing into the system temp dir names a file the
    agent provably cannot open, so truncation becomes unrecoverable data loss rather than a
    prompt to go fetch the rest.
    """
    save_dir = repo_dir / SAVED_OUTPUT_DIRNAME if repo_dir is not None else None
    if repo_dir is None or save_dir is None or not _is_usable_save_dir(repo_dir, save_dir):
        return truncate_tool_output(text, env_prefix="ABT_GIT", default_limit=RESPONSE_BYTES)
    _exclude_saved_output_from_git(repo_dir)
    return truncate_tool_output(
        text, env_prefix="ABT_GIT", save_dir=save_dir, rel_root=repo_dir, default_limit=RESPONSE_BYTES
    )


def _is_usable_save_dir(repo_dir: Path, save_dir: Path) -> bool:
    """A symlink named like the save dir would carry the full output out of the clone; a committed file or
    dangling link with that name would make ``mkdir`` raise once output is cut."""
    if (save_dir.is_symlink() or save_dir.exists()) and not save_dir.is_dir():
        return False
    return not isinstance(resolve_in_repo(repo_dir, SAVED_OUTPUT_DIRNAME), str)


def _exclude_saved_output_from_git(repo_dir: Path) -> None:
    """Add the saved-output dir to the repo's local excludes (idempotent, best-effort).

    ``.git/info/exclude`` rather than ``.gitignore``: it is never committed, so saved outputs
    cannot leak into a branch created by ``git__git_commit`` / ``git__git_push`` and cannot dirty
    ``git status`` for an agent inspecting its own working tree.
    """
    entry = f"{SAVED_OUTPUT_DIRNAME}/"
    try:
        info_dir = resolve_common_dir(repo_dir) / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        exclude = info_dir / "exclude"
        existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
        if entry not in existing.split():
            with exclude.open("a", encoding="utf-8") as fh:
                fh.write(f"\n{entry}\n")
    except OSError as exc:
        logger.warning("could not add %r to local git excludes in %s: %s", entry, repo_dir, exc)


# ---------------------------------------------------------------------------
# Worktree-aware git helpers
# ---------------------------------------------------------------------------

_SHALLOW_PUSH_ERROR = re.compile(r"shallow update not allowed", re.IGNORECASE)


def resolve_git_dir(repo_dir: Path) -> Path:
    """Resolve actual .git directory (handles worktrees where .git is a file)."""
    dot_git = repo_dir / ".git"
    if dot_git.is_file():
        content = dot_git.read_text(encoding="utf-8").strip()
        if content.startswith("gitdir: "):
            return Path(content[8:]).resolve()
    return dot_git


def resolve_common_dir(repo_dir: Path) -> Path:
    """Resolve common dir (bare repo root) for shallow/fetch operations."""
    git_dir = resolve_git_dir(repo_dir)
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        rel = commondir_file.read_text(encoding="utf-8").strip()
        return (git_dir / rel).resolve()
    return git_dir


def is_shallow(repo_dir: Path) -> bool:
    common = resolve_common_dir(repo_dir)
    return (common / "shallow").exists()


def deepen_branches(repo_dir: Path) -> list[str]:
    """Branches to try, best first, when deepening a clone whose HEAD may name no remote branch.

    ``git_clone`` makes detached worktrees, and the documented flow then creates a local branch or commits, so
    HEAD names a branch the remote lacks, or none. The branch the clone was made from is the newest branch of
    the shared bare cache that is an ancestor of HEAD; fetching ``main`` instead would deepen the wrong history.
    """
    names: list[str] = []
    try:
        head = (resolve_git_dir(repo_dir) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = ""
    if head.startswith("ref: refs/heads/"):
        names.append(head.removeprefix("ref: refs/heads/"))
    try:
        result = run_capped(
            [
                "git",
                "for-each-ref",
                "--merged=HEAD",
                "--sort=-committerdate",
                "--format=%(refname)",
                "refs/heads",
                "refs/remotes/origin",
            ],
            cwd=str(repo_dir),
            timeout=10,
            env=git_gh_subprocess_env(program="git", args=["for-each-ref"]),
        )
        refs = result.stdout.split() if result.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        refs = []
    for ref in refs:
        name = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")
        if name != "HEAD" and name not in names:
            names.append(name)
    return names or ["main"]


def unshallow(repo_dir: Path) -> tuple[bool, str]:
    """Fetch full history for a shallow clone. Returns (ok, error_msg).

    Callers must already hold ``repo_lock(repos_root(), repo_dir.name)`` — this is
    only ever invoked from :func:`_run_command`'s shallow-push retry path, which does
    (via :func:`run_in_repo`). The lock is not reentrant, so acquiring it again here
    would deadlock against the caller's own held lock.
    """
    env = git_gh_subprocess_env(program="git", args=["fetch"])
    try:
        result = run_capped(["git", "fetch", "--unshallow"], cwd=str(repo_dir), env=env, timeout=EXEC_TIMEOUT)
    except subprocess.TimeoutExpired:
        return False, f"unshallow timed out after {EXEC_TIMEOUT}s"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()
    return True, ""


def deepen_clone(repo_name: str, extra_commits: int = 50) -> str:
    """Incrementally fetch more history for a shallow clone."""
    repo_name = repo_name.strip()
    if extra_commits < 1:
        return "[INVALID] extra_commits must be >= 1."
    root = repos_root()
    try:
        with repo_lock(root, repo_name):
            repo_dir_or_err = resolve_repo_dir(root, repo_name)
            if isinstance(repo_dir_or_err, str):
                return f"[ERROR] {repo_dir_or_err}"
            repo_dir: Path = repo_dir_or_err
            if not is_shallow(repo_dir):
                return f"Repository {repo_name!r} already has full history; nothing to deepen."
            env = git_gh_subprocess_env(program="git", args=["fetch"])
            failure = ""
            for branch in deepen_branches(repo_dir):
                try:
                    result = run_capped(
                        ["git", "fetch", f"--deepen={extra_commits}", "origin", branch],
                        cwd=str(repo_dir),
                        env=env,
                        timeout=EXEC_TIMEOUT,
                    )
                except subprocess.TimeoutExpired:
                    return f"[TIMEOUT] deepen timed out after {EXEC_TIMEOUT}s."
                if result.returncode == 0:
                    break
                failure = blocked_transport_message(result.stderr or "")
                failure = (
                    f"[ERROR] {failure}"
                    if failure
                    else f"[ERROR] git fetch --deepen failed (exit {result.returncode}):\n{(result.stderr or result.stdout).strip()}"
                )
            else:
                return failure
            if is_shallow(repo_dir):
                return f"Deepened {repo_name!r} by {extra_commits} commits (still shallow)."
            return f"Deepened {repo_name!r} by {extra_commits} commits (now full history)."
    except (TimeoutError, ValueError) as exc:
        return repo_lock_error(root, repo_name, exc)


# ---------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------


def run_in_repo(
    repo_name: str,
    command: str,
    *,
    log_prefix: str = "git_tool",
    no_match_ok: bool = False,
    truncate: bool = True,
) -> str:
    """Validate and run command inside a cloned repository.

    *truncate* ``False`` returns a successful result whole, for callers that parse it (JSON) or bound it themselves;
    cutting JSON mid-document would make it unreadable.
    """
    repo_name = repo_name.strip()
    command = command.strip()
    allowed = allowed_commands()
    err = validate_command(command, allowed)
    if err:
        return f"[INVALID COMMAND] {err}"

    root = repos_root()
    logger.info("[%s] %s$ %s", log_prefix, repo_name, command)
    # Same lock `git_clone` holds while rebuilding this repo's worktree — held for the whole
    # resolve-then-execute sequence so a concurrent rebuild can't be observed mid-flight.
    try:
        with repo_lock(root, repo_name):
            repo_dir_or_err = resolve_repo_dir(root, repo_name)
            if isinstance(repo_dir_or_err, str):
                return f"[ERROR] {repo_dir_or_err}"
            repo_dir: Path = repo_dir_or_err
            argv = shlex.split(command)
            if err := validate_paths_in_repo(argv, repo_dir) or _nested_git_error(argv, repo_dir):
                return f"[INVALID COMMAND] {err}"
            return _run_command(repo_dir, command, no_match_ok=no_match_ok, truncate=truncate)
    except (TimeoutError, ValueError) as exc:
        return repo_lock_error(root, repo_name, exc)


def _git_working_dir(argv: list[str], repo_dir: Path) -> Path:
    """The directory ``git`` runs in once its leading ``-C <dir>`` options are applied (each is relative to the last)."""
    cwd = repo_dir.resolve()
    for option, value in split_git_args(argv[1:])[0]:
        if option == "-C" and value is not None:
            cwd = (cwd / value).resolve()
        elif option.startswith("-C") and len(option) > 2:
            cwd = (cwd / option[2:]).resolve()
    return cwd


def _nested_git_error(argv: list[str], repo_dir: Path) -> str | None:
    """Refuse to run git in a directory under the clone that has a ``.git`` of its own.

    git takes its configuration, including programs such as ``core.fsmonitor``, from the repository it finds in
    its working directory. A hostile repo cannot commit a ``.git``, so one below the clone's root was planted
    after the clone, and ``git -C <dir>`` would run what its config names. The clone's own ``.git`` is the one
    allowed.
    """
    if not argv or os.path.basename(argv[0]) != "git":
        return None
    root = repo_dir.resolve()
    cwd = _git_working_dir(argv, repo_dir)
    if cwd == root:
        return None
    if root not in cwd.parents:
        return f"git would run outside the repository ({cwd.name!r}); all paths must stay inside it."
    current = root
    for part in cwd.relative_to(root).parts:
        current = current / part
        try:
            if any(entry.name.casefold() == ".git" for entry in os.scandir(current)):
                return f"{current.relative_to(root)!s} has a .git of its own; git is not run inside it."
        except OSError:
            return None
    return None


def _run_command(repo_dir: Path, command: str, *, no_match_ok: bool = False, truncate: bool = True) -> str:
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return f"[INVALID COMMAND] Could not parse command: {exc}"
    if not argv:
        return "[INVALID COMMAND] Empty command."
    env = git_gh_subprocess_env(program=argv[0], args=argv[1:])
    try:
        result = run_capped(argv, cwd=str(repo_dir), env=env, timeout=EXEC_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"[TIMEOUT] Command exceeded {EXEC_TIMEOUT}s. Use more specific search terms or increase ABT_GIT_EXEC_TIMEOUT."
    except FileNotFoundError:
        return f"[ERROR] Command not found: {argv[0]!r}"

    if result.returncode != 0 and _SHALLOW_PUSH_ERROR.search(result.stderr or "") and is_shallow(repo_dir):
        logger.info("[git_tool] push rejected by shallow clone; running 'git fetch --unshallow' and retrying")
        ok, err = unshallow(repo_dir)
        if ok:
            try:
                result = run_capped(argv, cwd=str(repo_dir), env=env, timeout=EXEC_TIMEOUT)
            except subprocess.TimeoutExpired:
                return f"[TIMEOUT] Command exceeded {EXEC_TIMEOUT}s after auto-unshallow."
            except FileNotFoundError:
                return f"[ERROR] Command not found: {argv[0]!r}"
        else:
            logger.warning("[git_tool] auto-unshallow failed: %s", err)

    if result.returncode == 0 or result.truncated:
        return truncate_output(result.stdout.rstrip(), repo_dir=repo_dir) if truncate else result.stdout.rstrip()
    if no_match_ok and result.returncode == 1 and not (result.stderr or "").strip():
        return truncate_output(result.stdout.rstrip(), repo_dir=repo_dir) if truncate else result.stdout.rstrip()
    if blocked := blocked_transport_message(result.stderr or ""):
        return f"[ERROR] {blocked}"
    failure = failed_exit_message(result.returncode, result.stdout, result.stderr)
    return truncate_output(with_env_hint(failure) if os.path.basename(argv[0]) == "gh" else failure, repo_dir=repo_dir)


def shlex_quote(value: str) -> str:
    return shlex.quote(value)


def option_like_error(name: str, value: str) -> str | None:
    """Reject a model-supplied ref/name that git would parse as an option (``--output=/tmp/x``)."""
    if value.strip().startswith("-"):
        return f"[INVALID] {name} must not start with '-': {value!r}."
    return None


def repo_search_command(
    pattern: str, path: str = ".", *, glob: str = "", ignore_case: bool = False, literal: bool = False
) -> str:
    """Build a repo search command, preferring rg with grep -rEn fallback.

    Returns matched lines with line numbers and surrounding context rather than
    bare filenames (``-l``/``-REl``): a filename-only hit tells the caller *that*
    something matched but not *what*, which for a single-file ``path`` degenerates
    to a yes/no signal and drives repeated pattern-guessing (loop-detector-triggering
    retry storms observed in practice) instead of letting the agent read the match.

    Options come before a ``--`` separator, with ``pattern``/``path`` after it, so a
    pattern (or path) that happens to start with ``-`` (e.g. searching for the literal
    text ``-n``) is always treated as a positional argument, never misparsed as a flag.

    The grep fallback skips :data:`~abt.packages.tool_output.SAVED_OUTPUT_DIRNAME` explicitly to
    match what rg already does. Saved full outputs live inside the repo and are listed in
    ``.git/info/exclude``, which rg honors but grep ignores entirely — so without this, a
    whole-repo grep would match the agent's own earlier tool output and hand it back looking
    like repository source. Naming the directory still searches it, which is what the
    truncation recovery hint tells the agent to do.
    """
    import shutil as _shutil

    quoted_pattern = shlex_quote(pattern)
    quoted_path = shlex_quote(path)
    if _shutil.which("rg"):
        flags = (
            ("-i " if ignore_case else "") + ("-F " if literal else "") + (f"-g {shlex_quote(glob)} " if glob else "")
        )
        return f"rg -n -C2 {flags}-- {quoted_pattern} {quoted_path}"
    # grep takes one matcher: -E (regex) and -F (literal) conflict, so pick one.
    matcher = "F" if literal else "E"
    # --include matches file names, not paths: a path glob such as **/migrations/*.sql falls back to its name part.
    flags = ("-i " if ignore_case else "") + (f"--include={shlex_quote(glob.rsplit('/', 1)[-1])} " if glob else "")
    return f"grep -r{matcher}n -C2 {flags}--exclude-dir={SAVED_OUTPUT_DIRNAME} -- {quoted_pattern} {quoted_path}"
