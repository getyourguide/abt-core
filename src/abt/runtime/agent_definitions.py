"""Python agent definitions: the ``@agent`` decorator and its extractor.

Lives in ``abt.runtime`` (not ``abt.sdk``) so that ``abt.artifacts`` (the
compiler) can extract agents from a user's ``.py`` module without importing
``abt.sdk`` — ``abt.sdk`` reaches into ``abt.commands``/``abt.runner``, and
``abt.artifacts`` is a lower layer that must not import back up through it.
``abt.sdk.agents`` re-exports ``agent``/``extract_agents_from_module`` from
here so the public ``abt.sdk`` surface is unchanged.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

from abt.runtime.agent_node import AgentNode

_AGENT_MARKER = "__abt_agent_metadata__"


def _assert_jinja_free(agent_name: str, prompt: str) -> None:
    """Raise if *prompt* contains real Jinja expressions (variable/block nodes).

    Uses the Jinja2 AST rather than a substring check so that escaped ``{{}}``
    or syntax-error fragments don't false-positive.
    """
    if "{{" not in prompt and "{%" not in prompt:
        return  # fast path — no Jinja delimiters at all

    from jinja2 import Environment, nodes, select_autoescape

    env = Environment(autoescape=select_autoescape())
    try:
        ast = env.parse(prompt)
    except Exception:
        return  # not valid Jinja — can't be rendered, no guard needed

    has_expression = any(
        not isinstance(child, nodes.TemplateData)
        for node in ast.body
        if isinstance(node, nodes.Output)
        for child in node.nodes
    ) or any(isinstance(node, nodes.Stmt) and not isinstance(node, nodes.Output) for node in ast.body)

    if has_expression:
        raise ValueError(
            f"Agent '{agent_name}': Python agents are Jinja-free — use `activates=[...]` for sub-agent "
            f"refs and plain Python for dynamic content. Found Jinja expression in system prompt."
        )


def agent(**metadata: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Mark a function as an ABT agent definition.

    The decorated function's docstring is used as ``system_prompt`` by default.
    If the function takes no required parameters and returns a non-empty string,
    that return value overrides the docstring as ``system_prompt``.

    Python agents are **Jinja-free by design** — the system prompt must be a
    plain string, no template expressions of any kind. Use Python for dynamic
    prompts and declare sub-agent dependencies explicitly::

        @agent(description="Translator", activates=["grammar-checker"])
        def translator():
            return f"Translate to {os.environ['TARGET_LANG']}."

    Supported keyword arguments mirror the ``.md`` frontmatter fields:
    ``name``, ``description``, ``model_id``, ``temperature``, ``tools``,
    ``skills``, ``tags``, ``mode``, ``routes``, ``recursion_limit``,
    ``output_schema``, ``middleware``, ``access``, ``contract``,
    ``activates``, ``few_shots``, ``on_success``, ``on_failure``, and all
    other :class:`~abt.runtime.agent_node.AgentNode` fields.
    """

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        setattr(fn, _AGENT_MARKER, dict(metadata))
        return fn

    return _decorate


def _required_params(fn: Callable[..., Any]) -> list[inspect.Parameter]:
    sig = inspect.signature(fn)
    required: list[inspect.Parameter] = []
    for p in sig.parameters.values():
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if p.default is inspect.Parameter.empty:
            required.append(p)
    return required


def _resolve_system_prompt(fn: Callable[..., Any]) -> str:
    dynamic_prompt: str | None = None
    required = _required_params(fn)
    if not required:
        try:
            value = fn()
        except Exception as exc:
            raise ValueError(
                f"Agent function '{fn.__name__}' raised an exception during prompt resolution: {exc}"
            ) from exc
        if value is not None and not isinstance(value, str):
            raise ValueError(f"Agent function '{fn.__name__}' returned {type(value).__name__}; expected str or None.")
        if isinstance(value, str) and value.strip():
            dynamic_prompt = value.strip()

    if dynamic_prompt:
        _assert_jinja_free(fn.__name__, dynamic_prompt)
        return dynamic_prompt

    doc = (fn.__doc__ or "").strip()
    if doc:
        _assert_jinja_free(fn.__name__, doc)
        return doc

    raise ValueError(
        f"Agent '{fn.__name__}' has no system prompt. Add a docstring or return a non-empty prompt string."
    )


def extract_agents_from_module(module: ModuleType, *, source_path: Path) -> list[AgentNode]:
    """Extract ``AgentNode`` entries from ``@agent``-decorated functions."""
    out: list[AgentNode] = []
    for attr in vars(module).values():
        if not callable(attr):
            continue
        raw_meta = getattr(attr, _AGENT_MARKER, None)
        if not isinstance(raw_meta, dict):
            continue

        fn = attr
        meta = dict(raw_meta)
        raw_name = meta.pop("name", None)
        name = str(raw_name).strip() if raw_name is not None else fn.__name__
        if not name:
            name = fn.__name__

        payload = {
            **meta,
            "name": name,
            "system_prompt": _resolve_system_prompt(fn),
            "raw_system_prompt": "",
            "agent_dir": source_path.parent.resolve(),
            "source_path": source_path.resolve(),
        }
        out.append(AgentNode.model_validate(payload))
    return out


__all__ = ["agent", "extract_agents_from_module"]
