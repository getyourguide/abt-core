"""Tests for parallel retriever execution."""

from __future__ import annotations

import contextvars

from abt.core.components.retriever_executor import run_named_jobs_parallel

_test_ctx: contextvars.ContextVar[str] = contextvars.ContextVar("_test_ctx", default="unset")


def test_run_named_jobs_parallel_empty() -> None:
    assert run_named_jobs_parallel({}) == {}


def test_run_named_jobs_parallel_serial_fallback() -> None:
    out = run_named_jobs_parallel(
        {"a": lambda: "1", "b": lambda: "2"},
        max_workers=1,
    )
    assert out == {"a": "1", "b": "2"}


def test_run_named_jobs_parallel_concurrent() -> None:
    out = run_named_jobs_parallel(
        {
            "slow_a": lambda: "A",
            "slow_b": lambda: "B",
        },
        max_workers=2,
    )
    assert out == {"slow_a": "A", "slow_b": "B"}


def test_run_named_jobs_parallel_zero_workers_serial() -> None:
    out = run_named_jobs_parallel(
        {"a": lambda: "1", "b": lambda: "2"},
        max_workers=0,
    )
    assert out == {"a": "1", "b": "2"}


def test_run_named_jobs_parallel_propagates_contextvars() -> None:
    token = _test_ctx.set("parent")
    try:
        out = run_named_jobs_parallel(
            {"a": lambda: _test_ctx.get(), "b": lambda: _test_ctx.get()},
            max_workers=2,
        )
        assert out == {"a": "parent", "b": "parent"}
    finally:
        _test_ctx.reset(token)
