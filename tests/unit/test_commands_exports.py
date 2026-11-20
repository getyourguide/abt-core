"""Unit tests for abt.commands public exports."""

from __future__ import annotations

import abt.commands as commands


def test_doctor_project_is_reexported() -> None:
    assert hasattr(commands, "doctor_project")
