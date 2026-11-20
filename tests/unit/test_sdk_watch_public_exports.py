"""The types a worker's SDK call takes must be importable from the public ``abt.sdk.watch`` path."""

from __future__ import annotations


def test_run_retention_policy_is_importable_from_sdk_watch() -> None:
    from abt.sdk.watch import RunRetentionPolicy
    from abt.watch.worker import RunRetentionPolicy as InternalRunRetentionPolicy

    assert RunRetentionPolicy is InternalRunRetentionPolicy
    policy = RunRetentionPolicy(keep=20, max_total_bytes=512 * 1024 * 1024)
    assert policy.keep == 20


def test_invoke_api_config_is_importable_from_sdk_watch() -> None:
    from abt.sdk.watch import InvokeApiConfig
    from abt.watch.invoke_config import InvokeApiConfig as InternalInvokeApiConfig

    assert InvokeApiConfig is InternalInvokeApiConfig


def test_public_watch_types_are_listed_in_all() -> None:
    # importlib, not ``import abt.sdk.watch as``: the package attribute ``watch`` is the callable module.
    import importlib

    sdk_watch = importlib.import_module("abt.sdk.watch")

    assert "RunRetentionPolicy" in sdk_watch.__all__
    assert "InvokeApiConfig" in sdk_watch.__all__


def test_sdk_watch_introspects_as_the_coroutine_function_it_forwards_to() -> None:
    import inspect

    import abt.sdk as sdk
    from abt.sdk.watch import watch

    assert inspect.iscoroutinefunction(sdk.watch)
    assert inspect.signature(sdk.watch) == inspect.signature(watch)
    assert "watch_all" in inspect.signature(sdk.watch).parameters


def test_patching_sdk_watch_gives_an_awaitable_mock() -> None:
    import asyncio
    from unittest.mock import AsyncMock, patch

    import abt.sdk as sdk

    with patch("abt.sdk.watch") as mocked:
        assert isinstance(mocked, AsyncMock)
        asyncio.run(sdk.watch(watch_all=True))
    mocked.assert_awaited_once_with(watch_all=True)
