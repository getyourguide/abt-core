"""Resolve ``{{ env_var(...) }}`` calls in config strings.

``{{ env_var('NAME') }}`` reads ``NAME`` from :data:`os.environ`. ``NAME`` unset
and no default given raises :class:`~abt.exceptions.EnvVarResolutionError` immediately —
there is no "leave it unresolved and check later" state::

    {{ env_var('GITHUB_MCP_TOKEN') }}
    {{ env_var('GITHUB_MCP_TOKEN', 'ghp_devtoken') }}
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Final

from abt.exceptions import EnvVarResolutionError

# env_var(name) / env_var(name, default) grammar — deliberately not real Jinja:
# abt/runtime must stay Jinja-free (rendering is a compile-time-only concern —
# see tests/unit/test_runtime_no_jinja_guard.py), and this resolves at runtime
# (profiles.yaml, MCP source JSON, approvals resource config).
_ENV_VAR_RE: Final = re.compile(
    r"""\{\{\s*env_var\(\s*
        (?P<q1>['"])(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?P=q1)
        \s*(?:,\s*(?P<q2>['"])(?P<default>.*?)(?P=q2)\s*)?
    \)\s*\}\}""",
    re.VERBOSE,
)

# A leftover `{{ env_var(` opener after substitution means a malformed call; a bare
# "env_var(" substring elsewhere (plain text, or a resolved value that happens to contain
# it) is not a template and must pass through untouched.
_UNRESOLVED_ENV_VAR_RE: Final = re.compile(r"\{\{\s*env_var\(")


#: Env vars read through ``env_var()`` during the active :func:`record_env_reads` scope:
#: ``{name: value-or-None}``. Compile records these so a cached manifest is invalidated
#: when any of them changes (see :mod:`abt.artifacts.partial_parse`).
_env_reads: ContextVar[dict[str, str | None] | None] = ContextVar("abt_env_var_reads", default=None)


@contextmanager
def record_env_reads() -> Iterator[dict[str, str | None]]:
    """Collect every ``env_var()`` lookup inside this scope — Jinja templates and the
    ``mcps/*.json``/``profiles.yaml`` resolver alike (threads via ``copy_context``)."""
    reads: dict[str, str | None] = {}
    token = _env_reads.set(reads)
    try:
        yield reads
    finally:
        _env_reads.reset(token)


def read_env(name: str) -> str | None:
    """``os.environ.get(name)``, recorded for the active :func:`record_env_reads` scope."""
    value = os.environ.get(name)
    reads = _env_reads.get()
    if reads is not None:
        reads[name] = value
    return value


def _resolve_env_var_match(m: re.Match[str], missing: list[str] | None = None) -> str:
    name = m.group("name")
    value = read_env(name)
    if value is not None:
        return value
    default = m.group("default")
    if default is not None:
        return default
    if missing is not None:
        missing.append(name)
        return ""
    raise EnvVarResolutionError(
        f"env_var: environment variable {name!r} is not set and no default was given.",
        code="E_ENV_VAR_MISSING",
    )


def resolve_value(text: str, *, missing: list[str] | None = None) -> str:
    """Replace every ``{{ env_var(...) }}`` call in *text*; plain text passes through untouched.

    With *missing*, an unset variable without a default is appended to it and replaced by ``""`` instead of
    raising, so a caller that only validates can keep going; the result is then not a usable value.
    """
    if "env_var(" not in text:
        return text
    rendered = _ENV_VAR_RE.sub(lambda m: _resolve_env_var_match(m, missing), text)
    if _UNRESOLVED_ENV_VAR_RE.search(rendered):
        raise EnvVarResolutionError(
            f"Malformed env_var(...) template: {text!r}. Expected "
            "{{ env_var('NAME') }} or {{ env_var('NAME', 'default') }}.",
            code="E_ENV_VAR_TEMPLATE",
        )
    return rendered


def deep_resolve(obj: Any, *, missing: list[str] | None = None) -> Any:
    """Recursively resolve ``{{ env_var(...) }}`` in every string under *obj* (dict/list/tree).

    *missing* is forwarded to :func:`resolve_value`.
    """
    if isinstance(obj, str):
        return resolve_value(obj, missing=missing)
    if isinstance(obj, dict):
        return {k: deep_resolve(v, missing=missing) for k, v in obj.items()}
    if isinstance(obj, list):
        return [deep_resolve(v, missing=missing) for v in obj]
    return obj
