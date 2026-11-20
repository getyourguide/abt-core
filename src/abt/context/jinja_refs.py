"""Extract ``context.*()`` / ``var`` / ``source()`` references from Jinja templates.

Agent-to-agent delegation is declared only via the ``subagents:`` frontmatter list —
there is no Jinja call for it in the body.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from jinja2 import Environment, TemplateSyntaxError, nodes, select_autoescape

from abt.context.refs import ContextRef
from abt.context.registry import all_registered_context_provider_names
from abt.log import get_logger

logger = get_logger(__name__)

_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def _unmask_flat(text: str, tokens: list[str]) -> str:
    for i, tok in enumerate(tokens):
        text = text.replace(f"\x00{i}\x00", tok)
    return text


def mask_code_spans_flat(text: str) -> tuple[str, list[str]]:
    """Mask fenced blocks first, then inline; placeholders are ``\\x00n\\x00``."""
    tokens: list[str] = []
    masked = _mask_fenced_code_flat(text, tokens)
    masked = _mask_inline_code_flat(masked, tokens)
    return masked, tokens


def _mask_fenced_code_flat(text: str, tokens: list[str]) -> str:
    parts: list[str] = []
    i = 0
    while i < len(text):
        start = text.find("```", i)
        if start == -1:
            parts.append(text[i:])
            break
        parts.append(text[i:start])
        end = text.find("```", start + 3)
        if end == -1:
            parts.append(text[start:])
            break
        block = text[start : end + 3]
        idx = len(tokens)
        tokens.append(block)
        parts.append(f"\x00{idx}\x00")
        i = end + 3
    return "".join(parts)


def _mask_inline_code_flat(text: str, tokens: list[str]) -> str:
    def repl(m: re.Match[str]) -> str:
        idx = len(tokens)
        tokens.append(m.group(0))
        return f"\x00{idx}\x00"

    return _INLINE_CODE_RE.sub(repl, text)


def _literal_str(node: nodes.Node) -> str | None:
    if isinstance(node, nodes.Const) and isinstance(node.value, str):
        return node.value
    return None


def _eval_kwarg_value(node: nodes.Node) -> Any:
    if isinstance(node, nodes.Const):
        return node.value
    if isinstance(node, nodes.Name):
        return node.name  # unlikely in static templates
    return None


def _call_kwargs_dict(call: nodes.Call) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for kw in call.kwargs:
        if not isinstance(kw, nodes.Keyword):
            continue
        key = kw.key
        val = _eval_kwarg_value(kw.value)
        if val is not None:
            out[key] = val
    return out


def _walk_nodes(root: nodes.Node) -> list[nodes.Node]:
    stack = [root]
    out: list[nodes.Node] = []
    while stack:
        n = stack.pop()
        out.append(n)
        for child in n.iter_child_nodes():
            stack.append(child)
    return out


# String templates are LLM prompts / markdown, not HTML pages — disable autoescape for them.
_PROMPT_JINJA_ENV = Environment(autoescape=select_autoescape(default_for_string=False))


def _jinja_context_method_names(*, providers_dir: Path | None) -> frozenset[str]:
    return frozenset({"local"}) | all_registered_context_provider_names(providers_dir=providers_dir)


INVALID_JINJA_PREFIX = "Invalid Jinja in template"


def is_jinja_syntax_error(exc: BaseException) -> bool:
    """Whether *exc* is a template Jinja could not parse (raised raw or wrapped by :func:`extract_context_refs`)."""
    if isinstance(exc, TemplateSyntaxError):
        return True
    return isinstance(exc, ValueError) and str(exc).startswith(INVALID_JINJA_PREFIX)


def jinja_syntax_error(text: str) -> str | None:
    """The message Jinja gives for *text* (after code-span masking), or ``None`` when it parses."""
    masked, _toks = mask_code_spans_flat(text)
    try:
        _PROMPT_JINJA_ENV.overlay().parse(masked)
    except TemplateSyntaxError as exc:
        return exc.message or str(exc)
    return None


def _extract_context_refs_and_var_flag(
    text: str,
    *,
    providers_dir: Path | None = None,
) -> tuple[list[ContextRef], bool]:
    """Parse *text* for ``context.*()`` and detect ``var()`` calls in one AST walk."""
    env = _PROMPT_JINJA_ENV.overlay()
    masked, _toks = mask_code_spans_flat(text)
    try:
        ast = env.parse(masked)
    except Exception as exc:
        raise ValueError(f"{INVALID_JINJA_PREFIX}: {exc}") from exc

    ctx_by_name: dict[str, ContextRef] = {}
    ctx_order: list[ContextRef] = []
    has_var_calls = False
    context_methods = _jinja_context_method_names(providers_dir=providers_dir)

    for n in _walk_nodes(ast):
        if not isinstance(n, nodes.Call):
            continue
        if isinstance(n.node, nodes.Name) and n.node.name == "var":
            has_var_calls = True
            continue

        if not isinstance(n.node, nodes.Getattr):
            continue
        ga = n.node
        if not isinstance(ga.node, nodes.Name) or ga.node.name != "context":
            continue
        method = ga.attr
        if method not in context_methods:
            continue
        if not n.args:
            continue
        ctx_name = _literal_str(n.args[0])
        if ctx_name is None:
            continue
        kw = _call_kwargs_dict(n)
        kw.pop("mode", None)
        provider = "local" if method == "local" else method
        ref = ContextRef(provider=provider, name=ctx_name, kwargs=dict(kw))
        if ctx_name in ctx_by_name:
            ex = ctx_by_name[ctx_name]
            if ex.provider != provider:
                raise ValueError(f"Context name {ctx_name!r} is used as both {ex.provider!r} and {provider!r}")
            if ex.kwargs != ref.kwargs:
                raise ValueError(
                    f"Conflicting context kwargs for name {ctx_name!r}: first {ex.kwargs!r}, then {ref.kwargs!r}"
                )
        else:
            ctx_by_name[ctx_name] = ref
            ctx_order.append(ref)

    return ctx_order, has_var_calls


def extract_context_refs(text: str, *, providers_dir: Path | None = None) -> list[ContextRef]:
    """Parse *text* for ``context.*()`` calls (after code-span masking)."""
    ctx, _has_var_calls = _extract_context_refs_and_var_flag(text, providers_dir=providers_dir)
    return ctx


def extract_context_refs_with_var_calls(
    text: str,
    *,
    providers_dir: Path | None = None,
) -> tuple[list[ContextRef], bool]:
    """Parse ``context.*()`` refs and return ``(contexts, has_var_calls)`` in one pass."""
    return _extract_context_refs_and_var_flag(text, providers_dir=providers_dir)


def template_has_jinja_markup(text: str) -> bool:
    """True if *text* contains any ``{{`` or ``{%`` delimiter (after code-span masking).

    Callers use this to decide whether a template needs to go through Jinja
    rendering at all. Skipping rendering for genuinely plain text avoids the
    parse cost, but any template with Jinja markup must always be rendered —
    even markup this module doesn't specifically recognize (e.g. a leftover
    ``{{ agent(...) }}`` call, a typo'd name, or ``{{ source(...) }}`` used
    outside its supported location) — so it fails with a clear Jinja
    ``UndefinedError`` instead of shipping into the compiled prompt verbatim.
    """
    masked, _toks = mask_code_spans_flat(text)
    return "{{" in masked or "{%" in masked


def template_has_var_calls(text: str, *, providers_dir: Path | None = None) -> bool:
    """True if *text* contains a Jinja ``var(...)`` call (after code-span masking)."""
    try:
        _ctx, has_var_calls = _extract_context_refs_and_var_flag(text, providers_dir=providers_dir)
    except ValueError:
        return True
    return has_var_calls


def extract_required_var_names(text: str) -> set[str]:
    """Names passed to ``var('name')`` without a default (no second arg, no ``default=`` kw)."""
    env = _PROMPT_JINJA_ENV.overlay()
    masked, _toks = mask_code_spans_flat(text)
    try:
        ast = env.parse(masked)
    except Exception as exc:
        logger.debug("jinja parse failed while extracting required var() names: %s", exc, exc_info=True)
        return set()
    required: set[str] = set()
    for n in _walk_nodes(ast):
        if not isinstance(n, nodes.Call):
            continue
        if not isinstance(n.node, nodes.Name) or n.node.name != "var":
            continue
        if not n.args:
            continue
        name = _literal_str(n.args[0])
        if name is None:
            continue
        if len(n.args) >= 2:
            continue
        if any(isinstance(kw, nodes.Keyword) and kw.key == "default" for kw in n.kwargs):
            continue
        required.add(name)
    return required


def extract_optional_var_names(text: str) -> set[str]:
    """Names passed to ``var('name', ...)`` with a default (positional second arg or ``default=`` kw)."""
    env = _PROMPT_JINJA_ENV.overlay()
    masked, _toks = mask_code_spans_flat(text)
    try:
        ast = env.parse(masked)
    except Exception as exc:
        logger.debug("jinja parse failed while extracting optional var() names: %s", exc, exc_info=True)
        return set()
    optional: set[str] = set()
    for n in _walk_nodes(ast):
        if not isinstance(n, nodes.Call):
            continue
        if not isinstance(n.node, nodes.Name) or n.node.name != "var":
            continue
        if not n.args:
            continue
        name = _literal_str(n.args[0])
        if name is None:
            continue
        if len(n.args) >= 2:
            optional.add(name)
            continue
        if any(isinstance(kw, nodes.Keyword) and kw.key == "default" for kw in n.kwargs):
            optional.add(name)
    return optional


def extract_config_var_names(config: dict[str, Any]) -> tuple[set[str], set[str]]:
    """Scan *config* string values for ``var()`` calls.

    Returns ``(required, optional_only)`` where *required* names must be supplied at
    compile/runtime, and *optional_only* names appear only with a default (or also
    appear required elsewhere — then they are excluded from *optional_only*).

    Non-string values are skipped (ints, bools, lists have no Jinja).
    """
    required: set[str] = set()
    optional: set[str] = set()
    for value in config.values():
        if not isinstance(value, str):
            continue
        required |= extract_required_var_names(value)
        optional |= extract_optional_var_names(value)
    optional -= required
    return required, optional


def io_required_var_names_from_config(config: dict[str, Any]) -> tuple[str, ...]:
    """Names required by ``var('name')`` (no default) across all string values in *config*."""
    req, _ = extract_config_var_names(config)
    return tuple(sorted(req))


def extract_source_refs(text: str) -> list[str]:
    """Names passed to ``source('name')`` calls (after code-span masking)."""
    env = _PROMPT_JINJA_ENV.overlay()
    masked, _toks = mask_code_spans_flat(text)
    try:
        ast = env.parse(masked)
    except Exception as exc:
        raise ValueError(f"Invalid Jinja template while extracting source() references: {exc}") from exc
    out: list[str] = []
    seen: set[str] = set()
    for n in _walk_nodes(ast):
        if not isinstance(n, nodes.Call):
            continue
        if not isinstance(n.node, nodes.Name) or n.node.name != "source":
            continue
        if not n.args:
            continue
        name = _literal_str(n.args[0])
        if name is None:
            continue
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out


def extract_upstream_refs(text: str) -> list[str]:
    """Names passed to ``upstream('name')`` calls (after code-span masking)."""
    env = _PROMPT_JINJA_ENV.overlay()
    masked, _toks = mask_code_spans_flat(text)
    try:
        ast = env.parse(masked)
    except Exception as exc:
        raise ValueError(f"Invalid Jinja template while extracting upstream() references: {exc}") from exc
    out: list[str] = []
    seen: set[str] = set()
    for n in _walk_nodes(ast):
        if not isinstance(n, nodes.Call):
            continue
        if not isinstance(n.node, nodes.Name) or n.node.name != "upstream":
            continue
        if not n.args:
            continue
        name = _literal_str(n.args[0])
        if name is None:
            continue
        if name not in seen:
            seen.add(name)
            out.append(name)
    return out
