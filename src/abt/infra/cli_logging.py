"""Shared CLI/SDK logging configuration and file capture."""

from __future__ import annotations

import contextlib
import contextvars
import copy
import itertools
import logging
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO

from abt.contracts.workspace import resolve_agent_workspace_dir
from abt.infra.io.private_files import create_private_file, ensure_private_dir
from abt.infra.redaction import RedactingFormatter
from abt.infra.run_identity import get_run_id
from abt.log import JsonLineFormatter, json_logging_enabled
from abt.project_root import resolve_project_root

# Console/file format including the active run id. Lines emitted outside any
# run scope (e.g. watch reconcile) render ``run=-``.
_LOG_FORMAT = "%(asctime)s [%(levelname)s] [run=%(run_id)s] %(name)s: %(message)s"

# Per file; the oldest of the ``_LOG_BACKUP_COUNT`` rotated copies (``abt.log.1`` ...) is dropped first.
_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_BACKUP_COUNT = 5

_CLI_CONSOLE_HANDLER_NAME = "abt-cli-console"
_FILE_CAPTURE_HANDLER_NAME = "abt-file-capture"


_last_log_file: Path | None = None
# A --stateless run captures into a scratch directory that is deleted on exit, so that log is not a
# place the user can read the traceback later.
_ephemeral_logs: contextvars.ContextVar[bool] = contextvars.ContextVar("abt_ephemeral_logs", default=False)


@contextmanager
def ephemeral_logs_scope() -> Iterator[None]:
    """Mark the block's file capture as temporary: the console keeps the tracebacks and no log file is advertised."""
    token = _ephemeral_logs.set(True)
    try:
        yield
    finally:
        _ephemeral_logs.reset(token)


def last_cli_log_file() -> Path | None:
    """The ``abt.log`` the latest file capture wrote to, if it still exists (a ``--stateless`` run has none)."""
    if _ephemeral_logs.get() or _last_log_file is None or not _last_log_file.exists():
        return None
    return _last_log_file


def _file_capture_active() -> bool:
    return not _ephemeral_logs.get() and any(
        h.get_name() == _FILE_CAPTURE_HANDLER_NAME
        for logger in (logging.getLogger(), logging.getLogger("abt"))
        for h in logger.handlers
    )


class _NoTracebackFormatter(logging.Formatter):
    """Console format without the exception block while ``<workspace>/logs/abt.log`` is keeping it.

    Without a file capture (``--stateless``) the console is the only place the traceback can go, so it stays.
    The record is copied because ``logging`` caches the rendered traceback on it (``exc_text``), which
    the file handler would otherwise inherit or lose depending on handler order.
    """

    def format(self, record: logging.LogRecord) -> str:
        if (record.exc_info or record.exc_text or record.stack_info) and _file_capture_active():
            record = copy.copy(record)
            record.exc_info = record.exc_text = record.stack_info = None
        return super().format(record)


class RunIdLogFilter(logging.Filter):
    """Inject the active correlation id onto every record as ``run_id``.

    structlog binds ``run_id`` via contextvars, but plain stdlib loggers and the
    format string never see it. Reading :func:`get_run_id` here surfaces the id
    on *all* records — structlog and stdlib alike — so the format string can
    render it. Defaults to ``-`` when no run scope is active.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = getattr(record, "run_id", None) or get_run_id() or "-"
        return True


class _ThirdPartyDebugFilter(logging.Filter):
    """Drop DEBUG records from loggers outside the ``abt`` namespace.

    Root-level file capture sees every library. ``--debug`` is a request for *abt's* debug
    instrumentation; library DEBUG output is wire-level (botocore's signed-request dump, urllib3
    connection chatter) and is the one place credentials and payloads turn up in a file people
    attach to bug reports. Project loggers still reach the file at INFO+.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.INFO or record.name.partition(".")[0] == "abt"


def _file_log_level(logger: logging.Logger) -> int:
    """File capture level: DEBUG when *logger* admits DEBUG, else INFO."""
    return logging.DEBUG if logger.isEnabledFor(logging.DEBUG) else logging.INFO


def _capture_file_level(*, debug: bool | None, logger: logging.Logger) -> int:
    """Resolve file-handler level; explicit *debug* wins over logger effective level."""
    if debug is True:
        return logging.DEBUG
    if debug is False:
        return logging.INFO
    return _file_log_level(logger)


