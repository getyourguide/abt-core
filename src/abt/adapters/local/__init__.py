"""Local file exposure dispatcher."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.adapters._config import parse_bool
from abt.core.orchestrator import RunResult
from abt.exposures.dispatcher import build_exposure_payload
from abt.exposures.dispatcher import exposure_dispatcher as _exposure_dispatcher
from abt.log import get_logger

logger = get_logger(__name__)

_APPEND_SEPARATOR = "\n---\n"


@_exposure_dispatcher("local")
def local_dispatcher(
    *,
    result: RunResult,
    config: dict[str, Any],
    credentials: dict[str, str],
) -> None:
    """Write agent output to a local file.

    Required config:
    - ``path``: destination file path (absolute or relative to the current working directory).
      Supports Jinja template vars: ``"{{ var('output_dir') }}/report.md"``.

    Optional config:
    - ``mode``: ``"overwrite"`` (default) replaces the file. ``"append"`` appends the payload;
      a ``---`` separator is written only when the file already exists and is non-empty, so
      the first write has no leading separator and later writes are visually separated.
    - ``makedirs``: when ``true`` (default), missing parent directories are created
      automatically. Set to ``false`` to raise an error if the parent does not exist.
    """
    raw_path = str(config.get("path", "") or "").strip()
    if not raw_path:
        raise ValueError("Local dispatcher requires config.path")

    mode = str(config.get("mode", "overwrite") or "overwrite").strip().lower()
    if mode not in {"overwrite", "append"}:
        raise ValueError(f"Local dispatcher config.mode must be 'overwrite' or 'append', got {mode!r}")

    makedirs_raw = config.get("makedirs", True)
    makedirs = parse_bool(makedirs_raw, field_name="makedirs", owner="Local dispatcher")

    dest = Path(raw_path)
    if makedirs:
        dest.parent.mkdir(parents=True, exist_ok=True)
    elif not dest.parent.exists():
        raise FileNotFoundError(
            f"Local dispatcher: parent directory '{dest.parent}' does not exist. "
            "Set config.makedirs: true to create it automatically."
        )

    payload = build_exposure_payload(result)

    if mode == "append":
        needs_separator = dest.exists() and dest.stat().st_size > 0
        with dest.open("a", encoding="utf-8") as fh:
            if needs_separator:
                fh.write(_APPEND_SEPARATOR)
            fh.write(payload)
    else:
        dest.write_text(payload, encoding="utf-8")

    logger.debug("Local exposure: wrote %d chars to %s (mode=%s)", len(payload), dest.resolve(), mode)


__all__ = ["local_dispatcher"]
