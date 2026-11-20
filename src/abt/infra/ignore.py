"""Support for ``.abtignore`` file — fnmatch pattern exclusion during discovery.

Patterns are matched against both the POSIX relative path from project root
and the filename basename. Supports ``*``, ``?``, ``[seq]`` wildcards (Python
fnmatch). Lines starting with ``#`` are comments; blank lines are ignored.

Does NOT support gitignore features like ``!`` negation or directory-only
trailing ``/`` patterns.
"""

from __future__ import annotations

import fnmatch
from functools import lru_cache
from pathlib import Path, PurePosixPath

from abt.log import get_logger

logger = get_logger(__name__)

_ABTIGNORE = ".abtignore"


@lru_cache(maxsize=4)
def _load_patterns(project_root: Path) -> list[str]:
    ignore_file = project_root / _ABTIGNORE
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for line in ignore_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        patterns.append(stripped)
    if patterns:
        logger.debug("Loaded %d pattern(s) from %s", len(patterns), _ABTIGNORE)
    return patterns


def filter_discovered_paths(paths: list[Path], project_root: Path) -> list[Path]:
    """Filter a list of discovered paths, removing those matching ``.abtignore``."""
    # ``.absolute()``, not ``.resolve()``: discovery passes logical (symlink-preserving) paths.
    resolved_root = project_root.absolute()
    patterns = _load_patterns(resolved_root)
    if not patterns:
        return paths
    result = []
    for p in paths:
        try:
            rel = PurePosixPath(p.relative_to(resolved_root)).as_posix()
        except ValueError:
            result.append(p)
            continue
        if not any(fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(p.name, pattern) for pattern in patterns):
            result.append(p)
    return result
