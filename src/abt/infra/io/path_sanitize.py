"""Single place for filesystem-safe path segments and display-name stems."""

from __future__ import annotations


def safe_path_segment(value: str) -> str:
    """Sanitize *value* for use as a single path component (ASCII-only).

    - Allow only ``[A-Za-z0-9._-]``; replace anything else with ``_``.
    - Reject ``.``, ``..``, and empty segments.
    - Strip leading dots to avoid hidden or traversal-like names.
    """
    sanitized = "".join(c if ((c.isascii() and c.isalnum()) or c in "._-") else "_" for c in value)

    if sanitized in {"", ".", ".."}:
        return "_"

    sanitized = sanitized.lstrip(".")
    if not sanitized:
        return "_"

    return sanitized


def safe_unicode_filename_stem(value: str, *, default: str = "page") -> str:
    """Stem safe for a filename derived from a human-readable title (Unicode alnum ok).

    Replaces disallowed characters with ``_``. Empty results fall back to *default*.
    """
    stem = "".join(c if (c.isalnum() or c in ("-", "_")) else "_" for c in value)
    return stem if stem else default
