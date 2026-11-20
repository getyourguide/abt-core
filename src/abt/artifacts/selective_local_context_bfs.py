"""Selective BFS over local ``context/*.md`` files referenced from template bodies.

Used by compile-time context resolution and by selective ``var()`` scanning so both paths
traverse the same local-context closure from agent/prompt consumers.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from abt.context import extract_context_refs as extract_template_context_refs

if TYPE_CHECKING:
    from abt.artifacts.models import PromptResource
    from abt.runtime.agent_node import AgentNode


def selective_compile_seed_bodies(
    selected_consumers: set[str],
    *,
    nodes: dict[str, AgentNode],
    prompts: dict[str, PromptResource],
    project_root: Path,
) -> list[str]:
    """Raw template bodies for ``agent:`` / ``prompt:`` keys in *selected_consumers*.

    Keys are processed in sorted order so full vs selective compiles are deterministic.
    """
    bodies: list[str] = []
    for key in sorted(selected_consumers):
        if key.startswith("agent:"):
            node = nodes.get(key.removeprefix("agent:"))
            if node is not None:
                body = (node.raw_system_prompt or node.system_prompt or "").strip()
                if body:
                    bodies.append(body)
        elif key.startswith("prompt:"):
            pr = prompts.get(key.removeprefix("prompt:"))
            if pr is not None and pr.content.strip():
                bodies.append(pr.content)
    return bodies


def expand_selective_local_context_refs(
    local_raw: dict[str, str],
    seed_bodies: list[str],
    *,
    on_local_context: Callable[[str, str], None] | None = None,
    providers_dir: Path | None = None,
) -> tuple[list[str], frozenset[str]]:
    """BFS over local context files reachable from *seed_bodies* via ``context.local(...)``.

    Returns ``(bodies_for_var_scan, visited_local_names)`` where *bodies_for_var_scan* is
    *seed_bodies* followed by each visited local file's raw content (non-empty only), in BFS
    order — matching prior :func:`_template_bodies_for_selective_var_scan` behavior.

    When *on_local_context* is set, it is invoked as ``on_local_context(name, text)`` for each
    dequeued local context whose text is non-empty after strip (same as
    :func:`_compile_project_contexts` selective mode).
    """
    bodies: list[str] = list(seed_bodies)
    seen_local: set[str] = set()
    q: deque[str] = deque()

    def absorb_refs_from_text(text: str) -> None:
        ctx_refs = extract_template_context_refs(text, providers_dir=providers_dir)
        for ref in ctx_refs:
            if ref.provider == "local" and ref.name in local_raw and ref.name not in seen_local:
                seen_local.add(ref.name)
                q.append(ref.name)

    for body in seed_bodies:
        absorb_refs_from_text(body)

    while q:
        cname = q.popleft()
        text = local_raw.get(cname, "")
        if text.strip():
            bodies.append(text)
            if on_local_context is not None:
                on_local_context(cname, text)
        absorb_refs_from_text(text)

    return bodies, frozenset(seen_local)


def selective_template_bodies_for_var_scan(
    selected_consumers: set[str],
    *,
    nodes: dict[str, AgentNode],
    prompts: dict[str, PromptResource],
    project_root: Path,
    local_raw: dict[str, str],
    providers_dir: Path | None = None,
) -> list[str]:
    """Bodies whose ``var()`` requirements apply for a selective compile."""
    seed = selective_compile_seed_bodies(
        selected_consumers,
        nodes=nodes,
        prompts=prompts,
        project_root=project_root,
    )
    bodies, _ = expand_selective_local_context_refs(local_raw, seed, providers_dir=providers_dir)
    return bodies
