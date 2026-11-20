"""Jinja2 rendering for agent prompts with ``context.*()`` callables.

Agent-to-agent delegation is declared only via the ``subagents:`` frontmatter list —
there is no Jinja call for it in the body.
"""

from __future__ import annotations

from abt.context.jinja_refs import (
    extract_config_var_names,
    extract_context_refs,
    extract_context_refs_with_var_calls,
    extract_required_var_names,
    extract_source_refs,
    extract_upstream_refs,
    io_required_var_names_from_config,
    mask_code_spans_flat,
    template_has_jinja_markup,
    template_has_var_calls,
)
from abt.context.namespace import (
    ContextNamespace,
    EnvVarCallable,
    EnvVarError,
    VarCallable,
    render_prompt,
    render_prompt_context_only,
    render_prompt_override,
)
from abt.context.refs import ContextRef
from abt.context.registry import (
    ContextProvider,
    all_registered_context_provider_names,
    context_provider,
    resolve_context_provider,
)

__all__ = [
    "ContextNamespace",
    "ContextProvider",
    "ContextRef",
    "EnvVarCallable",
    "EnvVarError",
    "VarCallable",
    "all_registered_context_provider_names",
    "context_provider",
    "extract_config_var_names",
    "extract_context_refs",
    "extract_context_refs_with_var_calls",
    "extract_required_var_names",
    "extract_source_refs",
    "extract_upstream_refs",
    "io_required_var_names_from_config",
    "mask_code_spans_flat",
    "render_prompt",
    "render_prompt_context_only",
    "render_prompt_override",
    "resolve_context_provider",
    "template_has_jinja_markup",
    "template_has_var_calls",
]
