"""Unit tests for selective local-context BFS shared by compile and context workflow."""

from __future__ import annotations

from abt.artifacts.selective_local_context_bfs import (
    expand_selective_local_context_refs,
    selective_compile_seed_bodies,
    selective_template_bodies_for_var_scan,
)


def test_expand_bfs_order_and_closure() -> None:
    local_raw = {
        "a": '{{ context.local("b") }}',
        "b": '{{ context.local("c") }}',
        "c": "leaf",
        "orphan": "unused",
    }
    seed = ["Hello {{ context.local('a') }}"]
    bodies, visited = expand_selective_local_context_refs(local_raw, seed)
    assert bodies[0] == seed[0]
    assert "leaf" in bodies
    assert visited == frozenset({"a", "b", "c"})

    visits: list[tuple[str, str]] = []

    def on_local(name: str, text: str) -> None:
        visits.append((name, text.strip()))

    _, visited2 = expand_selective_local_context_refs(
        local_raw,
        seed,
        on_local_context=on_local,
    )
    assert visited2 == visited
    assert [n for n, _ in visits] == ["a", "b", "c"]


def test_selective_seed_bodies_from_consumers() -> None:
    from pathlib import Path

    from abt.artifacts.models import PromptResource
    from abt.runtime.agent_node import AgentNode

    nodes = {
        "x": AgentNode(
            name="x",
            description="d",
            agent_dir=Path("/tmp"),
            source_path=Path("/tmp/agents/x.md"),
            system_prompt="sys",
            raw_system_prompt='{{ context.local("a") }}',
        ),
    }
    prompts = {
        "p": PromptResource(
            unique_id="prompt.test.p",
            name="p",
            source_path="prompts/p.md",
            content="prompt {{ context.local('b') }}",
        ),
    }
    cons = {"agent:x", "prompt:p"}
    seed = selective_compile_seed_bodies(
        cons,
        nodes=nodes,
        prompts=prompts,
        project_root=Path("/tmp"),
    )
    assert seed == ['{{ context.local("a") }}', "prompt {{ context.local('b') }}"]

    local_raw = {"a": "A", "b": "B"}
    full = selective_template_bodies_for_var_scan(
        cons,
        nodes=nodes,
        prompts=prompts,
        project_root=Path("/tmp"),
        local_raw=local_raw,
    )
    assert full[:2] == seed
    assert "A" in full and "B" in full
