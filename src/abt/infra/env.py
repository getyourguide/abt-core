"""Shared environment-variable parsing helpers."""

from __future__ import annotations

import os
from pathlib import Path

_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})


def env_truthy(name: str) -> bool:
    """Return whether *name* is set to a common truthy string (case-insensitive)."""
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def parse_bool_flag(raw: str) -> bool | None:
    """``True``/``False`` for recognized truthy/falsy spellings, else ``None``.

    The single owner of truthy/falsy spelling for flag-shaped strings — every
    reader (env flags, ``env_var(..., type="bool")``) goes through here so
    ``off``/``false``/``0`` all mean the same thing everywhere.
    """
    v = raw.strip().lower()
    if v in _TRUTHY:
        return True
    if v in _FALSY:
        return False
    return None


def env_flag_value(name: str) -> bool | None:
    """Canonical ABT_* boolean parsing: ``True``/``False`` for recognized strings, else ``None``.

    The single owner of truthy/falsy spelling for flag env vars — every reader
    (invocation flags, compile-cache fallbacks) goes through here so
    ``ABT_PARTIAL_PARSE=off`` means the same thing everywhere.
    """
    return parse_bool_flag(os.environ.get(name, ""))


def effective_lazy_context(cli_lazy: bool | None = None) -> bool:
    """Whether to skip re-materializing ``target/context/`` when it already exists.

    Explicit *cli_lazy* > the active invocation flags (CLI > env > ``abt.yaml`` ``flags:``,
    resolved once by :mod:`abt.commands.flags`) > ``ABT_LAZY_CONTEXT`` (no flags bound, e.g.
    a bare ``abt.artifacts.compile_manifest`` call).
    """
    if cli_lazy is not None:
        return cli_lazy
    from abt.contracts.flags import get_invocation_flags

    flags = get_invocation_flags()
    if flags is not None:
        return flags.lazy_context_cli if flags.lazy_context_cli is not None else flags.lazy_context
    return env_flag_value("ABT_LAZY_CONTEXT") is True


def partial_parse_cache_enabled() -> bool:
    """Whether partial-parse cache reads are allowed (same layering as :func:`effective_lazy_context`)."""
    from abt.contracts.flags import get_invocation_flags

    flags = get_invocation_flags()
    if flags is not None:
        return flags.partial_parse
    return env_flag_value("ABT_PARTIAL_PARSE") is not False


def load_dot_env(start_dir: str | Path | None = None) -> None:
    """Load a ``.env`` file into ``os.environ``; real environment variables always win.

    Searches *start_dir* and its ancestors for the nearest ``.env`` file. When
    *start_dir* is omitted, searches from the current working directory instead
    (used by the CLI, where the project root isn't resolved yet at this point).
    """
    from dotenv import load_dotenv

    path = _nearest_dot_env(Path(start_dir)) if start_dir is not None else _nearest_dot_env_from_cwd()
    if path:
        load_dotenv(path, override=False)


def _nearest_dot_env(start: Path) -> str | None:
    start = start.resolve()
    for directory in (start, *start.parents):
        candidate = directory / ".env"
        if candidate.is_file():
            return str(candidate)
    return None


def _nearest_dot_env_from_cwd() -> str | None:
    from dotenv import find_dotenv

    return find_dotenv(usecwd=True) or None