def host_configured_root_logging() -> bool:
    """True when the root logger carries a handler abt did not install.

    The CLI's own console handler must not count: treating it as host logging confines the
    file capture to the ``abt`` logger and drops every project logger (``middlewares/``,
    ``tools/``, ...) from ``abt.log``.
    """
    return any(h.get_name() != _CLI_CONSOLE_HANDLER_NAME for h in logging.getLogger().handlers)


def logging_handler_reachable(logger_name: str) -> bool:
    """True when a record from *logger_name* reaches a handler other than abt's own ``abt.log`` capture.

    The capture is a file, not a console: a service whose only handler is that capture still prints
    nothing, so it must not read as "the application configured logging". Walks the propagation chain
    the way :meth:`logging.Logger.hasHandlers` does.
    """
    logger: logging.Logger | None = logging.getLogger(logger_name)
    while logger is not None:
        if any(h.get_name() != _FILE_CAPTURE_HANDLER_NAME for h in logger.handlers):
            return True
        logger = logger.parent if logger.propagate else None
    return False


def configure_cli_logging(*, debug: bool, final_response: bool, console_level: int | None = None) -> None:
    """Configure console logging similar to dbt's debug behavior.

    Normal runs keep the terminal quiet (ERROR+ on console). Operational detail
    (INFO/WARNING) is written to ``<workspace>/logs/abt.log`` when file capture
    is active. ``--debug`` adds ``abt.*`` DEBUG to the file and mirrors everything on
    the console. ``--final-response`` keeps the console at ERROR.

    Long-running foreground commands (e.g. ``abt watch``) pass an explicit
    *console_level* to surface progress on the console; when it is more verbose
    than the computed root level, root is lowered to admit it (otherwise the
    root logger would filter records before they reach the console handler).
    """
    console_level_is_default = console_level is None
    if final_response:
        computed_console = logging.ERROR
        root_level = logging.DEBUG if debug else logging.ERROR
    elif debug:
        computed_console = logging.DEBUG
        root_level = logging.DEBUG
    else:
        computed_console = logging.ERROR
        root_level = logging.INFO

    # final_response owns the console (must stay quiet for response rendering), so an
    # explicit console_level only applies to normal/long-running runs.
    if console_level is None or final_response:
        console_level = computed_console
    else:
        root_level = min(root_level, console_level)

    handler = logging.StreamHandler()
    handler.set_name(_CLI_CONSOLE_HANDLER_NAME)
    handler.setLevel(console_level)
    # A one-shot command ends with its own one-line error; the traceback above it only buries that line.
    # Long-running foreground commands (explicit *console_level*) have no such line and keep it.
    console_format: logging.Formatter = (
        _NoTracebackFormatter(_LOG_FORMAT) if not debug and console_level_is_default else logging.Formatter(_LOG_FORMAT)
    )
    handler.setFormatter(RedactingFormatter(JsonLineFormatter() if json_logging_enabled() else console_format))
    handler.addFilter(RunIdLogFilter())
    logging.basicConfig(level=root_level, handlers=[handler], force=True)
    logging.getLogger().setLevel(root_level)


def resolve_workspace_base(project_root: str, workspace: str | None) -> Path:
    """Match ``ProjectContext`` workspace: explicit workspace, then override/env, else project root."""
    if workspace:
        return Path(workspace).resolve()
    return resolve_agent_workspace_dir(project_root=resolve_project_root(project_root))


_CLI_LOG_HANDLER_ENV = "ABT_CLI_LOG_HANDLER_ACTIVE"

# Process-global state, but captures overlap (``abt watch``: an outer service capture, plus one per
# dispatch): restore the env marker, and a logger's level, only when the last capture using it exits
# (while any is live the logger sits at the most verbose level one of them asked for), else an inner
# capture's values leak for good or its exit un-does an outer capture's level.
_capture_lock = threading.Lock()
_capture_ids = itertools.count()
_env_captures = 0
_saved_env: str | None = None
_logger_captures: dict[str, tuple[int, dict[int, int | None]]] = {}  # name -> (level to restore, id -> asked level)
_live_log_files: dict[Path, tuple[int, list[Callable[[], None]]]] = {}  # abt.log path -> (users, cleanups)


def _apply_level(logger: logging.Logger, restore: int, asked: dict[int, int | None]) -> None:
    levels = [level for level in asked.values() if level is not None]
    logger.setLevel(min(levels) if levels else restore)


