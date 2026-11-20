"""Fetch, cache, and query the ``pup`` CLI's own machine-readable command spec.

``pup agent schema <domain>`` emits JSON describing every subcommand of *domain*, including
a ``read_only`` boolean per command and full arg/flag metadata. That spec is the allowlist and
the discovery surface for this package — there is no hand-maintained list of Datadog commands.

The full ``pup agent schema`` (~1.2 MB, every domain) is deliberately never fetched: it exceeds the
shared tool-output truncation ceiling (500 KB) and would be handed to ``json.loads`` already cut
off. Domain names come from ``pup agent schema --compact`` (~220 KB) instead.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache

from abt.packages.cli_runner import ensure_binary, run_argv
from abt.packages.tool_exec import EXEC_TIMEOUT
from packaging.version import Version

from ._env import pup_env

_MIN_VERSION = Version("2.0.0")
_MAX_VERSION = Version("3.0.0")  # exclusive

_DOMAIN_TOKEN = re.compile(r"[a-z][a-z0-9-]*")


class SpecError(Exception):
    """Raised when the installed ``pup`` binary's spec can't be trusted or parsed."""


class UnknownDomainError(SpecError):
    """Raised when the requested domain does not exist in pup, so callers can list the real ones."""


def _check_version(spec: dict) -> None:
    raw = str(spec.get("version") or "").strip()
    try:
        version = Version(raw)
    except Exception as exc:
        raise SpecError(f"pup reported an unparseable version {raw!r}; refusing to trust its spec.") from exc
    if not (_MIN_VERSION <= version < _MAX_VERSION):
        raise SpecError(
            f"pup {version} is outside the supported range [{_MIN_VERSION}, {_MAX_VERSION}). "
            "The read/write classification in this package is derived from pup's own spec, so "
            "an unvalidated version is an unvalidated security policy."
        )


def _require_pup() -> None:
    missing = ensure_binary("pup")
    if missing:
        raise SpecError(f"pup: {missing}. Install pup: https://docs.datadoghq.com/cli/")


def _schema_json(*argv: str) -> dict:
    """Run ``pup agent schema <argv>`` and parse it; truncation or non-JSON output raises."""
    _require_pup()
    raw = run_argv(["pup", "agent", "schema", *argv], timeout=EXEC_TIMEOUT, env=pup_env(), env_prefix="ABT_DATADOG")
    if "[OUTPUT TRUNCATED" in raw:
        raise SpecError(
            f"the pup schema for {' '.join(argv) or 'all domains'!r} was truncated before it could be parsed as "
            "JSON — this domain's command tree is unusually large. Report this; it can't be queried "
            "through this package until the truncation ceiling is addressed."
        )
    try:
        spec = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SpecError(raw.strip()[:300] or "pup returned no schema output.") from exc
    _check_version(spec)
    return spec


@lru_cache(maxsize=1)
def domain_names() -> tuple[str, ...]:
    """Every domain pup exposes, from the compact schema (names only, no flag metadata)."""
    return tuple(c["name"] for c in _schema_json("--compact").get("commands") or [])


@lru_cache(maxsize=128)
def domain_spec(domain: str) -> dict:
    """Return the parsed ``pup agent schema <domain>`` spec for *domain*.

    Cached for the process lifetime — cheap to fetch but stable within a run.
    """
    domain = domain.strip()
    if not _DOMAIN_TOKEN.fullmatch(domain):
        # Anything else would be handed to pup as a subcommand path or option.
        raise UnknownDomainError(f"{domain!r} is not a Datadog domain name.")
    try:
        return _schema_json(domain)
    except SpecError as exc:
        if "unknown command" in str(exc):
            raise UnknownDomainError(f"unknown domain {domain!r}.") from exc
        raise


def domain_root(spec: dict) -> dict | None:
    """The domain's own command node (``commands[0]``) — carries its ``subcommands`` list."""
    commands = spec.get("commands") or []
    return commands[0] if commands else None


def find_command(spec: dict, command: str) -> dict | None:
    """Resolve a possibly multi-word *command* (e.g. ``"instances list"``) via ``subcommands``.

    Returns ``None`` for an empty command, an unknown path, or an intermediate node that still
    has children (a domain node like ``workflows instances`` is not itself executable).
    """
    tokens = command.strip().split()
    if not tokens:
        return None
    node = domain_root(spec)
    if node is None:
        return None
    for token in tokens:
        children = node.get("subcommands") or []
        match = next((c for c in children if c.get("name") == token), None)
        if match is None:
            return None
        node = match
    if node.get("subcommands"):
        return None
    return node


def is_read_only(entry: dict) -> bool:
    """Fail closed: only an explicit ``True`` counts as read-only."""
    return entry.get("read_only") is True


def list_commands(spec: dict) -> list[dict]:
    """Flatten every executable command under the domain root into short summaries."""
    root = domain_root(spec)
    if root is None:
        return []
    out: list[dict] = []

    def walk(node: dict) -> None:
        children = node.get("subcommands") or []
        if not children:
            pruned = prune(node)
            out.append({k: pruned[k] for k in ("full_path", "description", "read_only")})
            return
        for child in children:
            walk(child)

    walk(root)
    return out


def prune(entry: dict) -> dict:
    """Project a command entry down to what an agent needs to call it."""
    description = str(entry.get("description") or "").split("\n\n", 1)[0].strip()
    return {
        "name": entry.get("name"),
        "full_path": entry.get("full_path"),
        "description": description,
        "read_only": entry.get("read_only"),
        "args": entry.get("args") or [],
        "flags": entry.get("flags") or [],
    }


__all__ = [
    "SpecError",
    "UnknownDomainError",
    "domain_names",
    "domain_root",
    "domain_spec",
    "find_command",
    "is_read_only",
    "list_commands",
    "prune",
]
