"""Middleware registry — single choke point for built-in, entry-point, and project-local middleware."""

from __future__ import annotations

import heapq
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from abt.contracts.registry import PluginRegistry

_MIDDLEWARE_ATTR = "__abt_middleware_name__"
_CONFIG_MODEL_ATTR = "__abt_middleware_config_model__"
_ENTRYPOINT_GROUP = "abt.middleware"

#: A builtin/entry-point factory function ``(config, ctx) -> list[AgentMiddleware]``,
#: or a project-local middleware class ``Cls(config, ctx) -> AgentMiddleware`` instance
#: (build_middleware_stack branches on ``isinstance(factory, type)`` to call it correctly).
MiddlewareFactory = Callable[[dict[str, Any], "FactoryContext"], list[Any]] | type[Any]


@dataclass(frozen=True)
class FactoryContext:
    """Runtime dependencies passed to middleware factories (not user-facing config)."""

    #: The agent this middleware instance is built for (the supervisor's general-purpose subagent
    #: gets its own, ``<supervisor>/general-purpose``).
    agent_name: str | None = None
    model_id: str | None = None
    #: The active profile's default model: what ``model_id=None`` resolves to, for comparing a helper's
    #: explicit model id against the agent's own when the agent sets none.
    default_model_id: str | None = None
    model_kwargs: dict[str, Any] | None = None
    output_schema: type | None = None
    synthesis_model: dict[str, Any] | None = None
    get_model: Callable[..., Any] | None = None
    run_results_dir: Path | None = None
    workspace_routes: list[Any] | None = None
    #: Per-run context snapshot mounted at ``/workspace/context/`` (see ``snapshot_context_for_run``).
    context_root: Path | None = None
    #: Skill discovery allowlist, so middleware-built backends filter skills like the agent's own.
    skill_allowmap: dict[str, frozenset[str]] | None = None
    tool_names: frozenset[str] | None = None
    #: Bound tools with a ``tool_call_limit`` entry. ``code_interpreter`` keeps them off ``tools.*``:
    #: those calls skip ``ToolNode``, so the limit would never count them.
    limited_tool_names: frozenset[str] | None = None
    #: Bound tools that require a human confirmation. ``code_interpreter`` keeps them off ``tools.*``:
    #: those calls skip the approval gate, so one approved ``eval`` could run them unattended.
    gated_tool_names: frozenset[str] | None = None
    #: The instance is for the supervisor's general-purpose subagent, which runs inside its parent's run:
    #: state the parent keeps for itself (the token credits of its own ``task`` calls) is not the subagent's.
    subagent: bool = False


def _is_middleware_like(obj: Any) -> bool:
    # Every legitimate middleware factory is callable: builtins/entry-points are
    # plain functions, project-local middleware are classes (classes are callable —
    # calling one instantiates it). An `__abt_middleware_name__`-marked but
    # non-callable object would be accepted here and crash later in
    # build_middleware_stack, so callability alone is both necessary and sufficient.
    return callable(obj)


def _load_builtin_middlewares() -> dict[str, MiddlewareFactory]:
    from abt.middleware import builtins as builtins_module

    return {
        getattr(obj, _MIDDLEWARE_ATTR): obj for obj in vars(builtins_module).values() if hasattr(obj, _MIDDLEWARE_ATTR)
    }


_MIDDLEWARE_REGISTRY = PluginRegistry[MiddlewareFactory](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_MIDDLEWARE_ATTR,
    module_prefix="_abt_middleware",
    module_kind="middleware",
    entrypoint_accept=_is_middleware_like,
    project_accept=lambda attr, _typ: _is_middleware_like(attr),
    load_builtins=_load_builtin_middlewares,
)


def parse_middleware_config(name: str, raw: Any, factory: Any) -> Any:
    """Validate one declaration's config — the single parser shared by ``abt compile`` and runtime.

    ``enabled`` is a cascade directive (consumed by ``merge_middleware_layers``), never config.
    A factory declaring ``config_model`` (a pydantic model, ``extra="forbid"``) gets the validated
    model instance; one declaring only ``valid_keys`` gets the dict, after an unknown-key check.
    Raises ``ValueError`` naming the middleware and every offending key.
    """
    if raw is not None and not isinstance(raw, dict):
        raise ValueError(f"middleware '{name}' config must be a mapping, got {type(raw).__name__}")
    config = dict(raw or {})
    config.pop("enabled", None)
    model = getattr(factory, _CONFIG_MODEL_ATTR, None)
    if model is not None:
        from pydantic import ValidationError

        try:
            return model.model_validate(config)
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in err['loc']) or '<config>'}: {err['msg']}" for err in exc.errors()
            )
            raise ValueError(f"middleware '{name}' has invalid config: {problems}") from exc
    valid_keys = getattr(factory, "__abt_middleware_valid_keys__", None)
    if valid_keys is not None and (unknown := set(config) - valid_keys):
        raise ValueError(
            f"middleware '{name}' has unknown config key(s): {', '.join(sorted(unknown))}. "
            f"Valid: {', '.join(sorted(valid_keys)) or '(none)'}"
        )
    return config


