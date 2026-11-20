"""Unit tests for ``abt.docs.generate`` (HTML path, mocked collector)."""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from abt.docs import generate

# Minimal valid PNG (1×1).
_MINI_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)


def test_generate_lists_project_python_tools_only_for_an_explicit_project_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``tools/*.py`` is imported for the MCPs & Tools tab only for a known project root, never the cwd."""
    from abt.artifacts import compile_manifest

    (tmp_path / "agents").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "abt.yaml").write_text("profile: default\n", encoding="utf-8")
    (tmp_path / "agents" / "demo.md").write_text("---\ndescription: Demo\n---\nhi\n", encoding="utf-8")
    (tmp_path / "tools" / "widgets.py").write_text(
        "from langchain_core.tools import tool\n\n\n@tool\ndef widget_ping() -> str:\n"
        '    """Pings the widget subsystem."""\n    return "pong"\n',
        encoding="utf-8",
    )
    manifest = compile_manifest(tmp_path)
    monkeypatch.delenv("ABT_PROJECT_ROOT", raising=False)

    without_root = generate(tmp_path / "a.html", manifest=manifest)
    with_root = generate(tmp_path / "b.html", manifest=manifest, project_root=tmp_path)

    assert "Pings the widget subsystem" not in without_root.read_text(encoding="utf-8")
    assert "Pings the widget subsystem" in with_root.read_text(encoding="utf-8")


def test_generate_inlines_logo_from_project_docs_images(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    logo = tmp_path / "docs" / "images" / "logo.png"
    logo.parent.mkdir(parents=True)
    logo.write_bytes(_MINI_PNG)

    mock_manifest = MagicMock()
    out = tmp_path / "out.html"
    fake_data = {"agents": [], "version": "0"}
    captured: list[str] = []

    def capture_render(template: str, data: dict) -> str:
        captured.append(template)
        assert "data:image/png;base64," in template
        assert "__BRAND_LOGO_HTML__" not in template
        return "<html>ok</html>"

    with (
        patch("abt.docs.generate.build_data_from_manifest", return_value=fake_data),
        patch("abt.docs.generate._HTML_TEMPLATE", "x__BRAND_LOGO_HTML__y"),
        patch("abt.docs.generate.render_html", side_effect=capture_render),
        patch("abt.docs.generate.write_html"),
    ):
        generate(out, manifest=mock_manifest)

    assert captured and "brand-logo" in captured[0]


def test_generate_brand_fallback_when_logo_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))

    mock_manifest = MagicMock()
    out = tmp_path / "out.html"
    fake_data = {"agents": [], "version": "0"}
    captured: list[str] = []

    def capture_render(template: str, data: dict) -> str:
        captured.append(template)
        assert "brand-title-fallback" in template
        assert "__BRAND_LOGO_HTML__" not in template
        return "<html>ok</html>"

    with (
        patch("abt.docs.generate.build_data_from_manifest", return_value=fake_data),
        patch("abt.docs.generate._HTML_TEMPLATE", "x__BRAND_LOGO_HTML__y"),
        patch("abt.docs.generate.render_html", side_effect=capture_render),
        patch("abt.docs.generate.write_html"),
    ):
        generate(out, manifest=mock_manifest)

    assert captured


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Symlink creation for logo test is POSIX-oriented",
)
def test_generate_brand_fallback_when_logo_symlink_outside_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlink at logo path must not pull in files outside the project root."""
    project = tmp_path / "proj"
    outside = tmp_path / "outside.png"
    outside.write_bytes(_MINI_PNG)
    logo = project / "docs" / "images" / "logo.png"
    logo.parent.mkdir(parents=True)
    os.symlink(os.path.abspath(outside), logo, target_is_directory=False)

    monkeypatch.setenv("ABT_PROJECT_ROOT", str(project))

    mock_manifest = MagicMock()
    out = project / "out.html"
    fake_data = {"agents": [], "version": "0"}
    captured: list[str] = []

    def capture_render(template: str, data: dict) -> str:
        captured.append(template)
        assert "brand-title-fallback" in template
        assert "data:image/png;base64," not in template
        return "<html>ok</html>"

    with (
        patch("abt.docs.generate.build_data_from_manifest", return_value=fake_data),
        patch("abt.docs.generate._HTML_TEMPLATE", "x__BRAND_LOGO_HTML__y"),
        patch("abt.docs.generate.render_html", side_effect=capture_render),
        patch("abt.docs.generate.write_html"),
    ):
        generate(out, manifest=mock_manifest)

    assert captured


def test_generate_brand_fallback_when_logo_too_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(tmp_path))
    logo = tmp_path / "docs" / "images" / "logo.png"
    logo.parent.mkdir(parents=True)
    logo.write_bytes(b"x" * (512 * 1024 + 1))

    mock_manifest = MagicMock()
    out = tmp_path / "out.html"
    fake_data = {"agents": [], "version": "0"}
    captured: list[str] = []

    def capture_render(template: str, data: dict) -> str:
        captured.append(template)
        assert "brand-title-fallback" in template
        assert "data:image/png;base64," not in template
        return "<html>ok</html>"

    with (
        patch("abt.docs.generate.build_data_from_manifest", return_value=fake_data),
        patch("abt.docs.generate._HTML_TEMPLATE", "x__BRAND_LOGO_HTML__y"),
        patch("abt.docs.generate.render_html", side_effect=capture_render),
        patch("abt.docs.generate.write_html"),
    ):
        generate(out, manifest=mock_manifest)

    assert captured
