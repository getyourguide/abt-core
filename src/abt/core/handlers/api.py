"""`HandlerApi` — the typed surface every handler receives via ``context["abt"]``.

A deliberately thin wrapper: handlers can log through abt-core's redacting logger,
manually redact strings, and read the compiled manifest. No mutation surface.
Runtime state (``RunResult``, middleware registrations, credentials) is
intentionally unreachable — handlers are diagnostic side-effects, not orchestration
handlers.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from abt.infra.redaction import redact_sensitive_text
from abt.log import get_logger

if TYPE_CHECKING:
    import logging

    from abt.artifacts.models import WritableManifest


__all__ = ["HandlerApi", "HandlerLogger"]


@dataclass(frozen=True, slots=True)
class HandlerLogger:
    """Per-handler logger that converges on the shared C9 :class:`~abt.infra.redaction.RedactingFormatter`.

    Records emitted here are tagged ``abt.handler.<ClassName>`` so operators can
    grep them out of ``<workspace>/logs/abt.log`` without touching abt-core's
    core logger stream.
    """

    _logger: logging.Logger

    def debug(self, msg: str, *args: object) -> None:
        self._logger.debug(msg, *args)

    def info(self, msg: str, *args: object) -> None:
        self._logger.info(msg, *args)

    def warn(self, msg: str, *args: object) -> None:
        self._logger.warning(msg, *args)

    warning = warn

    def error(self, msg: str, *args: object) -> None:
        self._logger.error(msg, *args)


@dataclass(frozen=True, slots=True)
class HandlerApi:
    """Side-surface passed to every handler via ``context["abt"]``.

    Attributes:

    - :attr:`log` — redacting logger scoped to ``abt.handler.<ClassName>``.
    - :attr:`manifest` — read-only snapshot of the compiled project.

    Use :meth:`redact` to mask provider-prefixed API keys / Bearer headers in
    user-controlled strings before forwarding them to external sinks.

    Use :meth:`target_dir` for file writes that belong under ``<workspace>/target/``
    (respects ``--stateless`` scratch workspaces and ``--workspace`` overrides).
    """

    log: HandlerLogger
    manifest: WritableManifest | None

    @staticmethod
    def target_dir(*, project_root: str | Path | None = None) -> Path:
        """Return ``<workspace>/target`` for handler side-effect writes."""
        from abt.contracts.workspace import resolve_workspace_target_dir

        root = project_root or os.environ.get("ABT_PROJECT_ROOT", ".")
        return resolve_workspace_target_dir(project_root=root)

    @staticmethod
    def redact(text: str) -> str:
        """Mask high-confidence secret patterns in *text* via :func:`redact_sensitive_text`."""
        return redact_sensitive_text(text)

    @staticmethod
    def get_credentials(namespace: str) -> dict[str, str]:
        """Return credentials from the active profile for *namespace*.

        Reads from the same ``profiles.yaml`` credentials block that sources
        and exposures use. Returns empty dict if the namespace is missing or
        no profile is active.

        Example::

            creds = context["abt"].get_credentials("slack")
            token = creds.get("bot_token", "")
        """
        try:
            from abt.profiles._context import get_profile

            return get_profile().get_credentials(namespace)
        except Exception:
            return {}


def build_handler_api(class_name: str, *, manifest: WritableManifest | None) -> HandlerApi:
    """Assemble a :class:`HandlerApi` for one handler invocation (used by the dispatcher)."""
    return HandlerApi(
        log=HandlerLogger(_logger=get_logger(f"abt.handler.{class_name}")),
        manifest=manifest,
    )
