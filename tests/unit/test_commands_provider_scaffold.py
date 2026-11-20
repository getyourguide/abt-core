"""Tests for ``abt.commands.provider_scaffold``."""

from __future__ import annotations

from pathlib import Path

import pytest

from abt.commands.provider_scaffold import scaffold_provider


@pytest.mark.parametrize("kind", ["source", "exposure", "context"])
def test_scaffold_provider_writes_file(tmp_path: Path, kind: str) -> None:
    p = scaffold_provider(tmp_path, kind)  # type: ignore[arg-type]
    assert p.is_file()
    text = p.read_text(encoding="utf-8")
    assert len(text) > 50


def test_scaffold_provider_file_exists(tmp_path: Path) -> None:
    scaffold_provider(tmp_path, "source")
    with pytest.raises(FileExistsError):
        scaffold_provider(tmp_path, "source", force=False)


def test_scaffold_provider_force(tmp_path: Path) -> None:
    p = scaffold_provider(tmp_path, "source")
    p.write_text("gone", encoding="utf-8")
    scaffold_provider(tmp_path, "source", force=True)
    assert "gone" not in p.read_text(encoding="utf-8")


def test_scaffold_provider_unknown_kind(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown scaffold kind"):
        scaffold_provider(tmp_path, "not_a_kind")  # type: ignore[arg-type]