def _begin_capture(logger: logging.Logger, capture_level: int, *, only_lower: bool) -> int:
    """Register a capture on *logger*; ``only_lower`` captures never raise the level (the root logger's rule)."""
    global _env_captures, _saved_env
    with _capture_lock:
        if _env_captures == 0:
            _saved_env = os.environ.get(_CLI_LOG_HANDLER_ENV)
        _env_captures += 1
        os.environ[_CLI_LOG_HANDLER_ENV] = "1"
        restore, asked = _logger_captures.setdefault(logger.name, (logger.level, {}))
        capture_id = next(_capture_ids)
        asked[capture_id] = None if only_lower and restore <= capture_level else capture_level
        _apply_level(logger, restore, asked)
        return capture_id


def _end_capture(logger: logging.Logger, capture_id: int) -> None:
    global _env_captures
    with _capture_lock:
        _env_captures -= 1
        if _env_captures == 0:
            if _saved_env is None:
                os.environ.pop(_CLI_LOG_HANDLER_ENV, None)
            else:
                os.environ[_CLI_LOG_HANDLER_ENV] = _saved_env
        restore, asked = _logger_captures[logger.name]
        del asked[capture_id]
        if asked:
            _apply_level(logger, restore, asked)
        else:
            del _logger_captures[logger.name]
            logger.setLevel(restore)


def _log_file(workspace_base: Path) -> Path:
    return workspace_base / "logs" / "abt.log"


@contextlib.contextmanager
def _rollover_lock(directory: str) -> Iterator[None]:
    """Hold an exclusive advisory lock on *directory* (POSIX); a no-op where ``fcntl`` is missing (Windows).

    The directory itself is locked so no lock file shows up next to the logs.
    """
    try:
        import fcntl
    except ImportError:
        yield
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing releases the lock


class _SharedRotatingFileHandler(RotatingFileHandler):
    """A size-rotated log that several ``abt`` processes append to.

    Each process rotates on its own, so a process whose file another one just rotated would keep writing into
    the renamed copy (a long-running service's records then drift into ``abt.log.1`` and out of the backup
    window) and, seeing a full file, rotate the new one again. The handler checks that its open file is still
    the one at the path before it decides to rotate, and follows the rotation when it is not. The rollover itself
    runs under a lock file shared by the processes, with that check repeated inside it, so rollovers never
    overlap (on Windows, which has no ``fcntl``, they can, and an overlap loses a rotated copy).
    """

    def _remember_open_file(self) -> None:
        st = os.fstat(self.stream.fileno()) if self.stream is not None else None
        self._open_file = (st.st_dev, st.st_ino) if st is not None else None

    def _open(self) -> IO[str]:
        # Creation, and every rotation, go through here: the log can hold prompt and tool-output fragments.
        # ``logs/`` is recreated because a git-sync repoint swaps in a checkout without the git-ignored one. Only that
        # leaf: a workspace that is gone for good is a failure to report, not a tree to bring back.
        path = Path(self.baseFilename)
        if path.parent.parent.is_dir():
            ensure_private_dir(path.parent)
        create_private_file(path)
        stream = super()._open()
        self.stream = stream
        self._remember_open_file()
        return stream

    def _follow_rotation(self) -> bool:
        """Reopen the file at the path if another process replaced it; whether that happened."""
        if self.stream is None or self._open_file == self._file_at_path():
            return False
        # Cleared before reopening so that a failed reopen (the directory is gone) leaves no closed stream
        # behind: the next record opens afresh, and this one reaches ``handleError`` like any write failure.
        stale, self.stream = self.stream, None
        with contextlib.suppress(OSError):
            stale.close()
        self.stream = self._open()
        return True

    def shouldRollover(self, record: logging.LogRecord) -> bool:
        # Runs under the handler lock, inside ``emit``'s try/except.
        self._follow_rotation()
        return super().shouldRollover(record)

    def doRollover(self) -> None:
        # The lock makes the "is this still my file" check and the rename one step across processes: two
        # rollovers that overlapped would delete the copy the other had just made.
        with _rollover_lock(os.path.dirname(self.baseFilename) or "."):
            if not self._follow_rotation():
                super().doRollover()

    def _file_at_path(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.baseFilename)
        except OSError:
            return None
        return (st.st_dev, st.st_ino)


def open_log_file_handler(path: Path) -> RotatingFileHandler:
    """Open ``abt.log`` for appending, rotated by size.

    Never truncate: another ``abt`` command in the same project, or a restarted service, must not wipe what a
    running service (or its crash) just logged. Handlers in other processes follow each other's rotation.
    """
    return _SharedRotatingFileHandler(
        path, mode="a", maxBytes=_LOG_MAX_BYTES, backupCount=_LOG_BACKUP_COUNT, encoding="utf-8"
    )


