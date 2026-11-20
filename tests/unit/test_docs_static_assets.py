"""Tests for docs static asset routes."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from abt.serve.app import create_docs_app

pytestmark = [pytest.mark.usefixtures("mcp_registry_isolated")]

_REPO = Path(__file__).resolve().parents[2]


def test_project_docs_asset_route(tmp_path: Path) -> None:
    assets = tmp_path / "docs" / "assets"
    assets.mkdir(parents=True)
    (assets / "diagram.png").write_bytes(b"\x89PNG\r\n")
    docs = tmp_path / "target" / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    client = TestClient(create_docs_app(tmp_path))

    r = client.get("/docs/assets/diagram.png")
    assert r.status_code == 200


@pytest.mark.skipif(
    not (_REPO / "tests" / "fixtures" / "stress_project" / "docs" / "assets" / "create_secret.png").is_file(),
    reason="type_smoke placeholder assets missing",
)
def test_type_smoke_docs_assets_served() -> None:
    project = _REPO / "tests" / "fixtures" / "stress_project"
    client = TestClient(create_docs_app(project))
    for name in ("create_secret.png", "create_service.png"):
        r = client.get(f"/docs/assets/{name}")
        assert r.status_code == 200, name
