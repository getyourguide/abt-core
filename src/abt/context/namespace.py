"""Runtime Jinja callables (``context``, ``var``) and prompt rendering.

Agent-to-agent delegation is declared only via the ``subagents:`` frontmatter list —
there is no Jinja call for it in the body.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader, StrictUndefined, select_autoescape
from jinja2.exceptions import TemplateNotFound, UndefinedError
from jinja2.loaders import BaseLoader
from jinja2.sandbox import SandboxedEnvironment

from abt.context.jinja_refs import _unmask_flat, mask_code_spans_flat
from abt.context.refs import ContextRef
from abt.infra.env import parse_bool_flag
from abt.infra.io.path_sanitize import safe_unicode_filename_stem
from abt.packages.discovery import parse_macros_dirs_env
from abt.secrets import read_env

_PROMPT_INLINE = "__abt_inline_prompt__.j2"


class _AbtPackageMacroNamespaceLoader(BaseLoader):
    """``{% import 'pkg_python_id' as x %}`` → merged ``macros/*.md`` in that package."""

    def __init__(self, project_root: Path) -> None:
        self._project_root = project_root.resolve()

    def get_source(self, environment: Environment, template: str) -> tuple[str, str | None, Callable[[], bool] | None]:
        from abt.packages.discovery import resolve_package_root_by_python_id

        if "/" in template or "\\" in template or "." in template:
            raise TemplateNotFound(template)
        pkg = resolve_package_root_by_python_id(self._project_root, template)
        if pkg is None:
            raise TemplateNotFound(template)
        mdir = pkg / "macros"
        if not mdir.is_dir():
            raise TemplateNotFound(template)
        parts: list[str] = []
        for f in sorted(mdir.glob("*.md")):
            try:
                parts.append(f.read_text(encoding="utf-8"))
            except OSError:
                continue
        if not parts:
            raise TemplateNotFound(template)
        src = "\n\n".join(parts)
        return src, str(mdir / "_namespace_.jinja"), lambda: True


def _jinja_env_for_masked_prompt(masked: str, *, sandbox: bool = False) -> Environment:
    # A sandboxed render parses the text itself (``from_string``): the inline template must not be loadable by
    # name, or ``{% include %}`` of it would recurse. Macro directories hold project-authored text that is
    # already model-visible, so ``{% import %}`` of it stays available.
    loaders: list[BaseLoader] = [] if sandbox else [DictLoader({_PROMPT_INLINE: masked})]
    for p in parse_macros_dirs_env():
        if p.is_dir():
            loaders.append(FileSystemLoader(str(p)))
    pr = os.environ.get("ABT_PROJECT_ROOT", "").strip()
    if pr:
        root = Path(pr).absolute()
        if root.is_dir():
            loaders.append(_AbtPackageMacroNamespaceLoader(root))
    env_cls = SandboxedEnvironment if sandbox else Environment
    return env_cls(
        loader=ChoiceLoader(loaders),
        undefined=StrictUndefined,
        autoescape=select_autoescape(default_for_string=False),
    )


class VarCallable:
    """Callable exposed as ``var`` in Jinja (dbt-style ``{{ var('x') }}`` / ``{{ var('x', 'd') }}``)."""

    _NOTSET = object()

    def __init__(self, merged: dict[str, str]) -> None:
        self._merged = merged

    def as_str_dict(self) -> dict[str, str]:
        """Snapshot of merged CLI/YAML vars (for simple string substitution outside Jinja)."""
        return dict(self._merged)

    def __call__(self, name: str, default: Any = _NOTSET) -> str:
        if name in self._merged:
            return str(self._merged[name])
        if default is not self._NOTSET:
            return "" if default is None else str(default)
        raise UndefinedError(
            f"Required template variable {name!r} is not defined. "
            "Define it in vars.yaml, under vars: in abt.yaml, or pass --vars on the CLI."
        )


_ENV_VAR_TYPES = frozenset({"str", "bool", "int", "float"})


class EnvVarError(UndefinedError):
    """``env_var()`` failure: missing+no-default, bad type coercion, or unsupported ``type=``.

    Unlike a plain :class:`VarCallable` miss, this always propagates — even through the
    lenient (``strict=False``) config-render path — because an environment variable can't
    become available later the way a project var might; a bad ``env_var()`` call is always
    a real config problem, never something to silently degrade to literal template text for.

    *variable* names the unset variable when the failure is a missing one, so callers can report it.
    """

    def __init__(self, message: str, *, variable: str | None = None) -> None:
        super().__init__(message)
        self.variable = variable


def _coerce_env_var_string(name: str, type_name: str, raw: str) -> Any:
    """Coerce *raw* (an env var's or string default's value) to *type_name*, or raise."""
    if type_name == "str":
        return raw
    if type_name == "bool":
        parsed = parse_bool_flag(raw)
        if parsed is None:
            raise EnvVarError(
                f"env_var({name!r}, type='bool'): value {raw!r} is not a recognized boolean "
                "(use one of 1/0, true/false, yes/no, on/off)."
            )
        return parsed
    if type_name == "int":
        try:
            return int(raw.strip())
        except ValueError as exc:
            raise EnvVarError(f"env_var({name!r}, type='int'): value {raw!r} is not a valid int.") from exc
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise EnvVarError(f"env_var({name!r}, type='float'): value {raw!r} is not a valid float.") from exc


def _validate_native_default(name: str, type_name: str, default: Any) -> Any:
    """Check a non-string ``default`` (``type_name != "str"``) matches the declared type, or raise.

    ``bool`` is a subclass of ``int`` in Python, so a plain ``isinstance`` check would let
    ``env_var('X', default=1, type='bool')`` through as ``1`` (not ``True``/``False``), and
    ``env_var('X', default=True, type='int')`` through as ``True`` — both silently violate the
    declared type. Checked explicitly instead.
    """
    is_bool = isinstance(default, bool)
    if type_name == "bool":
        if is_bool:
            return default
    elif not is_bool:
        if type_name == "int" and isinstance(default, int):
            return default
        if type_name == "float" and isinstance(default, (int, float)):
            return float(default)
    raise EnvVarError(
        f"env_var({name!r}, type={type_name!r}): default {default!r} ({type(default).__name__}) "
        "doesn't match the declared type."
    )


def _coerce_default(name: str, type_name: str, default: Any) -> Any:
    """Coerce *default* to match *type_name* — the same contract a live env var value gets.

    Applies regardless of the default's own Python type, so the return type never depends on
    whether the env var happened to be set (a string default is parsed same as a live value; a
    native default is validated against — or, for ``type="str"``, stringified to match — the
    declared type).
    """
    if isinstance(default, str):
        return _coerce_env_var_string(name, type_name, default) if type_name != "str" else default
    if type_name == "str":
        return str(default)
    return _validate_native_default(name, type_name, default)


class EnvVarCallable:
    """Callable exposed as ``env_var`` in Jinja: ``{{ env_var('NAME') }}`` / ``{{ env_var('NAME', 'default') }}``.

    Unlike :class:`VarCallable`, the source (``os.environ``) is always a string, so an
    optional ``type=`` kwarg (``"str"`` default, or ``"bool"``/``"int"``/``"float"``) coerces
    it. A string ``default`` is coerced the same way, so the return type doesn't depend on
    whether the value came from the environment or the default.
    """

    _NOTSET = object()

    def __call__(self, name: str, default: Any = _NOTSET, **kwargs: Any) -> Any:
        type_name = kwargs.pop("type", "str")
        if kwargs:
            raise EnvVarError(f"env_var({name!r}): unexpected keyword argument(s) {sorted(kwargs)}.")
        if type_name not in _ENV_VAR_TYPES:
            raise EnvVarError(
                f"env_var({name!r}): unsupported type={type_name!r}, expected one of {sorted(_ENV_VAR_TYPES)}."
            )
        raw = read_env(name)
        if raw is None:
            if default is self._NOTSET:
                raise EnvVarError(
                    f"Required environment variable {name!r} is not set. "
                    f"Set it in the environment, or pass a default: env_var({name!r}, <default>).",
                    variable=name,
                )
            return _coerce_default(name, type_name, default)
        return _coerce_env_var_string(name, type_name, raw)


_VALID_CONTEXT_MODES = frozenset({"auto", "lazy", "full"})


def resolve_context_mode(project_default: str | None) -> str:
    """Resolve effective context_mode: abt.yaml config > env var > ``auto``."""
    if project_default and project_default.strip().lower() in _VALID_CONTEXT_MODES:
        return project_default.strip().lower()
    from abt.infra.config.settings import get_settings

    env_raw = get_settings().context_mode.strip().lower()
    if env_raw in _VALID_CONTEXT_MODES:
        return env_raw
    return "auto"


class ContextNamespace:
    """``context`` object for Jinja: ``local``, built-in externals, and registered providers."""

    def __init__(
        self,
        cache: dict[str, str],
        *,
        has_file_tools: bool,
        file_index: dict[str, tuple[str, str]] | None = None,
        for_artifact: bool = False,
        default_mode: str = "auto",
    ) -> None:
        self._cache = cache
        self._has_file_tools = has_file_tools
        self._file_index = file_index or {}
        self._for_artifact = for_artifact
        self._default_mode = default_mode

    def _effective_max_chars(self, explicit: int) -> int:
        if explicit and explicit > 0:
            return int(explicit)
        env_raw = os.environ.get("ABT_CONTEXT_DEFAULT_MAX_CHARS", "0")
        try:
            env_v = int(env_raw)
        except ValueError:
            env_v = 0
        return env_v if env_v > 0 else 0

    def _providers_dir_from_env(self) -> Path | None:
        raw = os.environ.get("ABT_PROVIDERS_DIR")
        if not raw:
            return None
        return Path(raw).resolve()

    def _external_source(self, provider: str, name: str, kw: dict[str, Any]) -> str:
        from abt.context.registry import resolve_context_provider

        prov = resolve_context_provider(provider, providers_dir=self._providers_dir_from_env())
        if prov is None:
            raise ValueError(f"No context provider registered for {provider!r}")
        ref = ContextRef(provider=provider, name=name, kwargs=dict(kw))
        if hasattr(prov, "source_string"):
            return prov.source_string(ref)  # type: ignore[no-any-return]
        return provider

    def _external_lookup(self, provider: str, name: str, **kw: Any) -> str:
        mode = str(kw.pop("mode", "") or "")
        src = self._external_source(provider, name, kw)
        return self._lookup(
            provider,
            name,
            max_chars=int(kw.get("max_chars") or 0),
            source=src,
            description=str(kw.get("description") or ""),
            mode=mode,
        )

    def local(self, name: str, **kw: Any) -> str:
        return self._lookup(
            "local",
            name,
            max_chars=int(kw.get("max_chars") or 0),
            source=f"context/{name}.md",
            description=str(kw.get("description") or ""),
            mode=str(kw.get("mode") or ""),
        )

    def confluence(self, name: str, **kw: Any) -> str:
        return self._external_lookup("confluence", name, **kw)

    def s3(self, name: str, **kw: Any) -> str:
        return self._external_lookup("s3", name, **kw)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        from abt.context.registry import resolve_context_provider

        pdir = self._providers_dir_from_env()
        if resolve_context_provider(name, providers_dir=pdir) is None:
            raise AttributeError(name)

        def bound(ctx_name: str, **kw: Any) -> str:
            return self._external_lookup(name, ctx_name, **kw)

        return bound

    def _lookup(self, store_kind: str, name: str, max_chars: int, source: str, description: str, mode: str = "") -> str:
        if name not in self._cache:
            raise ValueError(f"Context {name!r} not found in manifest.")
        full_content = self._cache[name]
        if self._for_artifact:
            return self._wrap(
                name,
                content=full_content,
                source=source,
                description=description,
                content_path="",
                note="",
            )

        normalized_mode = mode.strip().lower() if mode else ""
        effective_mode = normalized_mode if normalized_mode in _VALID_CONTEXT_MODES else self._default_mode

        safe = safe_unicode_filename_stem(name.replace("/", "_"))
        file_provider, file_stem = self._file_index.get(name, (store_kind, safe))
        content_path = f"/workspace/context/{file_provider}/{file_stem}.md" if self._has_file_tools else ""

        if effective_mode == "lazy":
            return self._wrap(
                name,
                content=None,
                source=source,
                description=description,
                content_path=content_path,
                note="",
            )

        if effective_mode == "full":
            return self._wrap(
                name,
                content=full_content,
                source=source,
                description=description,
                content_path="",
                note="",
            )

        # auto — existing behaviour
        effective = self._effective_max_chars(max_chars)

        if self._has_file_tools:
            if not effective:
                return self._wrap(
                    name,
                    content=None,
                    source=source,
                    description=description,
                    content_path=content_path,
                    note="",
                )
            inline = full_content[:effective] if len(full_content) > effective else full_content
            return self._wrap(
                name,
                content=inline,
                source=source,
                description=description,
                content_path=content_path,
                note="",
            )

        if not effective:
            return self._wrap(
                name,
                content=full_content,
                source=source,
                description=description,
                content_path="",
                note="",
            )
        truncated = len(full_content) > effective
        inline = full_content[:effective] if truncated else full_content
        return self._wrap(
            name,
            content=inline,
            source=source,
            description=description,
            content_path="",
            note="content truncated" if truncated else "",
        )

    def _wrap(
        self,
        name: str,
        *,
        content: str | None,
        source: str,
        description: str,
        content_path: str,
        note: str,
    ) -> str:
        header = f"--- context: {name} ---"
        meta_lines: list[str] = []
        if source:
            meta_lines.append(f"source: {source}")
        if description:
            meta_lines.append(f"description: {description}")
        if content_path:
            meta_lines.append(f"content_path: {content_path}")
        if note:
            meta_lines.append(f"note: {note}")
        meta = "\n".join(meta_lines)
        footer = "--- end context ---"
        if content:
            return f"{header}\n{meta}\n{content}\n{footer}"
        return f"{header}\n{meta}\n{footer}"


def _env_var_not_allowed_in_prompt(name: str, *args: Any, **kwargs: Any) -> Any:
    """``env_var`` for prompt/context bodies: always fails.

    A rendered body is copied into ``manifest.json``, ``compiled/`` and the docs site, so an
    environment value read here would leak into artifacts meant to be shared.
    """
    raise EnvVarError(
        f"env_var({name!r}) is not allowed in an agent body, prompts/*.md or context/*.md: the rendered "
        "value would be written to target/manifest.json, target/compiled/ and the generated docs. "
        "Keep credentials in profiles.yaml `credentials:` (or a tool/source that reads them at run time), "
        "and use {{ var('NAME') }} with `vars:` (vars.yaml, abt.yaml or --vars) for non-secret settings."
    )


def _execute_globals(checkpoint_execute_ctx: Any | None) -> dict[str, Any]:
    """``execute``/``checkpoint`` Jinja globals — dbt's ``execute``/``is_incremental()``.

    Always defined (never ``StrictUndefined``, unlike ``var``/``context``) so a template that
    doesn't use them never has to know they exist, mirroring dbt: ``execute`` defaults to
    ``False`` and ``checkpoint.is_first_turn()`` defaults to ``True`` when no context was
    resolved for this compile (e.g. ``abt compile`` outside a real run).
    """
    from abt.checkpoint.execute_context import CheckpointNamespace

    if checkpoint_execute_ctx is None:
        return {"execute": False, "checkpoint": CheckpointNamespace(is_first_turn=True)}
    return {"execute": checkpoint_execute_ctx.execute, "checkpoint": checkpoint_execute_ctx.checkpoint}


#: Invisible; breaks up ``{{`` without changing what a reader (or the model) sees.
_ZWSP = "\u200b"


def _break_up_braces(value: str) -> str:
    """Make *value* unable to form ``{{`` with its neighbours, in the text it is rendered into.

    A rendered prompt is later scanned for ``{{ upstream('n') }}``/``{{ source('n') }}`` and those are replaced
    by a predecessor node's output, so a variable holding that text (event text, an invoke ``vars`` entry)
    would read another node's output. Separating every ``{`` from a following ``{``, and a value's own
    edges from the text next to it, also covers a reference split over two variables.
    """
    out = re.sub(r"\{(?=\{)", "{" + _ZWSP, value)
    return _ZWSP * value.startswith("{") + out + _ZWSP * value.endswith("{")


def _prompt_var(var_callable: VarCallable, *, sandbox: bool, guard_upstream_refs: bool) -> Any:
    """``var`` for a prompt render.

    *sandbox*: only a lookup, since the callable object also has ``as_str_dict()``, which would hand every
    merged variable (tokens included) to a template. *guard_upstream_refs*: for a render whose output is
    scanned for ``upstream()``/``source()`` references afterwards, the value cannot start one
    (:func:`_break_up_braces`). Any other render gets the callable unchanged: agent bodies and context files
    are never scanned, so their values stay byte for byte as given.
    """
    if not (sandbox or guard_upstream_refs):
        return var_callable

    def var(name: str, *args: Any, **kwargs: Any) -> str:
        value = var_callable(name, *args, **kwargs)
        return _break_up_braces(value) if guard_upstream_refs else value

    return var


def render_prompt(
    raw_body: str,
    *,
    context_namespace: ContextNamespace | None = None,
    var_callable: VarCallable | None = None,
    checkpoint_execute_ctx: Any | None = None,
    sandbox: bool = False,
    guard_upstream_refs: bool = False,
) -> str:
    """Render *raw_body* with Jinja2 (StrictUndefined). Code spans are masked.

    *sandbox* is for text that did not come from the project's own files: a sandbox where
    ``var()`` is only a lookup. *guard_upstream_refs*: see :func:`_prompt_var`.

    ``source()``/``upstream()`` both always freeze to their own literal call syntax (see
    :class:`abt.sources.callable.WorkflowRefPlaceholderCallable`) — the real substitution
    happens later, once a predecessor workflow node has actually run.
    """
    from abt.sources.callable import WorkflowRefPlaceholderCallable

    masked, tokens = mask_code_spans_flat(raw_body)
    env = _jinja_env_for_masked_prompt(masked, sandbox=sandbox)
    template = env.from_string(masked) if sandbox else env.get_template(_PROMPT_INLINE)
    ctx = context_namespace if context_namespace is not None else StrictUndefined(name="context")
    var: Any
    if var_callable is not None:
        var = _prompt_var(var_callable, sandbox=sandbox, guard_upstream_refs=guard_upstream_refs)
    else:
        var = StrictUndefined(name="var")
    rendered = template.render(
        context=ctx,
        var=var,
        source=WorkflowRefPlaceholderCallable("source"),
        upstream=WorkflowRefPlaceholderCallable("upstream"),
        env_var=_env_var_not_allowed_in_prompt,
        **_execute_globals(checkpoint_execute_ctx),
    )
    return _unmask_flat(rendered, tokens)


def render_prompt_override(raw_body: str, *, var_callable: VarCallable | None) -> str:
    """Render a CLI ``-p``/``--prompt`` literal override through the same Jinja
    workflow a compiled prompt body goes through, instead of shipping it to the
    model as raw text.

    ``var()`` resolves to a real value (or raises, same as a compiled prompt with
    a missing required var). ``context()`` is always left undefined: an override
    isn't tied to any agent's declared ``context:`` block.

    The text comes from the caller (a CLI argument, an SDK call, a chat line, possibly forwarded user
    content), not from the project, so it renders in a sandbox.
    """
    return render_prompt(raw_body, var_callable=var_callable, sandbox=True, guard_upstream_refs=True)


def render_prompt_context_only(
    raw_body: str,
    *,
    context_namespace: ContextNamespace,
    var_callable: VarCallable | None = None,
    checkpoint_execute_ctx: Any | None = None,
    guard_upstream_refs: bool = False,
) -> str:
    """Render with ``context`` and optional ``var``; ``agent`` is undefined (StrictUndefined).

    *guard_upstream_refs*: see :func:`_prompt_var`; set it for ``prompts/*.md``, whose output is scanned
    for ``upstream()`` references at dispatch.
    """
    from abt.sources.callable import WorkflowRefPlaceholderCallable

    masked, tokens = mask_code_spans_flat(raw_body)
    env = _jinja_env_for_masked_prompt(masked)
    template = env.get_template(_PROMPT_INLINE)
    var: Any
    if var_callable is not None:
        var = _prompt_var(var_callable, sandbox=False, guard_upstream_refs=guard_upstream_refs)
    else:
        var = StrictUndefined(name="var")
    rendered = template.render(
        context=context_namespace,
        var=var,
        source=WorkflowRefPlaceholderCallable("source"),
        upstream=WorkflowRefPlaceholderCallable("upstream"),
        env_var=_env_var_not_allowed_in_prompt,
        **_execute_globals(checkpoint_execute_ctx),
    )
    return _unmask_flat(rendered, tokens)
