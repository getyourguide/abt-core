"""Checkpoint backend registry: built-ins + entry-point discovery."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from abt.checkpoint.protocols import CheckpointerProvider
from abt.checkpoint.spec import CheckpointSpec
from abt.contracts.registry import PluginRegistry

_CHECKPOINT_BACKEND_ATTR = "__abt_checkpoint_backend_name__"
_ENTRYPOINT_GROUP = "abt.checkpoint_backends"


def checkpoint_backend(name: str):
    """Decorator / registration hook for third-party checkpoint backends.

    Usage (third-party package, or a project-local ``providers/*.py`` file)::

        from abt.checkpoint import checkpoint_backend

        @checkpoint_backend("postgres")
        class PostgresBackend:

            @asynccontextmanager
            async def build(self, *, spec_config, workspace_dir):
                async with AsyncPostgresSaver.from_conn_string(spec_config["dsn"]) as s:
                    yield s

            def extra_configurable(self, spec_config):
                return {}

    If given a class, the decorator instantiates it (no-arg constructor) and stamps the
    resulting *instance* with the backend name, then rebinds the decorated name to that
    instance. This makes the object resolvable both as an entry-point target (setuptools
    entry points resolve to whatever object ends up bound at that module attribute) and via
    project-local ``providers/*.py`` directory scanning (which inspects module attributes
    directly, not classes it has to instantiate itself).
    """

    def _decorate(obj: Any) -> Any:
        instance_or_cls = obj() if isinstance(obj, type) else obj
        setattr(instance_or_cls, _CHECKPOINT_BACKEND_ATTR, str(name).strip())
        return instance_or_cls

    return _decorate


def wrap_checkpointer(
    name: str,
    make_saver: Any,
    *,
    extra_configurable: Any = None,
) -> CheckpointerProvider:
    """Register an existing async-context-manager checkpointer factory (e.g. a
    LangGraph ``AsyncXSaver.from_conn_string(...)``) as an abt checkpoint backend,
    with no hand-written wrapper class.

    Usage (module-level assignment required — this is what a project-local
    ``providers/*.py`` file or entry point discovers)::

        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from abt.checkpoint import wrap_checkpointer

        postgres_backend = wrap_checkpointer(
            "postgres",
            lambda spec_config: AsyncPostgresSaver.from_conn_string(spec_config["dsn"]),
        )

    *make_saver* takes ``spec_config`` and returns an async context manager
    yielding the checkpoint saver (exactly what ``AsyncXSaver.from_conn_string(...)``
    already returns — no wrapping needed on the caller's side). *extra_configurable*,
    if given, takes ``spec_config`` and returns the ``configurable`` dict extras
    (defaults to none).
    """
    build_extra_configurable = extra_configurable

    class _WrappedBackend:
        @asynccontextmanager
        async def build(self, *, spec_config: dict[str, Any], workspace_dir: Path | None):
            async with make_saver(spec_config) as saver:
                yield saver

        def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
            return build_extra_configurable(spec_config) if build_extra_configurable is not None else {}

    return checkpoint_backend(name)(_WrappedBackend)


def _is_backend_like(obj: Any) -> bool:
    # Must be an instance, not a bare class: discovery does not auto-instantiate entry-point or project
    # classes (only the checkpoint_backend decorator does, for decorated backends). An
    # undecorated class registered directly as an entry point would
    # structurally pass a bound-method-shaped check (unbound methods are
    # still callable) but fail at call time with a missing `self`.
    return (
        not isinstance(obj, type)
        and hasattr(obj, "build")
        and callable(obj.build)
        and hasattr(obj, "extra_configurable")
        and callable(obj.extra_configurable)
    )


def _load_builtins() -> dict[str, CheckpointerProvider]:
    """Lazily import and return the built-in backends.

    sqlite, bedrock_agentcore, and dynamodb are always registered here —
    their optional dependencies (``langgraph-checkpoint-sqlite`` for
    ``sqlite``; ``langgraph-checkpoint-aws`` for both ``bedrock_agentcore``
    and ``dynamodb``) are imported lazily *inside* ``build()``, so module-
    level import always succeeds.  The helpful
    ``RuntimeError("install abt-core[checkpoint-X]")`` is raised at the
    point the backend is actually used, not at registry load time.
    """
    from .backends.bedrock_agentcore import bedrock_backend
    from .backends.dynamodb import dynamodb_backend
    from .backends.memory import memory_backend
    from .backends.sqlite import sqlite_backend

    return {
        "memory": memory_backend,
        "sqlite": sqlite_backend,
        "bedrock_agentcore": bedrock_backend,
        "dynamodb": dynamodb_backend,
    }


_CHECKPOINT_REGISTRY = PluginRegistry[CheckpointerProvider](
    entry_point_group=_ENTRYPOINT_GROUP,
    attr_mark=_CHECKPOINT_BACKEND_ATTR,
    module_prefix="_abt_checkpoint",
    module_kind="checkpoint backend",
    entrypoint_accept=_is_backend_like,
    project_accept=lambda attr, _typ: _is_backend_like(attr),
    load_builtins=_load_builtins,
)


def get_backend(name: str, *, providers_dir: Path | None = None) -> CheckpointerProvider:
    """Return the backend instance for *name*.

    Resolution order: project-local ``providers/*.py`` (``@checkpoint_backend``) -> built-ins
    (memory, sqlite, bedrock_agentcore, dynamodb) -> entry points (``abt.checkpoint_backends``).

    *providers_dir* defaults to the active project's ``providers/`` directory
    (:func:`abt.runtime.base.get_providers_dir`) when the caller doesn't supply one.
    """
    if providers_dir is None:
        from abt.runtime.base import get_providers_dir

        providers_dir = get_providers_dir()

    key = str(name or "").strip()
    backend = _CHECKPOINT_REGISTRY.resolve(key, providers_dir=providers_dir)
    if backend is not None:
        return backend

    available = sorted(_CHECKPOINT_REGISTRY.all_names(providers_dir=providers_dir))
    raise ValueError(
        f"Unknown checkpoint backend {key!r}. Available: {available}. "
        "Install the extra or register a backend via the 'abt.checkpoint_backends' entry point."
    )


def _contract_allowlist(workspace_dir: Path | None) -> list[tuple[str, ...]]:
    """Return msgpack allowlist entries for contract modules under workspace_dir/contracts/."""
    if workspace_dir is None:
        return []
    contracts_dir = workspace_dir / "contracts"
    if not contracts_dir.is_dir():
        return []
    # Matches contract_resolver.py:73
    return [
        (f"_abt_contracts_{'.'.join(f.relative_to(contracts_dir).with_suffix('').parts).replace('.', '_')}",)
        for f in sorted(contracts_dir.rglob("*.py"))
    ]


@asynccontextmanager
async def resolve_checkpointer(spec: CheckpointSpec, *, workspace_dir: Path | None):
    """Async context manager yielding a ``BaseCheckpointSaver`` for *spec*.

    Usage::

        async with resolve_checkpointer(spec, workspace_dir=ws) as saver:
            agent = create_agent_from_config(cfg, checkpointer=saver)
            ...
    """
    backend = get_backend(spec.backend)
    async with backend.build(spec_config=spec.config, workspace_dir=workspace_dir) as saver:
        allowlist = _contract_allowlist(workspace_dir)
        if allowlist and hasattr(saver, "with_allowlist"):
            saver = saver.with_allowlist(allowlist)
        yield saver


__all__ = [
    "checkpoint_backend",
    "get_backend",
    "resolve_checkpointer",
]
