"""Scaffold ``providers/*.py`` stubs for custom source / exposure / context plugins."""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Literal

ScaffoldKind = Literal["source", "exposure", "context"]

_SCAFFOLD_FILES: dict[ScaffoldKind, tuple[str, str]] = {
    "source": (
        "providers/my_source.py",
        textwrap.dedent(
            '''\
            """Custom source provider (scaffold). Replace type name and implement fetch."""

            from __future__ import annotations

            from typing import Any

            from abt.sources.registry import source_provider


            @source_provider("my_custom_source")
            def my_custom_source(
                *,
                credentials: dict[str, str],
                config: dict[str, Any],
            ) -> str:
                """Return rendered source payload for YAML ``type: my_custom_source``."""
                _ = credentials
                _ = config
                # TODO: fetch from API, DB, etc.
                return ""
            '''
        ),
    ),
    "exposure": (
        "providers/my_exposure.py",
        textwrap.dedent(
            '''\
            """Custom exposure dispatcher (scaffold). Replace type name and implement send."""

            from __future__ import annotations

            from typing import Any

            from abt.contracts.types import RunResult
            from abt.exposures.dispatcher import exposure_dispatcher


            @exposure_dispatcher("my_custom_exposure")
            def my_custom_exposure(
                *,
                result: RunResult,
                config: dict[str, Any],
                credentials: dict[str, str],
            ) -> None:
                """Send ``result`` to an external system for YAML ``type: my_custom_exposure``."""
                _ = result
                _ = config
                _ = credentials
                # TODO: POST to webhook, notify service, etc.
            '''
        ),
    ),
    "context": (
        "providers/my_context.py",
        textwrap.dedent(
            '''\
            """Custom context provider (scaffold). Replace type name and implement fetch."""

            from __future__ import annotations

            from pathlib import Path
            from typing import Any

            from abt.context.registry import context_provider


            @context_provider("my_context_type")
            class MyContextProvider:
                def fetch(self, *, ref: Any, project_root: Path) -> str:
                    """Return resolved context body text."""
                    return ""

                def source_string(self, ref: Any) -> str:
                    return str(ref)
            '''
        ),
    ),
}


def scaffold_provider(root: Path, kind: ScaffoldKind, *, force: bool = False) -> Path:
    """Write scaffold file for *kind* under *root*. Return the created path."""
    if kind not in _SCAFFOLD_FILES:
        valid = ", ".join(_SCAFFOLD_FILES)
        raise ValueError(f"Unknown scaffold kind {kind!r}. Valid kinds: {valid}")
    rel_path, content = _SCAFFOLD_FILES[kind]
    full_path = root / rel_path
    full_path.parent.mkdir(parents=True, exist_ok=True)
    if full_path.exists() and not force:
        raise FileExistsError(f"{full_path} already exists. Use --force to overwrite.")
    full_path.write_text(content, encoding="utf-8")
    return full_path
