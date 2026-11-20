"""Unit tests for per-node own-turn enrichment.

Prompts and sources are workflow nodes now (not an agent-own concern) — a node's
``inherited`` text (already resolved by its workflow predecessor edges) is enriched with
the agent's OWN ``retrievers:`` only. An agent with no ``retrievers:`` (or when
``skip_retrievers=True``) leaves ``inherited`` untouched — the caller falls back to it.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from abt.commands.dispatch_run.compose_phase import resolve_agent_own_turn
from abt.context import VarCallable
from abt.runtime.agent_spec import ResourceRef


def _manifest(*, agents=None, retrievers=None) -> SimpleNamespace:
    return SimpleNamespace(agents=agents or {}, retrievers=retrievers or {})


def _agent(*, retrievers=()) -> SimpleNamespace:
    return SimpleNamespace(retrievers=list(retrievers))


async def _resolve(agent_name: str, inherited: str, manifest: SimpleNamespace, **overrides):
    kwargs: dict = {
        "var_callable": VarCallable({}),
        "profile": None,
        "providers_dir": None,
        "project_root": None,
        "dry_run": False,
        "skip_retrievers": True,
    }
    kwargs.update(overrides)
    return await resolve_agent_own_turn(agent_name, inherited, manifest=manifest, **kwargs)


@pytest.mark.asyncio
async def test_returns_none_for_unknown_agent() -> None:
    result = await _resolve("missing", "Handle the ticket.", _manifest())
    assert result is None


@pytest.mark.asyncio
async def test_returns_none_when_agent_has_no_own_retrievers() -> None:
    manifest = _manifest(agents={"dep": _agent()})
    result = await _resolve("dep", "Handle the ticket.", manifest)
    assert result is None


@pytest.mark.asyncio
async def test_returns_none_when_skip_retrievers_even_with_own_retrievers() -> None:
    manifest = _manifest(
        agents={"dep": _agent(retrievers=[ResourceRef(ref="kb", vars={})])},
        retrievers={"kb": SimpleNamespace(type="vector", credentials_ns="kb", config={}, query=None)},
    )
    result = await _resolve("dep", "Handle the ticket.", manifest, skip_retrievers=True)
    assert result is None


@pytest.mark.asyncio
async def test_enriches_with_own_retrievers(monkeypatch: pytest.MonkeyPatch) -> None:
    import abt.core.compose as compose

    def fake_run_retrievers_parallel(resolved, **_kwargs):
        assert set(resolved) == {"kb"}
        return {"kb": "retrieved text"}

    monkeypatch.setattr(compose, "run_retrievers_parallel", fake_run_retrievers_parallel)

    manifest = _manifest(
        agents={"dep": _agent(retrievers=[ResourceRef(ref="kb", vars={})])},
        retrievers={
            "kb": SimpleNamespace(
                type="vector",
                credentials_ns="kb",
                config={},
                query=None,
                prompt_transform=(),
                prompt_transform_config={},
            )
        },
    )
    result = await _resolve("dep", "Handle the ticket.", manifest, skip_retrievers=False)
    assert result is not None
    assert "Handle the ticket." in result
    assert "retrieved text" in result
    assert '<retrieved name="kb">' in result


@pytest.mark.asyncio
async def test_skip_retrievers_flag_bypasses_retriever_run() -> None:
    import abt.core.compose as compose

    def fail_if_called(*_a, **_kw):
        raise AssertionError("retrievers must not run when skip_retrievers=True")

    manifest = _manifest(
        agents={"dep": _agent(retrievers=[ResourceRef(ref="kb", vars={})])},
        retrievers={"kb": SimpleNamespace(type="vector", credentials_ns="kb", config={}, query=None)},
    )
    import unittest.mock

    with unittest.mock.patch.object(compose, "run_retrievers_parallel", fail_if_called):
        result = await _resolve("dep", "Handle the ticket.", manifest, skip_retrievers=True)
    assert result is None
