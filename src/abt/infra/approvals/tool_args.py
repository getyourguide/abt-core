"""Shared tool-args rendering and hashing for approval prompts.

The approver must see exactly the arguments that will run. Prompts therefore
show the full JSON and the hash stored on the approval row; arguments too large
to show are refused instead of truncated.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

#: Longest args JSON an approval prompt shows. Chosen to fit Jira's 32k text limit
#: and a handful of Slack blocks; anything larger cannot be reviewed meaningfully.
MAX_DISPLAY_CHARS = 28_000


# Letters that render as blank space: the approver would read an empty or shorter string than the one that runs.
_INVISIBLE_FILLERS = frozenset("\u3164\u115f\u1160\uffa0\u2800")
_NON_ASCII = re.compile(r"[^\x00-\x7f]")


def _escape_unreadable(match: re.Match[str]) -> str:
    ch = match.group()
    if ch.isprintable() and unicodedata.category(ch)[0] != "C" and ch not in _INVISIBLE_FILLERS:
        return ch
    return f"\\u{ord(ch):04x}" if ord(ch) <= 0xFFFF else f"\\U{ord(ch):08x}"


class ToolArgsTooLargeError(ValueError):
    """The tool args exceed what an approval prompt can show in full."""


def tool_args_hash(tool_args: dict[str, Any]) -> str:
    """Short, key-order-independent digest of *tool_args* (stored on the approval row)."""
    return hashlib.sha256(json.dumps(tool_args, sort_keys=True, default=str).encode()).hexdigest()[:16]


def render_tool_args_json(tool_args: dict[str, Any], *, truncate: bool = False) -> str:
    """Return *tool_args* as pretty JSON.

    Raises :class:`ToolArgsTooLargeError` when it cannot be shown in full. ``truncate=True`` is for audit
    records written after the decision (nothing is being approved there): it cuts the text and says so.
    """
    # ensure_ascii=False: the approver reads this, and \uXXXX escapes would hide the text and count six times each.
    # So readable non-ASCII text stays; bidi overrides, zero-width/format characters and blank fillers become \uXXXX so
    # what the approver reads is what runs. Display only: the hash is over the canonical serialisation.
    text = _NON_ASCII.sub(_escape_unreadable, json.dumps(tool_args, indent=2, default=str, ensure_ascii=False))
    if len(text) <= MAX_DISPLAY_CHARS:
        return text
    if truncate:
        omitted = len(text) - MAX_DISPLAY_CHARS
        return f"{text[:MAX_DISPLAY_CHARS]}\n…(truncated, {omitted} chars omitted)"
    raise ToolArgsTooLargeError(
        f"tool args are {len(text)} chars (limit {MAX_DISPLAY_CHARS}) and cannot be shown in full to the "
        f"approver, so the call is denied instead of approved unseen (args hash {tool_args_hash(tool_args)})"
    )
