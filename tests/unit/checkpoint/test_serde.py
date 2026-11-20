"""Unit tests for contract msgpack allowlist in registry."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


@pytest.mark.parametrize("workspace", [None, "no_contracts", "empty_contracts"])
def test_contract_allowlist_returns_empty(tmp_path: Path, workspace):
    from abt.checkpoint.registry import _contract_allowlist

    if workspace is None:
        assert _contract_allowlist(None) == []
    elif workspace == "empty_contracts":
        (tmp_path / "contracts").mkdir()
        assert _contract_allowlist(tmp_path) == []
    else:
        assert _contract_allowlist(tmp_path) == []


def test_contract_allowlist_discovers_modules(tmp_path: Path):
    from abt.checkpoint.registry import _contract_allowlist

    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "summary.py").write_text("class SummaryResponse: pass\n")
    (contracts / "incident").mkdir()
    (contracts / "incident" / "triage.py").write_text("")

    modules = _contract_allowlist(tmp_path)
    # Flat: matches contract_resolver.py:73 f"_abt_contracts_{module_rel.replace('.', '_')}"
    assert ("_abt_contracts_summary",) in modules
    # Nested: module_rel = "incident.triage" → "_abt_contracts_incident_triage"
    assert ("_abt_contracts_incident_triage",) in modules


@pytest.mark.anyio
async def test_resolve_checkpointer_calls_with_allowlist(tmp_path: Path):
    from contextlib import asynccontextmanager

    from abt.checkpoint.registry import resolve_checkpointer
    from abt.checkpoint.spec import CheckpointSpec

    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "foo.py").write_text("class Foo: pass\n")

    wrapped_saver = MagicMock()
    fake_saver = MagicMock()
    fake_saver.with_allowlist.return_value = wrapped_saver

    @asynccontextmanager
    async def _fake_build(*, spec_config, workspace_dir):
        yield fake_saver

    spec = CheckpointSpec(backend="memory", config={}, thread_id=None, primary_source=None)
    with patch("abt.checkpoint.registry.get_backend") as mock_get:
        mock_backend = MagicMock()
        mock_backend.build = _fake_build
        mock_get.return_value = mock_backend
        async with resolve_checkpointer(spec, workspace_dir=tmp_path) as saver:
            assert saver is wrapped_saver
            fake_saver.with_allowlist.assert_called_once()
            args = fake_saver.with_allowlist.call_args[0][0]
            assert ("_abt_contracts_foo",) in args


@pytest.mark.anyio
async def test_resolve_checkpointer_tolerates_missing_with_allowlist(tmp_path: Path):
    """Third-party savers without with_allowlist() must not crash."""
    from contextlib import asynccontextmanager

    from abt.checkpoint.registry import resolve_checkpointer
    from abt.checkpoint.spec import CheckpointSpec

    contracts = tmp_path / "contracts"
    contracts.mkdir()
    (contracts / "bar.py").write_text("")

    fake_saver = MagicMock(spec=[])  # no with_allowlist attribute

    @asynccontextmanager
    async def _fake_build(*, spec_config, workspace_dir):
        yield fake_saver

    spec = CheckpointSpec(backend="memory", config={}, thread_id=None, primary_source=None)

    with patch("abt.checkpoint.registry.get_backend") as mock_get:
        mock_backend = MagicMock()
        mock_backend.build = _fake_build
        mock_get.return_value = mock_backend
        async with resolve_checkpointer(spec, workspace_dir=tmp_path) as saver:
            assert saver is fake_saver
