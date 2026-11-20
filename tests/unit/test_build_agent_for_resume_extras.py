"""Regression: ``build_agent_for_resume`` must surface backend extras.

This pins down the contract that prevented an entire class of resume-time
failures with the Bedrock AgentCore checkpoint backend, where the resume
phase issued ``aget_state`` / ``astream(Command(resume=...))`` calls that
omitted ``actor_id`` and Bedrock rejected the RunnableConfig at runtime.

The fix is the third tuple element yielded by ``build_agent_for_resume``:
``backend_extras``. The caller (``commands/dispatch_run/resume.py``) merges that
dict into ``checkpoint_configurable`` so every downstream call to the
saver carries ``actor_id`` (Bedrock) — or whatever future backends need.
"""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from abt.checkpoint.spec import CheckpointSpec
from abt.core.orchestrator import build_agent_for_resume
from abt.runtime.config import AgentConfig

# ---------------------------------------------------------------------------
# Tiny in-memory checkpoint backend so we never touch real AWS / SQLite.
# ---------------------------------------------------------------------------


class _SentinelSaver:
    """Stand-in for any LangGraph checkpoint saver — identity matters, not API."""


class _FakeBackend:
    """Backend double that returns deterministic ``extra_configurable``."""

    def __init__(self, extras: dict[str, Any]) -> None:
        self._extras = extras

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        # Echo the caller's dict so tests can assert it was passed through.
        return dict(self._extras)

    def normalize_thread_id(self, tid: str) -> str:
        # Mimic Bedrock's transformation so tests don't depend on input shape.
        return tid.replace(".", "_").replace(":", "_")

    class _Build:
        def __init__(self, saver: _SentinelSaver) -> None:
            self._saver = saver

        async def __aenter__(self) -> _SentinelSaver:
            return self._saver

        async def __aexit__(self, *exc: object) -> None:
            return None

    def build(self, *, spec_config: dict[str, Any], workspace_dir: Path | None) -> _Build:
        return self._Build(_SentinelSaver())


# ---------------------------------------------------------------------------
# Test fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_agent_config() -> AgentConfig:
    return AgentConfig(name="test_agent", system_prompt="hi")


@pytest.fixture
def stub_create_agent_from_config():
    """Patch ``create_agent_from_config`` so we don't need a real LLM/tool stack.

    The agent value is opaque — we only assert it's the same object the
    caller receives from build_agent_for_resume.
    """

    class _Agent:
        config: Any = None
        checkpointer: Any = None

    fake_agent = _Agent()

    def _fake(config: Any, *, run_results_dir: Path, checkpointer: Any) -> Any:
        fake_agent.config = config
        fake_agent.checkpointer = checkpointer
        return fake_agent

    with patch("abt.core.orchestrator.create_agent_from_config", side_effect=_fake) as p:
        yield p, fake_agent


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.anyio("asyncio")
async def test_yields_three_tuple_with_backend_extras(
    fake_agent_config: AgentConfig,
    stub_create_agent_from_config,
    tmp_path: Path,
) -> None:
    """Bedrock-shaped backend extras propagate through to the caller."""
    _, fake_agent = stub_create_agent_from_config
    backend = _FakeBackend({"actor_id": "abt-prod"})

    spec = CheckpointSpec(
        backend="fake",
        config={"memory_id": "mem-x", "actor_id": "abt-prod"},
        thread_id="thr.with.dots",
    )

    with patch("abt.core.orchestrator.get_backend", return_value=backend):
        async with build_agent_for_resume(
            fake_agent_config,
            run_results_dir=tmp_path,
            checkpoint_spec=spec,
        ) as yielded:
            assert isinstance(yielded, tuple)
            assert len(yielded) == 3, (
                "build_agent_for_resume must yield "
                "(agent, run_thread_id, backend_extras); the third element is "
                "the regression contract for Bedrock AgentCore actor_id."
            )
            agent, run_thread_id, backend_extras = yielded
            assert agent is fake_agent
            # normalize_thread_id was applied (dots stripped).
            assert run_thread_id == "thr_with_dots"
            # backend_extras carries the keys Bedrock requires at resume time.
            assert backend_extras == {"actor_id": "abt-prod"}


@pytest.mark.anyio("asyncio")
async def test_empty_extras_for_local_backends(
    fake_agent_config: AgentConfig,
    stub_create_agent_from_config,
    tmp_path: Path,
) -> None:
    """Memory / SQLite-shaped backends yield ``{}`` — never ``None``."""
    backend = _FakeBackend({})

    spec = CheckpointSpec(backend="fake", config={}, thread_id="thr_a")

    with patch("abt.core.orchestrator.get_backend", return_value=backend):
        async with build_agent_for_resume(
            fake_agent_config,
            run_results_dir=tmp_path,
            checkpoint_spec=spec,
        ) as (_, _, backend_extras):
            assert backend_extras == {}
            # Critically: NEVER None — callers ``**`` it into a dict.
            assert backend_extras is not None


@pytest.mark.anyio("asyncio")
async def test_extras_returned_even_when_backend_returns_none(
    fake_agent_config: AgentConfig,
    stub_create_agent_from_config,
    tmp_path: Path,
) -> None:
    """Some backend authors may return ``None`` instead of ``{}``; both
    must coerce to an empty dict so downstream ``**backend_extras`` is safe."""

    class _NoneBackend(_FakeBackend):
        def extra_configurable(self, spec_config: dict[str, Any]) -> Any:  # type: ignore[override]
            return None

    spec = CheckpointSpec(backend="fake", config={}, thread_id="thr_a")
    with patch("abt.core.orchestrator.get_backend", return_value=_NoneBackend({})):
        async with build_agent_for_resume(
            fake_agent_config,
            run_results_dir=tmp_path,
            checkpoint_spec=spec,
        ) as (_, _, backend_extras):
            assert backend_extras == {}


def test_signature_documents_three_tuple_yield() -> None:
    """Static contract: the return type annotation calls out the 3-tuple,
    so anyone refactoring the function gets a typing nudge. This guards
    against silently dropping the new element."""
    sig = inspect.signature(build_agent_for_resume)
    return_anno = str(sig.return_annotation)
    # Keep the assertion permissive but tied to the intent: there must be
    # three type slots inside the AsyncGenerator yield-type tuple.
    assert "tuple" in return_anno
    assert return_anno.count(",") >= 2  # 3+ comma-separated slots
