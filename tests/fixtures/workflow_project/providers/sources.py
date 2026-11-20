"""``providers/`` example: a source with no external system at all.

Project-local — no entry point, no pip package. ``abt compile`` scans every
``providers/*.py`` file for functions/objects carrying the
``@source_provider`` mark.
"""

from __future__ import annotations

from typing import Any

from abt.sources.registry import source_provider


@source_provider("static_text")
def static_text_source(*, credentials: dict[str, str], config: dict[str, Any]) -> str:
    return str(config.get("text", ""))
