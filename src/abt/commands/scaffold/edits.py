"""Exact-match search/replace edits for ``abt modify``.

An edit applies only when its ``old`` text occurs exactly once in the file as it is at that point. The model
therefore can't change text it never saw, and a mismatch goes back to the model as a retry error instead of
being guessed at.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class FileEdit(BaseModel):
    """Replace the single occurrence of ``old`` in an existing project file with ``new``."""

    path: str = Field(description="Project-relative path of an existing file, e.g. 'agents/greeter.md'")
    old: str = Field(
        description="Exact text to replace, copied from read_project_file output. Must occur exactly once in the file."
    )
    new: str = Field(description="Replacement text. Empty deletes `old`.")


class EditError(ValueError):
    """An edit could not be applied. The message is returned to the model as the reason for a retry."""


def apply_edits(text: str, edits: list[FileEdit], *, path: str) -> str:
    """Apply *edits* to *text* in order; each edit sees the result of the one before it."""
    for number, edit in enumerate(edits, start=1):
        if not edit.old:
            raise EditError(f"edit {number} on {path}: `old` is empty — quote the exact text to replace")
        count = text.count(edit.old)
        if count == 0:
            raise EditError(
                f"edit {number} on {path}: `old` was not found — copy it exactly from read_project_file, "
                "whitespace and line breaks included"
            )
        if count > 1:
            raise EditError(
                f"edit {number} on {path}: `old` occurs {count} times — include more surrounding lines so it is unique"
            )
        text = text.replace(edit.old, edit.new, 1)
    return text


__all__ = ["EditError", "FileEdit", "apply_edits"]
