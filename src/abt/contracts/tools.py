"""Serialisable manifest record for a Python tool (no abt.* imports)."""

from __future__ import annotations

import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "PACKAGE_ORIGIN_PREFIX",
    "PROJECT_TOOL_ORIGIN",
    "IsolatedRunScope",
    "IsolatedToolCall",
    "ToolImportFailure",
    "ToolIsolation",
    "ToolResource",
    "current_isolated_run",
    "isolated_run_scope",
    "package_origin",
]

#: ``ToolResource.origin`` of a tool from the project's own ``paths.tools`` directory.
PROJECT_TOOL_ORIGIN = "project"
#: ``ToolResource.origin`` of a package tool is this prefix plus the package's directory name, so a package
#: installed as ``.abt_packages/project`` cannot be mistaken for the project's own tools.
PACKAGE_ORIGIN_PREFIX = "package:"


def package_origin(package_dir_name: str) -> str:
    return f"{PACKAGE_ORIGIN_PREFIX}{package_dir_name}"


def _is_bare_name(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and "/" not in value and "\\" not in value


class ToolIsolation(BaseModel):
    """``@isolated_tool`` declaration of a tool, as compiled: what its own Python environment is built from."""

    model_config = ConfigDict(frozen=True)

    #: PEP 508 requirements, normalised and sorted.
    requires: tuple[str, ...]
    #: ``major.minor`` of the environment's interpreter; unset means the host's when the environment is built.
    python: str | None = Field(default=None, pattern=r"^\d+\.\d+$")
    #: Host environment variable names the tool may read.
    env: tuple[str, ...] = ()
    #: ``credentials.<namespace>`` blocks of the profile the tool may read.
    credentials: tuple[str, ...] = ()


@dataclass(frozen=True)
class IsolatedToolCall:
    """One call of an isolated tool: everything an executor needs to run it, in plain data."""

    #: Source file of the module that defines the tool (it is imported where the tool runs).
    module_file: Path
    tool_name: str
    #: JSON-compatible arguments, already validated against the tool's schema.
    arguments: dict[str, Any]
    #: The declared ``credentials.<namespace>`` blocks, resolved by the host.
    credentials: dict[str, dict[str, str]] = field(default_factory=dict)


_logger = logging.getLogger(__name__)

_SCRATCH_PREFIX = "abt-isolated-"
_LOCK_FILE = ".lock"
#: A directory younger than this is never swept: its owner may not have taken the lock yet.
_SWEEP_MIN_AGE_SECONDS = 60.0


def _hold_lock(directory: Path) -> int | None:
    """Lock *directory* until the returned descriptor is closed, or the process dies by any means.

    The kernel drops a dead process's lock, so a directory nobody holds belongs to a run that was killed
    without cleaning up (SIGKILL, an OOM kill); the next run sweeps it.
    """
    if sys.platform == "win32":
        return None
    import fcntl

    fd = os.open(directory / _LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _abandoned(directory: str) -> bool:
    """True when *directory* is an old scratch directory whose lock nobody holds."""
    import fcntl

    try:
        if time.time() - os.stat(directory).st_mtime < _SWEEP_MIN_AGE_SECONDS:
            return False
        fd = os.open(os.path.join(directory, _LOCK_FILE), os.O_RDWR)
    except OSError:  # not ours, not a scratch directory, or already gone
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:  # held: its run is alive
        os.close(fd)
        return False
    os.close(fd)
    return True


def _sweep_abandoned() -> None:
    """Delete scratch directories left by runs that were killed before their ``finally`` could run."""
    if sys.platform == "win32":
        return
    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            stale = [e.path for e in entries if e.name.startswith(_SCRATCH_PREFIX) and e.is_dir(follow_symlinks=False)]
    except OSError:
        return
    for path in stale:
        if _abandoned(path):
            shutil.rmtree(path, ignore_errors=True)


class IsolatedRunScope:
    """Scratch space of one agent run: isolated environments built for it live here and are wiped with it.

    The directory is created on first use, so runs without isolated tools touch nothing. Processes started for
    the run register a cleanup, so ending the run (also by cancellation) stops them before the files go.
    """

    def __init__(self) -> None:
        self._dir: Path | None = None
        self._lock_fd: int | None = None
        self._closed = False
        self._cleanups: set[Callable[[], None]] = set()
        self._lock = threading.Lock()
        #: Serialises environment builds, so concurrent first calls share one.
        self.build_lock = threading.Lock()

    def directory(self) -> Path:
        with self._lock:
            if self._closed:
                raise RuntimeError("the agent run that owned this isolated environment has ended")
            if self._dir is None:
                _sweep_abandoned()
                self._dir = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX))
                self._lock_fd = _hold_lock(self._dir)
            return self._dir

    def add_cleanup(self, cleanup: Callable[[], None]) -> Callable[[], None]:
        """Run *cleanup* when the run ends; returns the call that withdraws it."""
        with self._lock:
            if not self._closed:
                self._cleanups.add(cleanup)
                return lambda: self._withdraw(cleanup)
        cleanup()
        raise RuntimeError("the agent run that owned this isolated environment has ended")

    def _withdraw(self, cleanup: Callable[[], None]) -> None:
        with self._lock:
            self._cleanups.discard(cleanup)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            cleanups, self._cleanups = list(self._cleanups), set()
            directory, self._dir = self._dir, None
            lock_fd, self._lock_fd = self._lock_fd, None
        for cleanup in cleanups:
            try:
                cleanup()
            except Exception:
                _logger.exception("could not stop an isolated tool process at the end of the run")
        if directory is not None:
            shutil.rmtree(directory, onexc=lambda _fn, path, exc: _logger.warning("could not remove %s: %s", path, exc))
        if lock_fd is not None:
            os.close(lock_fd)


