"""Integration checks for routing against the type smoke fixture."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from abt.commands.routing import RoutingLLMOutput, RoutingStrategy, build_routing_catalog, route_query


@pytest.mark.integration
def test_routing_catalog_type_smoke(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    cat = build_routing_catalog(manifest)
    assert "## Agents" in cat
    assert "model-leaf" in cat


def _mock_model_for_routing(out: RoutingLLMOutput) -> MagicMock:
    structured = MagicMock()
    structured.ainvoke = AsyncMock(return_value=out)
    model = MagicMock()
    model.with_structured_output = MagicMock(return_value=structured)
    return model


@pytest.mark.integration
async def test_route_query_mocked_agent_type_smoke(type_smoke_manifest) -> None:
    manifest = type_smoke_manifest
    model = _mock_model_for_routing(
        RoutingLLMOutput(
            strategy="agent_isolated",
            name="model-leaf",
            reason="simple leaf",
        )
    )
    prof = MagicMock()
    with patch("abt.commands.routing.get_profile", return_value=prof):
        with patch("abt.commands.routing.create_model", return_value=model):
            d = await route_query("quick fact", manifest)
    assert d.strategy is RoutingStrategy.AGENT_ISOLATED
    assert d.name == "model-leaf"
