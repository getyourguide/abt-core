"""Integration checks for discovery against the type smoke fixture."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from abt.cli import _cli
from abt.commands.discover import (
    DiscoverItemLLM,
    UnifiedDiscoverLLMResponse,
    build_unified_catalog,
    discover_unified,
)


@pytest.mark.integration
def test_discover_catalog_agents_type_smoke(type_smoke_manifest) -> None:
    from abt.commands.discover import build_agent_catalog

    manifest = type_smoke_manifest
    cat = build_agent_catalog(manifest)
    assert "model-leaf" in cat
    assert len(cat.splitlines()) == len(manifest.agents)


def _mock_model_for_discover(out: UnifiedDiscoverLLMResponse) -> MagicMock:
    structured = MagicMock()
    structured.ainvoke = AsyncMock(return_value=out)
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    return model


@pytest.mark.integration
async def test_discover_unified_mocked_agents_type_smoke(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    assert "seq-smoke-a" in manifest.agents
    llm_out = UnifiedDiscoverLLMResponse(
        matches=[
            DiscoverItemLLM(
                kind="agent",
                name="seq-smoke-a",
                score=8.0,
                reason="sequential smoke",
            )
        ]
    )
    model = _mock_model_for_discover(llm_out)
    prof = MagicMock()
    with patch("abt.commands.discover.get_profile", return_value=prof):
        with patch("abt.commands.discover.create_model", return_value=model):
            out = await discover_unified("run sequential deps", manifest, top_k=2)
    assert len(out) == 1
    assert out[0].name == "seq-smoke-a"


@pytest.mark.integration
def test_build_unified_catalog_type_smoke(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    cat = build_unified_catalog(manifest)
    assert "## Agents" in cat


@pytest.mark.integration
def test_cli_discover_dry_run_type_smoke(type_smoke_root: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        _cli,
        [
            "discover",
            "smoke catalog",
            "--dry-run",
            "--project-root",
            str(type_smoke_root),
        ],
    )
    assert result.exit_code == 0, result.output
    assert "Agents" in result.output
