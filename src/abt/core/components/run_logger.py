"""Optional per-run DEBUG file logging under ``<workspace>/logs/abt.log``."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from abt.infra.cli_logging import open_log_file_handler
from abt.infra.io.private_files import ensure_private_dir
from abt.infra.redaction import RedactingFormatter


@dataclass(slots=True)
class RunFileLoggerState:
    logger: logging.Logger
    handler: RotatingFileHandler
    previous_level: int


def attach_abt_file_logger(logs_dir: Path) -> RunFileLoggerState:
    """Attach a DEBUG file handler to the ``abt`` logger namespace."""
    ensure_private_dir(logs_dir)
    abt_logger = logging.getLogger("abt")
    previous_level = abt_logger.level

    handler = open_log_file_handler(logs_dir / "abt.log")
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(RedactingFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")))

    abt_logger.addHandler(handler)
    if abt_logger.level == logging.NOTSET or abt_logger.level > logging.DEBUG:
        abt_logger.setLevel(logging.DEBUG)
    return RunFileLoggerState(logger=abt_logger, handler=handler, previous_level=previous_level)


def detach_abt_file_logger(state: RunFileLoggerState) -> None:
    state.logger.removeHandler(state.handler)
    state.handler.close()
    state.logger.setLevel(state.previous_level)


class RunLogger:
    """Attach/detach the per-run ``abt.log`` file handler (CLI-aware)."""

    __slots__ = ("_enabled", "_logs_dir", "_state")

    def __init__(self, logs_dir: Path, *, enabled: bool, cli_log_handler_active: bool) -> None:
        self._logs_dir = logs_dir
        self._enabled = bool(enabled and not cli_log_handler_active)
        self._state: RunFileLoggerState | None = None

    def attach(self) -> None:
        if self._enabled and self._state is None:
            self._state = attach_abt_file_logger(self._logs_dir)

    def detach(self) -> None:
        if self._state is not None:
            detach_abt_file_logger(self._state)
            self._state = None
