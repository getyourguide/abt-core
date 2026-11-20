"""Source and retriever providers are blocking I/O: concurrent workflow nodes must not serialize.

Each fake provider below ``time.sleep``s (a blocking call, like a real HTTP client). Two nodes
awaited concurrently must finish in about one sleep, not two — which only holds when
``abt.core.compose`` runs the provider on a worker thread instead of on the event loop.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from abt.artifacts.models import ManifestMetadata, WritableManifest
from abt.commands.dispatch_run.compose_phase import build_source_node_fetcher, resolve_agent_own_turn
from abt.context import VarCallable
from abt.infra.llm.image_support import ImageAttachment, push_source_images
from abt.runtime.agent_spec import ResourceRef
from abt.sources import SourceResource

_SLEEP = 0.4


def _source(name: str) -> SourceResource:
    return SourceResource(
        unique_id=f"source.test.{name}",
        name=name,
        type="local",
        credentials_ns="",
        config={},
        source_path="sources.yaml",
    )


def _manifest(names: list[str]) -> WritableManifest:
    return WritableManifest(
        metadata=ManifestMetadata(
            abt_version="0", generated_at="2026-01-01T00:00:00+00:00", invocation_id="i", project_name="p"
        ),
        agents={},
        parent_map={},
        child_map={},
        skills=[],
        mcps=[],
        sources={n: _source(n) for n in names},
    )


@pytest.mark.asyncio
async def test_concurrent_source_nodes_do_not_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    def _slow_fetch(src, **_kw) -> str:
        time.sleep(_SLEEP)
        push_source_images([ImageAttachment(data=b"x", media_type="image/png", name=src.name)])
        return f"{src.name}-payload"

    monkeypatch.setattr("abt.sources.fetch_source_payload", _slow_fetch)
    fetch = build_source_node_fetcher(
        manifest=_manifest(["a", "b"]),
        profile=SimpleNamespace(),
        var_callable=VarCallable({}),
        providers_dir=None,
        skip_sources=False,
        mock_sources=None,
    )

    t0 = time.monotonic()
    a, b = await asyncio.gather(fetch("a"), fetch("b"))
    elapsed = time.monotonic() - t0

    assert (a.text, b.text) == ("a-payload", "b-payload")
    assert elapsed < _SLEEP * 1.75, f"source fetches serialized on the event loop ({elapsed:.2f}s)"
    # Images pushed from the worker thread are still attributed to their own source node.
    assert {k: [i.name for i in v] for k, v in fetch.collected_images.items()} == {"a": ["a"], "b": ["b"]}


@pytest.mark.asyncio
async def test_concurrent_agent_own_retrievers_do_not_serialize(monkeypatch: pytest.MonkeyPatch) -> None:
    def _slow_retrievers(resolved, **_kw) -> dict[str, str]:
        time.sleep(_SLEEP)
        return dict.fromkeys(resolved, "hit")

    monkeypatch.setattr("abt.core.compose.run_retrievers_parallel", _slow_retrievers)
    retriever = SimpleNamespace(
        type="vector", credentials_ns="", config={}, query=None, prompt_transform=(), prompt_transform_config={}
    )
    manifest = SimpleNamespace(
        agents={n: SimpleNamespace(retrievers=[ResourceRef(ref="kb", vars={})]) for n in ("x", "y")},
        retrievers={"kb": retriever},
    )

    async def _resolve(name: str) -> str | None:
        return await resolve_agent_own_turn(
            name,
            "task",
            manifest=manifest,
            var_callable=VarCallable({}),
            profile=SimpleNamespace(),
            providers_dir=None,
            project_root=None,
            dry_run=False,
            skip_retrievers=False,
        )

    t0 = time.monotonic()
    x, y = await asyncio.gather(_resolve("x"), _resolve("y"))
    elapsed = time.monotonic() - t0

    assert x is not None and "hit" in x
    assert y is not None and "hit" in y
    assert elapsed < _SLEEP * 1.75, f"retrievers serialized on the event loop ({elapsed:.2f}s)"
