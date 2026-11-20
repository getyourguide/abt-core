"""``@isolated_tool`` tools: declaration, compile-time checks, and pointing a tool at its executor."""

from __future__ import annotations

import asyncio
import functools
import inspect
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from abt.contracts.tools import IsolatedToolCall, ToolIsolation
from abt.isolation import ISOLATION_METADATA_KEY
from abt.packages.tool_executors import UvExecutor

__all__ = [
    "build_isolation",
    "normalize_requirements",
    "require_uv",
    "tool_isolation",
    "validate_isolated_tool",
    "wrap_isolated_tool",
]


_EXECUTOR = UvExecutor()
_GIT_SCHEMES = ("git+https", "git+ssh")
_URL_USERINFO = re.compile(r"://[^/@\s]+@")
_URL_QUERY_OR_FRAGMENT = re.compile(r"[?#]\S*")


def _shown(raw: str) -> str:
    # Errors reach consoles and logs; a token pasted into a URL (userinfo, query or fragment) must not.
    return _URL_QUERY_OR_FRAGMENT.sub("?***", _URL_USERINFO.sub("://***@", raw))


def _check_git_url(raw: str, url: str) -> None:
    """Accept ``git+https://host/org/repo.git@<tag-or-sha>`` and ``git+ssh://git@host/...``; nothing else."""
    shown = _shown(raw)
    parts = urlsplit(url)
    if parts.scheme not in _GIT_SCHEMES:
        raise ValueError(f"requirement {shown!r}: only git+https and git+ssh URLs are supported (or a package name)")
    # manifest.json records the requirement, so a token in the URL would be written to disk; use the host's git credentials.
    if parts.password is not None or (
        parts.username is not None and (parts.scheme != "git+ssh" or parts.username != "git")
    ):
        raise ValueError(f"requirement {shown!r}: remove the credentials from the URL; git uses the host's own")
    base, _, ref = parts.path.rpartition("@")
    if not parts.hostname or not base or not ref or ref.startswith("-"):  # a tag may contain "/"
        raise ValueError(
            f"requirement {shown!r}: pin a tag or commit, e.g. 'name @ git+https://host/org/repo.git@v1.2.3'"
        )
    if parts.query or (parts.fragment and not re.fullmatch(r"subdirectory=[\w./-]+", parts.fragment)):
        raise ValueError(f"requirement {shown!r}: only '#subdirectory=<path>' is supported after the ref")


def normalize_requirements(requires: Iterable[str]) -> list[str]:
    """PEP 508 requirements, canonical and sorted; URLs must be git tag/commit pins, local paths are rejected."""
    out: set[str] = set()
    for raw in requires:
        try:
            req = Requirement(raw)
        except InvalidRequirement as exc:
            raise ValueError(f"invalid requirement {_shown(raw)!r}: {_shown(str(exc))}") from exc
        if req.url:
            _check_git_url(raw, req.url)
        req.name = canonicalize_name(req.name)
        out.add(str(req))
    if not out:
        raise ValueError("requires= must list at least one package")
    return sorted(out)


def build_isolation(declaration: Mapping[str, Any]) -> ToolIsolation:
    """Compile a decorator declaration into its manifest record; raises ``ValueError`` on a bad declaration."""
    try:
        return ToolIsolation(
            requires=tuple(normalize_requirements(declaration.get("requires") or [])),
            python=declaration.get("python"),  # unset stays unset: the host's version when the environment is built
            env=tuple(sorted(set(declaration.get("env") or []))),
            credentials=tuple(sorted(set(declaration.get("credentials") or []))),
        )
    except ValueError as exc:  # pydantic's ValidationError is one
        raise ValueError(f"invalid @isolated_tool declaration: {exc}") from exc


def tool_isolation(tool: Any) -> ToolIsolation | None:
    declaration = (getattr(tool, "metadata", None) or {}).get(ISOLATION_METADATA_KEY)
    return build_isolation(declaration) if declaration else None


def validate_isolated_tool(tool: Any) -> list[str]:
    """Reasons *tool* cannot run out of process; empty when it can."""
    problems: list[str] = []
    try:
        tool_isolation(tool)
    except ValueError as exc:
        return [str(exc)]
    if sys.platform == "win32":
        return ["@isolated_tool is not supported on Windows yet"]
    if getattr(tool, "response_format", "content") != "content":
        problems.append("response_format='content_and_artifact' is not supported")
    fn = getattr(tool, "func", None) or getattr(tool, "coroutine", None)
    if fn is None:
        return [*problems, "only function tools (@tool) can be isolated"]
    try:
        public = set(tool.tool_call_schema.model_json_schema().get("properties", {}))
    except Exception:  # dict-based args_schema or a schema pydantic cannot render
        public = set(getattr(tool, "args", {}))
    parameters = inspect.signature(fn).parameters
    if any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in parameters.values()):
        problems.append("*args and **kwargs parameters are not supported")
    hidden = sorted(
        name
        for name, param in parameters.items()
        if name not in public and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
    )
    if hidden:
        problems.append(
            f"parameters {hidden} are filled in by the runtime (ToolRuntime, config, callbacks, injected args), "
            "which a separate process cannot receive"
        )
    return problems


def require_uv() -> None:
    """Raise ``IsolatedToolError`` with the install hint when ``uv`` is not on ``PATH``."""
    _EXECUTOR.check()


def _credentials(iso: ToolIsolation) -> dict[str, dict[str, str]]:
    if not iso.credentials:
        return {}
    from abt.runtime_context import get_profile

    profile = get_profile()
    return {ns: profile.get_credentials(ns) for ns in iso.credentials}


def wrap_isolated_tool(tool: Any, iso: ToolIsolation, *, module_file: Path) -> None:
    """Point *tool*'s sync and async functions at its executor; the schema ``@tool`` derived stays untouched.

    ``uv`` being installed is checked now, so a missing one fails when the agent is built; the environment itself
    is built on the tool's first call in the run.
    """
    _EXECUTOR.check()

    def call(signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        bound = signature.bind(*args, **kwargs)
        return _EXECUTOR.run(
            iso,
            IsolatedToolCall(
                module_file=module_file,
                tool_name=tool.name,
                arguments=dict(bound.arguments),
                credentials=_credentials(iso),
            ),
        )

    if tool.func is not None:
        sync_fn = tool.func
        sync_sig = inspect.signature(sync_fn)

        @functools.wraps(sync_fn)
        def sync_stub(*args: Any, **kwargs: Any) -> Any:
            return call(sync_sig, args, kwargs)

        tool.func = sync_stub
    if tool.coroutine is not None:
        async_fn = tool.coroutine
        async_sig = inspect.signature(async_fn)

        @functools.wraps(async_fn)
        async def async_stub(*args: Any, **kwargs: Any) -> Any:
            return await asyncio.to_thread(call, async_sig, args, kwargs)

        tool.coroutine = async_stub