def _has_jinja(value: Any) -> bool:
    if isinstance(value, str):
        return "{{" in value
    if isinstance(value, dict):
        return any(_has_jinja(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_jinja(v) for v in value)
    return False


def check_middleware_config(name: str, raw: Any, *, providers_dir: Path | None = None) -> None:
    """Compile-time check of one declaration's config (raises ``ValueError``).

    Same parser as the runtime (:func:`parse_middleware_config`). Values still carrying Jinja
    (``{{ var(...) }}``, rendered only at run time) can't be type-checked yet, so a config
    containing any is checked for unknown keys only.
    """
    factory = get_middleware_factory(name, providers_dir=providers_dir)
    if not _has_jinja(raw):
        parse_middleware_config(name, raw, factory)
        return
    valid_keys = getattr(factory, "__abt_middleware_valid_keys__", None)
    model = getattr(factory, _CONFIG_MODEL_ATTR, None)
    if valid_keys is None or (model is not None and model.model_config.get("extra") != "forbid"):
        return
    unknown = set(raw or {}) - valid_keys - {"enabled"}
    if unknown:
        raise ValueError(
            f"middleware '{name}' has unknown config key(s): {', '.join(sorted(unknown))}. "
            f"Valid: {', '.join(sorted(valid_keys)) or '(none)'}"
        )


def resolve_middleware(name: str, *, providers_dir: Path | None = None) -> MiddlewareFactory | None:
    return _MIDDLEWARE_REGISTRY.resolve(name, providers_dir=providers_dir)


def get_middleware_factory(name: str, *, providers_dir: Path | None = None) -> MiddlewareFactory:
    factory = resolve_middleware(name, providers_dir=providers_dir)
    if factory is None:
        available = sorted(all_middleware_names(providers_dir=providers_dir))
        raise KeyError(
            f"Unknown middleware '{name}'. Available: {', '.join(available) or '(none)'}. "
            f"If this is a third-party middleware, ensure its package is installed."
        )
    return factory


def all_middleware_names(*, providers_dir: Path | None = None) -> frozenset[str]:
    return _MIDDLEWARE_REGISTRY.all_names(providers_dir=providers_dir)


def _ordering_successors(names: list[str], resolve: Callable[[str], Any | None]) -> list[set[int]]:
    """``successors[i]`` = positions that must come after position *i*, from every declared constraint."""
    indices: dict[str, list[int]] = {}
    for i, name in enumerate(names):
        indices.setdefault(name, []).append(i)
    successors: list[set[int]] = [set() for _ in names]
    for i, name in enumerate(names):
        obj = resolve(name)
        if obj is None:
            continue
        for later in getattr(obj, "__abt_middleware_must_precede__", []):
            successors[i].update(indices.get(later, ()))
        for earlier in getattr(obj, "__abt_middleware_must_follow__", []):
            for j in indices.get(earlier, ()):
                successors[j].add(i)
    return successors


def order_middleware(
    entries: list[dict[str, Any]],
    *,
    providers_dir: Path | None = None,
    resolve: Callable[[str], Any | None] | None = None,
) -> list[dict[str, Any]]:
    """Return *entries* (single-key ``{name: config}`` dicts) ordered to satisfy every
    ``must_precede``/``must_follow`` constraint.

    Declaration order breaks ties, so middleware with no constraint between them keep the order
    the user wrote — it still matters for those (e.g. an ``advisor`` that should see compacted
    context). Raises ``ValueError`` when constraints contradict each other, which only
    project-local or third-party middleware can cause.
    """
    names = [next(iter(e)) for e in entries]
    successors = _ordering_successors(
        names, resolve or (lambda name: resolve_middleware(name, providers_dir=providers_dir))
    )
    waiting_on = [0] * len(entries)
    for targets in successors:
        for t in targets:
            waiting_on[t] += 1
    ready = [i for i, count in enumerate(waiting_on) if count == 0]
    heapq.heapify(ready)
    ordered: list[int] = []
    while ready:
        i = heapq.heappop(ready)
        ordered.append(i)
        for t in successors[i]:
            waiting_on[t] -= 1
            if waiting_on[t] == 0:
                heapq.heappush(ready, t)
    if len(ordered) != len(entries):
        placed = set(ordered)
        stuck = sorted({names[i] for i in range(len(entries)) if i not in placed})
        raise ValueError(f"middleware ordering conflict: constraints cannot all be satisfied among {', '.join(stuck)}")
    return [entries[i] for i in ordered]


def _middleware_source(name: str, *, providers_dir: Path | None = None) -> str:
    # Reuse PluginRegistry's own fingerprint-cached project layer instead of calling
    # discover_project_plugins() directly — describe_middleware() runs once per
    # middleware during docs generation, and a raw call here would re-exec every
    # project middleware module on every single one of those calls.
    project_layer = _MIDDLEWARE_REGISTRY._project_layer(providers_dir)
    if name in project_layer:
        return "project"
    if name in _load_builtin_middlewares():
        return "builtin"
    return "entrypoint"


def describe_middleware(name: str, *, providers_dir: Path | None = None) -> dict[str, Any]:
    """Docs-only catalog entry: name, source, valid config keys, ordering constraints."""
    obj = get_middleware_factory(name, providers_dir=providers_dir)
    return {
        "name": name,
        "source": _middleware_source(name, providers_dir=providers_dir),
        "config_keys": sorted(getattr(obj, "__abt_middleware_valid_keys__", None) or []),
        "ordering": {
            "must_precede": getattr(obj, "__abt_middleware_must_precede__", []),
            "must_follow": getattr(obj, "__abt_middleware_must_follow__", []),
        },
    }
