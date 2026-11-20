"""Jinja rendering for ``config:`` string values (inputs, outputs, middleware, ``abt.yaml``).

Two phases:

* **Compile** (:func:`render_io_config_value` / :func:`render_config_tree`) renders ``var()``.
  With *defer_env_var*, a string that references ``env_var()`` is **not** rendered: its whole
  expression (filters, ``or`` defaults, ``{% if %}``) is kept for run time, with each
  ``var()`` call frozen into the string literal it renders to. Secrets never reach the
  manifest and env-dependent logic sees the real value, not a placeholder.
* **Run** (:func:`render_runtime_config_value` / :func:`render_runtime_config_tree`) renders
  those kept expressions whole, with the real ``env_var``, in a sandbox. The one helper every consumer
  (source fetch/thread key, exposure dispatch, middleware build) uses. A resource records which of its
  strings were kept (:func:`template_paths`) and renders only those, so text a ``var()`` produced is
  final and never evaluated as a template.
"""

from __future__ import annotations

import ast
import functools
from collections.abc import Collection
from typing import Any

from jinja2 import StrictUndefined, meta, select_autoescape
from jinja2.exceptions import TemplateSyntaxError, UndefinedError
from jinja2.sandbox import SandboxedEnvironment

from abt.context.namespace import EnvVarCallable, EnvVarError, VarCallable

_ENV_VAR = EnvVarCallable()

#: Raised by strict rendering for a missing ``var()``/bad ``env_var()`` (re-exported so callers
#: outside the context layer need not import Jinja).
TemplateUndefinedError = UndefinedError


#: Location of a string inside a nested config: dict keys (always ``str``, as in the JSON manifest) and list
#: indexes (``int``) leading to it.
ConfigPath = tuple[str | int, ...]


def _inert(value: Any) -> Any:
    """A string containing ``{`` becomes a Jinja string expression that a later render turns back into it."""
    return f"{{{{ {value!r} }}}}" if isinstance(value, str) and "{" in value else value


@functools.cache
def _io_config_jinja_environment(*, inert_output: bool = False) -> SandboxedEnvironment:
    # Sandboxed because the string rendered at run time can carry text from a variable (chat or webhook
    # content); a sandbox keeps ``{{ x.__class__ }}``-style attribute walks from reaching Python internals.
    # ``finalize`` runs on what each ``{{ }}`` emits, after the expression is computed, so filters and
    # comparisons still see the original ``var()`` value while only the emitted text is made inert.
    return SandboxedEnvironment(
        undefined=StrictUndefined,
        autoescape=select_autoescape(default_for_string=False),
        finalize=_inert if inert_output else None,
    )


def _is_template(value: Any) -> bool:
    return isinstance(value, str) and ("{{" in value or "{%" in value)


@functools.cache
def _template_uses_env_var(template: str) -> bool:
    # Jinja's own parse, so an alias (``{% set get = env_var %}``) counts while comments and string
    # literals (``var('env_var')``) do not. A template that does not parse is deferred, not rendered.
    env = _io_config_jinja_environment()
    try:
        return "env_var" in meta.find_undeclared_variables(env.parse(template))
    except TemplateSyntaxError:
        return True


def references_env_var(value: Any) -> bool:
    """Whether *value* is a template string that uses ``env_var`` (resolved at run time)."""
    return _is_template(value) and _template_uses_env_var(value)


def _template_paths(value: Any, *, every_template: bool, at: ConfigPath) -> tuple[ConfigPath, ...]:
    if isinstance(value, dict):
        children: list[tuple[str | int, Any]] = [(str(k), v) for k, v in value.items()]
    elif isinstance(value, list):
        children = list(enumerate(value))
    else:
        keep = _is_template(value) if every_template else references_env_var(value)
        return (at,) if keep else ()
    return tuple(
        path for key, child in children for path in _template_paths(child, every_template=every_template, at=(*at, key))
    )