def _enter_log_file(key: Path, cleanup: Callable[[], None] | None = None) -> None:
    with _capture_lock:
        users, cleanups = _live_log_files.get(key, (0, []))
        if cleanup is not None:
            cleanups.append(cleanup)
        _live_log_files[key] = (users + 1, cleanups)


def _leave_log_file(key: Path) -> None:
    """Drop one user of *key*; the last one out closes the handlers, so the file outlives whichever exits first."""
    with _capture_lock:
        users, cleanups = _live_log_files[key]
        if users > 1:
            _live_log_files[key] = (users - 1, cleanups)
            return
        del _live_log_files[key]
    for cleanup in cleanups:  # outside the lock: they re-enter it through ``_end_capture``
        cleanup()


def file_capture_active(workspace_base: Path) -> bool:
    """Whether a capture is writing ``<workspace>/logs/abt.log`` right now.

    A second capture on the same path would let two handlers interleave at independent file offsets and
    rotate the file under each other.
    """
    with _capture_lock:
        return _log_file(workspace_base).resolve() in _live_log_files


@contextmanager
def join_file_capture(workspace_base: Path) -> Iterator[bool]:
    """Yield ``True`` and keep the capture already writing ``abt.log`` open for the block; ``False`` if none is.

    Check-and-join is one step, so the capture cannot end between "someone owns it" and "I rely on it".
    """
    key = _log_file(workspace_base).resolve()
    with _capture_lock:
        users, cleanups = _live_log_files.get(key, (0, []))
        if users:
            _live_log_files[key] = (users + 1, cleanups)
    if not users:
        yield False
        return
    try:
        yield True
    finally:
        _leave_log_file(key)


@contextmanager
def cli_file_log_capture(
    workspace_base: Path,
    *,
    abt_logger_only: bool = False,
    debug: bool | None = None,
):
    """Capture invocation logs into ``<workspace>/logs/abt.log``.

    Secrets redaction (C9): the file handler's output goes through
    :class:`~abt.infra.redaction.RedactingFormatter` (messages and tracebacks), the
    same pass as the console handler and the CLI facade.

    When *abt_logger_only* is true (SDK embedding), attach the handler to the
    ``abt`` logger only so host application logging is not reconfigured.

    Root capture records every logger at INFO+ but DEBUG only from ``abt.*``, so ``--debug`` never
    persists library wire dumps (see :class:`_ThirdPartyDebugFilter`).
    """
    log_file = _log_file(workspace_base)
    ensure_private_dir(log_file.parent)
    handler = open_log_file_handler(log_file)
    handler.set_name(_FILE_CAPTURE_HANDLER_NAME)
    handler.setFormatter(RedactingFormatter(logging.Formatter(_LOG_FORMAT)))
    handler.addFilter(RunIdLogFilter())

    if abt_logger_only:
        target = logging.getLogger("abt")
    else:
        target = logging.getLogger()
        handler.addFilter(_ThirdPartyDebugFilter())
    capture_level = _capture_file_level(debug=debug, logger=target)
    handler.setLevel(capture_level)
    capture_id = _begin_capture(target, capture_level, only_lower=not abt_logger_only)

    def release() -> None:
        target.removeHandler(handler)
        handler.close()
        _end_capture(target, capture_id)

    key = log_file.resolve()
    global _last_log_file
    _last_log_file = key
    _enter_log_file(key, release)
    try:
        target.addHandler(handler)
        yield
    finally:
        _leave_log_file(key)


@contextmanager
def service_file_log_capture(workspace_base: Path, *, debug: bool | None = None):
    """Own ``<workspace>/logs/abt.log`` for a long-lived service, unless an enclosing capture already does.

    ``abt watch`` wraps its runner in :func:`cli_file_log_capture`; an SDK host calling
    ``WatchRunner(...).run()`` does not. Both end up with exactly one capture, so the dispatches the
    service runs never reopen (and truncate) the file themselves. ``abt_logger_only`` because an
    embedding host owns its root logger.
    """
    with join_file_capture(workspace_base) as joined:
        if joined:
            yield
    if joined:
        return
    with cli_file_log_capture(workspace_base, abt_logger_only=True, debug=debug):
        yield


__all__ = [
    "cli_file_log_capture",
    "configure_cli_logging",
    "file_capture_active",
    "host_configured_root_logging",
    "join_file_capture",
    "logging_handler_reachable",
    "resolve_workspace_base",
    "service_file_log_capture",
]
