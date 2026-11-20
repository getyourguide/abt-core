"""Tests for :mod:`abt.infra.module_loader`."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from abt.infra.module_loader import load_module_from_path


def test_load_module_from_path_loads_simple_module(tmp_path: Path) -> None:
    mod_path = tmp_path / "hello.py"
    mod_path.write_text("x = 42\n", encoding="utf-8")
    mod = load_module_from_path(mod_path, module_prefix="_t", module_kind="tool")
    assert mod.x == 42


def test_load_module_from_path_spec_none_raises(tmp_path: Path) -> None:
    mod_path = tmp_path / "x.py"
    mod_path.write_text("pass\n", encoding="utf-8")
    with patch("importlib.util.spec_from_file_location", return_value=None):
        with pytest.raises(RuntimeError, match="Unable to create import spec"):
            load_module_from_path(mod_path)


def test_load_module_from_path_import_error_wrapped(tmp_path: Path) -> None:
    mod_path = tmp_path / "bad.py"
    mod_path.write_text("raise ImportError('missing dep')\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Failed to import"):
        load_module_from_path(mod_path, module_kind="plugin")


def test_load_module_from_path_runtime_error_wrapped(tmp_path: Path) -> None:
    mod_path = tmp_path / "boom.py"
    mod_path.write_text("raise ValueError('nope')\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Failed while loading"):
        load_module_from_path(mod_path, module_kind="tool")