def deferred_config_paths(config: dict[str, Any], *, nested_templates: bool) -> tuple[ConfigPath, ...]:
    """Paths in a source/exposure *config* whose strings are rendered at run time.

    A string that uses ``env_var()`` is always one. *nested_templates* adds every template string inside a
    nested dict/list: compile renders top-level values only and leaves those alone, so their ``var()``
    resolves at run time (a ``--manifest`` run can supply it then). A config whose ``var()`` calls were
    already rendered (ad-hoc ``--expose``) passes ``False``.

    Everything listed is operator-written text, never the output of a ``var()``.
    """
    return tuple(
        path
        for key, value in config.items()
        for path in _template_paths(
            value, every_template=nested_templates and isinstance(value, dict | list), at=(str(key),)
        )
    )


def _literal(kind: str, text: str) -> Any:
    if kind in ("string", "integer", "float"):
        return ast.literal_eval(text)
    if kind == "name" and text in ("none", "None"):
        return None
    if kind == "name" and text in ("true", "True", "false", "False"):
        return text.lower() == "true"
    raise ValueError(text)


def _freeze_var_calls(template: str, var_callable: VarCallable) -> str:
    """Replace each ``var(<literal args>)`` call in *template* with the string literal it renders to.

    ``var()`` is compile-time, so its value is fixed into the kept expression; the rest of the
    template (``env_var()``, filters, control flow) is left byte-for-byte intact.
    """
    env = _io_config_jinja_environment()
    tokens = [(kind, text) for _, kind, text in env.lex(template)]
    if "".join(text for _, text in tokens) != template:  # pragma: no cover - defensive
        raise TemplateUndefinedError(f"cannot defer env_var() in {template!r}: template did not round-trip")
    significant = [i for i, (kind, _) in enumerate(tokens) if kind != "whitespace"]
    out: list[str] = []
    pos = 0  # index into ``tokens`` already emitted
    k = 0  # index into ``significant``
    while k < len(significant):
        i = significant[k]
        kind, text = tokens[i]
        prev = tokens[significant[k - 1]][1] if k else ""
        is_call = (
            kind == "name"
            and text == "var"
            and prev != "."
            and k + 1 < len(significant)
            and tokens[significant[k + 1]][1] == "("
        )
        if not is_call:
            k += 1
            continue
        args: list[Any] = []
        kwargs: dict[str, Any] = {}
        j = k + 2
        try:
            while tokens[significant[j]][1] != ")":
                a_kind, a_text = tokens[significant[j]]
                if a_kind == "name" and tokens[significant[j + 1]][1] == "=":
                    v_kind, v_text = tokens[significant[j + 2]]
                    kwargs[a_text] = _literal(v_kind, v_text)
                    j += 3
                else:
                    args.append(_literal(a_kind, a_text))
                    j += 1
                if tokens[significant[j]][1] == ",":
                    j += 1
                elif tokens[significant[j]][1] != ")":
                    raise ValueError(tokens[significant[j]][1])
        except (ValueError, SyntaxError, IndexError) as exc:
            raise TemplateUndefinedError(
                f"var() arguments must be literals in a value that uses env_var(): {template!r}"
            ) from exc
        out.extend(t for _, t in tokens[pos:i])
        out.append(repr(var_callable(*args, **kwargs)))
        pos = significant[j] + 1
        k = j + 1
    out.extend(t for _, t in tokens[pos:])
    return "".join(out)


def render_io_config_value(
    value: Any,
    *,
    var_callable: VarCallable,
    strict: bool = False,
    defer_env_var: bool = False,
    inert_var_output: bool = False,
) -> Any:
    """Compile-time render of one config value; only template strings are rendered.

    When *strict* is True, a missing ``var()`` raises instead of returning the original string
    unchanged. *defer_env_var* keeps a string that calls ``env_var()`` for
    :func:`render_runtime_config_value` (``var()`` frozen in, see :func:`_freeze_var_calls`).

    *inert_var_output* is for a value whose consumer renders every template-looking string at run time
    (middleware, merged from several layers): every string an expression emits that contains ``{`` is written
    as a Jinja string expression (:func:`_inert`), so that render gives back the text itself.
    """
    if not _is_template(value):
        return value
    try:
        if defer_env_var and references_env_var(value):
            return _freeze_var_calls(value, var_callable)
        env = _io_config_jinja_environment(inert_output=inert_var_output)
        rendered = env.from_string(value).render(var=var_callable, env_var=_ENV_VAR)
    except EnvVarError:
        raise
    except UndefinedError:
        if strict:
            raise
        return value
    return rendered


