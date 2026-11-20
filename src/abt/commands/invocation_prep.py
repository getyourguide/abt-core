"""Manifest-driven prompt resolution for ``abt run``.

Lives under :mod:`abt.commands` (not :mod:`abt.cli`) because it operates purely
on the compiled :class:`WritableManifest` and runtime state — no Click, no
terminal styling, no file-capture concerns. CLI modules re-export this at
import time.
"""

from __future__ import annotations

from abt.artifacts import WritableManifest
from abt.artifacts.prompts import resolve_user_prompt_argument
from abt.context import VarCallable
from abt.context.jinja_refs import extract_source_refs, extract_upstream_refs
from abt.exceptions import AbtError
from abt.selector import SelectedAgent

__all__ = ["reject_unresolved_workflow_refs", "resolve_agent_prompt_for_run"]


def reject_unresolved_workflow_refs(resolved: str, *, agent_name: str) -> None:
    """A resolved prompt still containing ``upstream()``/``source()`` means it was written
    for a workflow prompt node and reached this agent outside any workflow (bare ``abt run``),
    which has no predecessor result to substitute, so the call would
    otherwise reach the model as literal, unrendered Jinja text.
    """
    upstream_refs = extract_upstream_refs(resolved)
    source_refs = extract_source_refs(resolved)
    if not upstream_refs and not source_refs:
        return
    func_name, ref = ("upstream", upstream_refs[0]) if upstream_refs else ("source", source_refs[0])
    raise AbtError(
        f"Agent '{agent_name}': resolved prompt still contains {{{{ {func_name}({ref!r}) }}}} — "
        f"this prompt is a workflow prompt node and only resolves {func_name}() when reached "
        "through a workflow's predecessor edges. Run it via 'abt dispatch -s <workflow>' instead "
        "of 'abt run -s', or move the standalone task text out of this prompt file.",
        code="E_PROMPT_UNRESOLVED_WORKFLOW_REF",
    )


def resolve_agent_prompt_for_run(
    *,
    manifest: WritableManifest,
    selected: SelectedAgent,
    prompt: str,
    merged_template_vars: dict[str, str],
    prompt_as_literal: bool = False,
) -> str:
    """Resolve the user message for ``abt run -s AGENT``.

    *prompt* may be literal task text **or** the unambiguous basename of a discovered
    ``prompts/**/*.md`` entry on the manifest (a value containing ``/`` is always treated
    as literal text, never looked up; same resolution as
    :func:`~abt.artifacts.prompts.resolve_user_prompt_argument`, which also renders a
    non-matching *prompt* as a ``var()``-templated literal override).
    *prompt_as_literal* (``--auto``) forces inline text with no named-prompt lookup and
    no rendering — an auto-routed query is natural-language text, not a template.
    *prompt* is required (an agent has no default turn of its own); raises
    ``E_CLI_USAGE`` when empty.
    """
    prompt_key = (prompt or "").strip()
    if not prompt_key:
        raise AbtError(
            f"No user message for agent '{selected.name}'. Use -p/--prompt with the task text or a prompt name.",
            code="E_CLI_USAGE",
        )
    if prompt_as_literal:
        return prompt_key
    resolved = resolve_user_prompt_argument(prompt_key, manifest, var_callable=VarCallable(merged_template_vars))
    reject_unresolved_workflow_refs(resolved, agent_name=selected.name)
    return resolved
