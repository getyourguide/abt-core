"""Tests for ``abt.infra.run_sync``."""

from __future__ import annotations

import asyncio

import pytest

from abt.infra.run_sync import run_coro_sync


async def _return_value(x: int) -> int:
    return x


def test_run_coro_sync_runs_when_no_loop():
    assert run_coro_sync(lambda: _return_value(7), err_if_loop="should not raise") == 7


def test_run_coro_sync_raises_when_loop_running():
    async def inner() -> None:
        created = {"value": False}

        def _factory():
            created["value"] = True
            return _return_value(1)

        with pytest.raises(RuntimeError, match="nested"):
            run_coro_sync(_factory, err_if_loop="nested")
        assert created["value"] is False

    asyncio.run(inner())