def _coerce_rendered_scalar(value: Any) -> Any:
    """Coerce a Jinja-rendered string back to int/float/bool when it parses as one."""
    if not isinstance(value, str):
        return value
    for cast in (int, float):
        try:
            return cast(value)
        except ValueError:
            pass
    if value.lower() in ("true", "false"):
        return value.lower() == "true"
    return value


def render_config_tree(
    value: Any,
    *,
    var_callable: VarCallable,
    strict: bool = True,
    coerce_scalars: bool = False,
    defer_env_var: bool = False,
    inert_var_output: bool = False,
) -> Any:
    """Recursively compile-render every templated string in a nested ``dict``/``list`` config.

    *coerce_scalars* turns rendered strings like ``"30"`` back into ``30`` — for
    untyped ``dict[str, Any]`` blocks (middleware) that no pydantic model coerces later.
    *defer_env_var* keeps ``env_var()`` strings for the run-time render (secret-bearing config).
    *inert_var_output*: see :func:`render_io_config_value`.
    """
    kw = {
        "var_callable": var_callable,
        "strict": strict,
        "coerce_scalars": coerce_scalars,
        "defer_env_var": defer_env_var,
        "inert_var_output": inert_var_output,
    }
    if isinstance(value, dict):
        return {k: render_config_tree(v, **kw) for k, v in value.items()}
    if isinstance(value, list):
        return [render_config_tree(v, **kw) for v in value]
    if not _is_template(value):
        return value
    deferred = defer_env_var and references_env_var(value)
    rendered = render_io_config_value(
        value,
        var_callable=var_callable,
        strict=strict,
        defer_env_var=defer_env_var,
        inert_var_output=inert_var_output,
    )
    return _coerce_rendered_scalar(rendered) if coerce_scalars and not deferred else rendered


_NO_VARS = VarCallable({})


def render_runtime_config_value(
    value: Any, *, var_callable: VarCallable | None = None, coerce_scalars: bool = False
) -> Any:
    """Run-time render of one compiled config value: resolve a kept ``env_var()`` expression.

    The whole expression is rendered in one pass with the real ``env_var`` (and *var_callable*
    for a resource that was never compiled, e.g. built in code). A missing environment variable
    without a default raises :class:`~abt.context.namespace.EnvVarError` naming it; a missing
    ``var()`` leaves the value unchanged (gated separately, see :mod:`abt.io_gating`).
    """
    if not _is_template(value):
        return value
    try:
        rendered = (
            _io_config_jinja_environment().from_string(value).render(var=var_callable or _NO_VARS, env_var=_ENV_VAR)
        )
    except EnvVarError:
        raise
    except UndefinedError:
        return value
    except TemplateSyntaxError as exc:
        raise EnvVarError(f"Could not render config value {value!r}: {exc}") from exc
    return _coerce_rendered_scalar(rendered) if coerce_scalars else rendered


def render_runtime_config_tree(
    value: Any,
    *,
    var_callable: VarCallable | None = None,
    coerce_scalars: bool = False,
    paths: Collection[ConfigPath] | None = None,
) -> Any:
    """:func:`render_runtime_config_value` over a nested ``dict``/``list`` config.

    With *paths* (from :func:`deferred_config_paths`, recorded at compile) only the strings at those paths
    render; every other string is final text, whatever it looks like. Without it every
    template-looking string renders: a config that was never compiled (built in code), or one where
    compile made ``var()`` output inert (``inert_var_output``).
    """
    only = None if paths is None else frozenset(tuple(p) for p in paths)

    def walk(node: Any, at: ConfigPath) -> Any:
        if isinstance(node, dict):
            return {k: walk(v, (*at, str(k))) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, (*at, i)) for i, v in enumerate(node)]
        if only is not None and at not in only:
            return node
        return render_runtime_config_value(node, var_callable=var_callable, coerce_scalars=coerce_scalars)

    return walk(value, ())
