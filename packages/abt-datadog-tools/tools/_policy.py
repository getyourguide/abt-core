"""Pure authorization policy for the pup passthrough — no I/O, no subprocess calls.

``read_only`` in pup's own spec is necessary but not sufficient. Some commands classified
``read_only: true`` upstream are write-gate escape hatches (``pup api --method DELETE ...`` is a
raw HTTP passthrough classified read-only), and some are plain mutations that pup mislabels.
``_DENIED_DOMAINS`` closes the first gap for both tools, checked before any spec lookup;
``_MUTATING_WORDS`` closes the second by reclassifying any command named like a mutation as a write.
"""

from __future__ import annotations

import difflib

from ._spec import is_read_only

_DENIED_DOMAINS = frozenset(
    {
        # local execution / write-gate escape hatches — all classified read_only: true upstream
        "api",  # raw HTTP passthrough with --method/--input; bypasses read/write classification
        "acp",  # starts a local server process
        "alias",  # local command aliasing (alias set/import are write, but alias itself
        # is a config surface worth denying wholesale)
        "auth",  # mutates the local OAuth session this package deliberately bypasses
        "agent",  # datadog-agent daemon schema/guide, not an API domain
        "completions",  # shell completion generation, not an API domain
        "extension",  # installs/removes local pup extensions
        "runbooks",  # runs local operational runbooks
        "skills",  # installs local agent skills/subagents
        # credentials, identity, irreversible deletion
        "api-keys",
        "app-keys",
        "authn-mappings",
        "organizations",
        "users",
        "data-deletion",
        # pup 2.x domains that write to or read from the local machine
        "setup",  # writes pup/agent configuration into the working directory
        "snapshots",  # renders widget PNGs to local files
        "format",  # reads a JSON document from stdin or a local --input file
    }
)

# pup 2.4.1 marks six mutations ``read_only: true`` (security findings mute, llm-obs datasets
# batch-update|clone|restore, rum playlists sessions bulk-remove, apm adaptive-sampling set-allotment), and
# its own ``--read-only`` guard shares that label. A command whose name contains one of these words is a
# write whatever the label says, which also covers mislabels added by later pup releases. The set is
# deliberately narrow: against the 2.4.1 schema it matches exactly those six and no genuine read.
_MUTATING_WORDS = frozenset({"create", "update", "delete", "remove", "mute", "unmute", "restore", "clone", "set"})

# Read-only commands that take these flags read or write local files (``--file`` loads a request
# body from disk, ``--output-file`` saves a download). The agent has no business doing either on
# the read path; the write path keeps ``--file`` because create/update commands need it.
_READ_BLOCKED_FLAGS = frozenset({"--file", "--output-file"})

_BLOCKED_GLOBAL_FLAGS = frozenset(
    {"--output", "--agent", "--no-agent", "--no-envelope", "--jq", "--org", "--yes", "--read-only"}
)

# pup's clap parser gives --output/--yes short aliases (-o/-y) that clap also lets cluster
# with a value, e.g. `-otable`, `-o=table`, `-yo table` all set --output=table. --agent,
# --no-agent, --org and --read-only have no short alias (confirmed against `pup --help`), so
# only 'o' and 'y' need blocking here.
_BLOCKED_SHORT_FLAGS = frozenset({"o", "y"})


def is_denied_domain(domain: str) -> bool:
    return domain.strip().lower() in _DENIED_DOMAINS


def denied_domains() -> frozenset[str]:
    return _DENIED_DOMAINS


def read_blocked_flags() -> frozenset[str]:
    return _READ_BLOCKED_FLAGS


def _named_like_a_mutation(full_path: object) -> bool:
    words = str(full_path or "").replace("-", " ").split()
    return not _MUTATING_WORDS.isdisjoint(words[1:])


def classify(entry: dict) -> str:
    """``"read"`` or ``"write"``: :func:`_spec.is_read_only` unless the name says mutation (fails closed to write)."""
    if _named_like_a_mutation(entry.get("full_path")):
        return "write"
    return "read" if is_read_only(entry) else "write"


def _flag_name(token: str) -> str:
    return token.split("=", 1)[0]


def blocked_global_flag(tokens: list[str]) -> str | None:
    """First token that is a pinned global flag (long or short form), or ``None``.

    Long-form matching is exact-name, not prefix: pup (clap) accepts no abbreviation, so this
    cannot be defeated by e.g. ``--out``, and it does not false-positive on a future flag like
    ``--org-id``. Short-form matching is prefix-based on purpose: clap lets ``-o``/``-y``
    cluster with an attached value (``-otable``, ``-yo table``), so any token starting with a
    blocked short letter is rejected outright — no legitimate domain command flag is short-form
    (verified: every command's own flags are long-form only).
    """
    for token in tokens:
        if token.startswith("--"):
            if _flag_name(token) in _BLOCKED_GLOBAL_FLAGS:
                return _flag_name(token)
        elif len(token) > 1 and token[0] == "-" and token[1] in _BLOCKED_SHORT_FLAGS:
            return f"-{token[1]}"
    return None


def read_blocked_flag(tokens: list[str]) -> str | None:
    """First token naming a flag that the read path must not use, or ``None``."""
    return next((_flag_name(t) for t in tokens if _flag_name(t) in _READ_BLOCKED_FLAGS), None)


def _looks_like_flag(token: str) -> bool:
    """``--long`` or ``-s`` style; ``-5m`` and ``-1`` are values (relative times, numbers), not flags."""
    return token.startswith("--") or (len(token) > 1 and token[0] == "-" and token[1].isalpha())


def unknown_flag(entry: dict, tokens: list[str]) -> tuple[str, str | None] | None:
    """First flag token not declared on *entry*, with a close-match suggestion.

    A command that declares no flags accepts none: pup's global flags (``--jq``, ``--config``-style
    options) must not slip through just because the command is arg-only. Short flags (``-n``) are never
    declared, so they are always unknown: pup commands document long flags only.
    """
    known = [str(f.get("name")) for f in (entry.get("flags") or [])]
    for token in tokens:
        if not _looks_like_flag(token):
            continue
        name = _flag_name(token)
        if name not in known:
            suggestion = next(iter(difflib.get_close_matches(name, known, n=1)), None)
            return name, suggestion
    return None


__all__ = [
    "blocked_global_flag",
    "classify",
    "denied_domains",
    "is_denied_domain",
    "read_blocked_flag",
    "read_blocked_flags",
    "unknown_flag",
]
