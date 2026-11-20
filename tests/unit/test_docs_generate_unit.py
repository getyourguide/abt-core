"""Unit tests for docs HTML generation helpers."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from conftest import stub_manifest

from abt.docs.generate import _brand_logo_html, generate


def test_brand_logo_html_symlink_returns_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    real = tmp_path / "real.png"
    real.write_bytes(b"x")
    logo = img_dir / "logo.png"
    logo.symlink_to(real)
    assert "brand-title-fallback" in _brand_logo_html(root)


def test_brand_logo_html_escape_root_returns_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"PNG")
    logo = img_dir / "logo.png"
    logo.symlink_to(outside.resolve())
    html = _brand_logo_html(root)
    assert "brand-title-fallback" in html or "brand-logo" not in html


def test_brand_logo_html_zero_byte_file_returns_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    (img_dir / "logo.png").write_bytes(b"")
    assert "brand-title-fallback" in _brand_logo_html(root)


def test_brand_logo_html_oversize_returns_fallback(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    logo = img_dir / "logo.png"
    logo.write_bytes(b"x" * (512 * 1024 + 1))
    assert "brand-title-fallback" in _brand_logo_html(root)


def test_brand_logo_html_inlines_small_png(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    logo = img_dir / "logo.png"
    logo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20)
    html = _brand_logo_html(root)
    assert "data:image/png;base64" in html


def test_brand_logo_html_read_bytes_oserror_returns_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    img_dir = root / "docs" / "images"
    img_dir.mkdir(parents=True)
    logo = img_dir / "logo.png"
    logo.write_bytes(b"x")
    logo_key = os.path.normcase(os.path.abspath(logo))
    orig_read = Path.read_bytes

    def read_wrapper(self, *a, **kw):
        if os.path.normcase(os.path.abspath(self)) == logo_key:
            raise OSError("read denied")
        return orig_read(self, *a, **kw)

    monkeypatch.setattr(Path, "read_bytes", read_wrapper)
    assert "brand-title-fallback" in _brand_logo_html(root)


def test_brand_logo_html_resolve_outside_root_returns_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "proj"
    logo = root / "docs" / "images" / "logo.png"
    logo.parent.mkdir(parents=True)
    logo.write_bytes(b"x")
    outside = Path("/etc/passwd")
    orig_resolve = Path.resolve

    def fake_resolve(self):
        p = Path(self)
        if p.name == "logo.png":
            return outside
        return orig_resolve(p)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    assert "brand-title-fallback" in _brand_logo_html(root)


def test_generate_writes_html_and_returns_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "pr"
    root.mkdir()
    out = tmp_path / "out.html"
    manifest = stub_manifest(["a"])
    monkeypatch.setenv("ABT_PROJECT_ROOT", str(root))

    with (
        patch("abt.docs.generate.build_data_from_manifest", return_value={"agents": []}),
        patch("abt.docs.generate._HTML_TEMPLATE", "T __BRAND_LOGO_HTML__"),
        patch("abt.docs.generate.render_html", return_value="<html/>"),
        patch("abt.docs.generate.write_html") as wh,
        patch("abt.docs.generate.logger") as log,
    ):
        result = generate(out, manifest=manifest, project_root=root)

    assert result == out
    wh.assert_called_once()
    log.info.assert_called_once()


def test_handler_docs_never_publish_an_absolute_install_or_build_path(tmp_path: Path) -> None:
    """Built-in handlers are discovered at their install location; the shared page must not carry it."""
    from abt.contracts.handlers import HandlerResource
    from abt.docs.collector import _handler_docs

    def handler(name: str, file_path: str, module_path: str) -> HandlerResource:
        return HandlerResource(class_name=name, file_path=file_path, module_path=module_path, is_async_run=False)

    manifest = stub_manifest(["a"])
    manifest.handlers = {
        "builtin": handler(
            "Builtin", "/home/dev/.venv/lib/abt/core/handlers/builtins.py", "abt.core.handlers.builtins"
        ),
        "inside": handler("Inside", str(tmp_path / "handlers" / "mine.py"), "handlers.mine"),
        "relative": handler("Relative", "handlers/other.py", "handlers.other"),
    }

    paths = {h["class_name"]: h["file_path"] for h in _handler_docs(manifest, tmp_path)}

    assert paths == {
        "Builtin": "abt/core/handlers/builtins.py",
        "Inside": "handlers/mine.py",
        "Relative": "handlers/other.py",
    }
