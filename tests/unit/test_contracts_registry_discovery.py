"""Unit tests for PluginRegistry's validate/on_duplicate discovery hooks."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from abt.contracts.registry import discover_entrypoint_plugins, discover_project_plugins


class TestDiscoverEntrypointPluginsValidate:
    def test_validate_rejection_does_not_block_other_entries(self):
        """A malformed entry point must not abort discovery of its group: one broken third-party plugin
        must not poison resolution of every other entry point in the same group.
        """

        def _validate(obj, name):
            if name == "bad":
                raise TypeError("malformed")

        ep_good = MagicMock()
        ep_good.name = "good"
        ep_good.load.return_value = object()
        ep_bad = MagicMock()
        ep_bad.name = "bad"
        ep_bad.load.return_value = object()

        with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"g": [ep_good, ep_bad]}):
            out = discover_entrypoint_plugins("g", accept=lambda obj: True, validate=_validate)

        assert "good" in out
        assert "bad" not in out

    def test_validate_accepts_valid_entries(self):
        def _validate(obj, name):
            pass  # never rejects

        ep = MagicMock()
        ep.name = "ok"
        marker = object()
        ep.load.return_value = marker

        with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"g": [ep]}):
            out = discover_entrypoint_plugins("g", accept=lambda obj: True, validate=_validate)

        assert out == {"ok": marker}

    def test_on_duplicate_still_raises(self):
        """Unlike validate, on_duplicate is a genuine packaging conflict — it must
        still propagate, not be silently skipped."""

        def _on_duplicate(name, existing, new):
            raise ValueError(f"duplicate {name}")

        ep1 = MagicMock()
        ep1.name = "dup"
        ep1.load.return_value = object()
        ep2 = MagicMock()
        ep2.name = "dup"
        ep2.load.return_value = object()

        with patch("abt.contracts.registry.entrypoints_snapshot", return_value={"g": [ep1, ep2]}):
            with pytest.raises(ValueError, match="duplicate dup"):
                discover_entrypoint_plugins("g", accept=lambda obj: True, on_duplicate=_on_duplicate)


class TestDiscoverProjectPluginsValidate:
    def test_validate_rejection_does_not_block_other_files(self, tmp_path):
        (tmp_path / "good.py").write_text(
            "class Obj: pass\n\nobj = Obj()\nobj.__abt_test_mark__ = 'good'\n", encoding="utf-8"
        )
        (tmp_path / "bad.py").write_text(
            "class Obj: pass\n\nobj = Obj()\nobj.__abt_test_mark__ = 'bad'\n", encoding="utf-8"
        )

        def _validate(obj, name):
            if name == "bad":
                raise TypeError("malformed")

        out = discover_project_plugins(
            tmp_path,
            attr_mark="__abt_test_mark__",
            module_prefix="_abt_test",
            module_kind="test plugin",
            accept=lambda attr, typ: True,
            validate=_validate,
        )
        assert "good" in out
        assert "bad" not in out