#: The run a tool call belongs to; unset outside one (a tool called directly), where an executor scopes to the call.
current_isolated_run: ContextVar[IsolatedRunScope | None] = ContextVar("current_isolated_run", default=None)


@contextmanager
def isolated_run_scope() -> Iterator[IsolatedRunScope]:
    """Bind a scope for the duration of the block; a block inside another run joins that run's scope."""
    active = current_isolated_run.get()
    if active is not None:
        yield active
        return
    scope = IsolatedRunScope()
    token = current_isolated_run.set(scope)
    try:
        yield scope
    finally:
        current_isolated_run.reset(token)
        scope.close()


class ToolResource(BaseModel):
    """One Python tool found at compile time (``WritableManifest.tools``)."""

    model_config = ConfigDict(frozen=True)

    name: str
    description: str = ""
    args_schema: dict[str, Any] = Field(default_factory=dict)
    #: ``PROJECT_TOOL_ORIGIN``, else ``package_origin()`` of the installed package's directory under ``.abt_packages/``.
    origin: str
    #: File name of the module that exposes the tool in the origin's ``tools/`` directory (``__init__.py`` for a package).
    file: str
    #: Set when the tool runs in its own environment (``@isolated_tool``).
    isolation: ToolIsolation | None = None

    # The runtime imports ``<origin tools dir>/<file>``; a manifest from elsewhere must not be able to point that
    # at an arbitrary path, so both fields are held to plain names.
    @field_validator("origin")
    @classmethod
    def _origin_is_project_or_a_package_dir(cls, value: str) -> str:
        if value != PROJECT_TOOL_ORIGIN and not (
            value.startswith(PACKAGE_ORIGIN_PREFIX) and _is_bare_name(value[len(PACKAGE_ORIGIN_PREFIX) :])
        ):
            raise ValueError(
                f"origin must be {PROJECT_TOOL_ORIGIN!r} or {PACKAGE_ORIGIN_PREFIX}<directory>, got {value!r}"
            )
        return value

    @field_validator("file")
    @classmethod
    def _file_is_a_module_name(cls, value: str) -> str:
        if not (_is_bare_name(value) and value.endswith(".py")):
            raise ValueError(f"file must be a module file name, got {value!r}")
        return value


class ToolImportFailure(BaseModel):
    """A tool module that failed to import at compile (``WritableManifest.tool_import_errors``).

    Its tools never reach ``manifest.tools``, so this is what lets the runtime say why an agent's tool is missing.
    """

    model_config = ConfigDict(frozen=True)

    message: str
    #: Tool names the module declares, read statically; empty when they cannot be determined.
    tool_names: list[str] = Field(default_factory=list)
