"""Jinja2 rendering of ``{{ context.*() }}`` in agent bodies.

Agent-to-agent delegation is declared only via the ``subagents:`` frontmatter list —
there is no Jinja call for it in the body.

Code spans (fenced and inline) are masked so literal ``{{`` in examples is preserved.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.context import (
    ContextNamespace,
    VarCallable,
    extract_context_refs_with_var_calls,
    extract_source_refs,
    extract_upstream_refs,
    render_prompt,
    template_has_jinja_markup,
)
from abt.runtime.agent_node import AgentNode

__all__ = [
    "compiled_system_prompt",
    "compiled_system_prompt_variants",
]


def compiled_system_prompt_variants(
    node: AgentNode,
    *,
    context_cache: dict[str, str] | None = None,
    var_callable: VarCallable | None = None,
    file_index: dict[str, tuple[str, str]] | None = None,
    providers_dir: Path | None = None,
    context_mode: str = "auto",
    checkpoint_execute_ctx: Any | None = None,
) -> tuple[str, str, str]:
    """Compute manifest + two runtime prompts in one pass (single context/var scan).

    Returns ``(for_manifest_artifact, runtime_with_file_tools, runtime_no_file_tools)``.
    """
    suffix = node.source_path.suffix
    if suffix == ".py":
        return "", node.system_prompt, node.system_prompt
    raw = node.raw_system_prompt or node.system_prompt
    if not raw:
        sp = node.system_prompt
        return sp, sp, sp

    has_markup = template_has_jinja_markup(raw)
    if has_markup:
        source_refs = extract_source_refs(raw)
        if source_refs:
            raise ValueError(
                f"{{{{ source({source_refs[0]!r}) }}}} is not allowed in an agent body — "
                "source() only resolves inside a prompts/*.md template. Move this content "
                "into a prompts/*.md file (referenced from the workflow's prompts: list) "
                "instead of the agent's own markdown body."
            )
        upstream_refs = extract_upstream_refs(raw)
        if upstream_refs:
            raise ValueError(
                f"{{{{ upstream({upstream_refs[0]!r}) }}}} is not allowed in an agent body — "
                "upstream() only resolves inside a prompts/*.md template, rendered against a "
                "specific workflow node's predecessors. Move this content into a prompts/*.md "
                "file instead of the agent's own markdown body."
            )

    ctx_refs, has_var_calls = extract_context_refs_with_var_calls(raw, providers_dir=providers_dir)
    if not ctx_refs and not has_var_calls and not has_markup:
        return raw, raw, raw

    if ctx_refs:
        if context_cache is None:
            raise ValueError("context_cache is required when the prompt references context.*()")
        fi = file_index or {}
        artifact_ns = ContextNamespace(
            context_cache,
            has_file_tools=True,
            file_index=fi,
            for_artifact=True,
            default_mode=context_mode,
        )
        rt_file_ns = ContextNamespace(
            context_cache,
            has_file_tools=True,
            file_index=fi,
            for_artifact=False,
            default_mode=context_mode,
        )
        rt_no_file_ns = ContextNamespace(
            context_cache,
            has_file_tools=False,
            file_index=fi,
            for_artifact=False,
            default_mode=context_mode,
        )
        artifact = render_prompt(
            raw,
            context_namespace=artifact_ns,
            var_callable=var_callable,
            checkpoint_execute_ctx=checkpoint_execute_ctx,
        )
        rt_file = render_prompt(
            raw,
            context_namespace=rt_file_ns,
            var_callable=var_callable,
            checkpoint_execute_ctx=checkpoint_execute_ctx,
        )
        rt_no_file = render_prompt(
            raw,
            context_namespace=rt_no_file_ns,
            var_callable=var_callable,
            checkpoint_execute_ctx=checkpoint_execute_ctx,
        )
        return artifact, rt_file, rt_no_file

    once = render_prompt(
        raw,
        context_namespace=None,
        var_callable=var_callable,
        checkpoint_execute_ctx=checkpoint_execute_ctx,
    )
    return once, once, once


def compiled_system_prompt(
    node: AgentNode,
    *,
    for_manifest_artifact: bool = False,
    context_cache: dict[str, str] | None = None,
    var_callable: VarCallable | None = None,
    has_file_tools: bool = True,
    file_index: dict[str, tuple[str, str]] | None = None,
    providers_dir: Path | None = None,
    context_mode: str = "auto",
    checkpoint_execute_ctx: Any | None = None,
) -> str:
    """Return the LLM-facing or manifest snapshot system prompt.

    * ``for_manifest_artifact=True`` — match :func:`abt.artifacts.compile_manifest` (no body for ``.py``).
    * ``for_manifest_artifact=False`` — runtime / subagents (``.py`` keeps resolved ``system_prompt``).
    When *context_cache* is provided, ``{{ context.*() }}`` in markdown bodies is expanded.
    """
    artifact, rt_file, rt_no_file = compiled_system_prompt_variants(
        node,
        context_cache=context_cache,
        var_callable=var_callable,
        file_index=file_index,
        providers_dir=providers_dir,
        context_mode=context_mode,
        checkpoint_execute_ctx=checkpoint_execute_ctx,
    )
    if for_manifest_artifact:
        return artifact
    return rt_file if has_file_tools else rt_no_file
