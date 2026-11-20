"""Approval store provider registry and factory choke point."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from abt.infra.approvals.store.memory_store import InMemoryApprovalStore
from abt.infra.approvals.store.protocols import ApprovalStore, ApprovalStoreProvider
from abt.infra.approvals.store.sqlite_store import SqliteApprovalStore


class SqliteApprovalStoreProvider:
    """Default provider — persists approvals to a SQLite file.

    Config keys:
        ``path``   — explicit file path (absolute or relative to project root);
                     defaults to ``<project>/target/approvals/approvals.sqlite``.
    """

    @staticmethod
    def build(project_root: Path, config: dict[str, Any]) -> ApprovalStore:
        raw_path = config.get("path")
        if raw_path:
            path = Path(raw_path)
            if not path.is_absolute():
                path = project_root / path
        else:
            path = project_root / "target" / "approvals" / "approvals.sqlite"
        return SqliteApprovalStore(path)


class InMemoryApprovalStoreProvider:
    """Ephemeral provider — suitable for dev loops and notebooks (lost on exit)."""

    @staticmethod
    def build(project_root: Path, config: dict[str, Any]) -> ApprovalStore:
        return InMemoryApprovalStore()


#: Registry of store providers keyed by backend name.  Plugins (e.g. Postgres,
#: DynamoDB, Bedrock Memory) mutate this dict via
#: :func:`register_approval_store_provider`.
APPROVAL_STORE_PROVIDERS: dict[str, type[ApprovalStoreProvider]] = {
    "sqlite": SqliteApprovalStoreProvider,
    "memory": InMemoryApprovalStoreProvider,
}


def register_approval_store_provider(name: str, provider: type[ApprovalStoreProvider]) -> None:
    """Register a third-party :class:`ApprovalStoreProvider` under *name*.

    Call this at import time from your plugin so
    ``approvals.store.backend: <name>`` in ``abt.yaml`` resolves to your
    implementation.  Re-registering an existing name raises ``ValueError``.
    """
    if name in APPROVAL_STORE_PROVIDERS:
        raise ValueError(f"Approval-store provider {name!r} is already registered; choose a unique backend name.")
    APPROVAL_STORE_PROVIDERS[name] = provider


def store_spec_from_approvals(approvals: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Return ``(backend, config)`` from an ``approvals:`` mapping's ``store`` block.

    Callers pass the compiled ``manifest.project_config.approvals``; ``("sqlite", {})``
    when no store is configured.
    """
    store_raw = (approvals or {}).get("store")
    if store_raw is None:
        return "sqlite", {}
    if not isinstance(store_raw, dict):
        raise ValueError(f"abt.yaml 'approvals.store' must be a mapping, got {type(store_raw).__name__}.")
    backend_raw = store_raw.get("backend", "sqlite")
    if not isinstance(backend_raw, str):
        raise ValueError(
            "abt.yaml 'approvals.store.backend' must be a string "
            f"(registered provider name), got {type(backend_raw).__name__} "
            f"({backend_raw!r})."
        )
    config_raw = store_raw.get("config", {})
    if not isinstance(config_raw, dict):
        raise ValueError(
            f"abt.yaml 'approvals.store.config' must be a mapping, got {type(config_raw).__name__} ({config_raw!r})."
        )
    return backend_raw, config_raw


def _read_store_spec(project_root: Path) -> tuple[str, dict[str, Any]]:
    """``(backend, config)`` read straight from ``abt.yaml`` — for manifest-less tooling
    (``abt approvals`` CLI). Run paths use :func:`store_spec_from_approvals` on the manifest.
    """
    from abt.infra.yaml.yaml_helpers import safe_load_unique_keys

    abt_yaml = project_root / "abt.yaml"
    if not abt_yaml.exists():
        return "sqlite", {}
    raw = safe_load_unique_keys(abt_yaml.read_text(encoding="utf-8")) or {}
    approvals = raw.get("approvals") if isinstance(raw, dict) else None
    return store_spec_from_approvals(approvals if isinstance(approvals, dict) else None)


def get_approval_store(
    project_root: str | Path,
    *,
    backend: str | None = None,
    config: dict[str, Any] | None = None,
) -> ApprovalStore:
    """Return the configured :class:`ApprovalStore` for *project_root*.

    Resolution order:
        1. Explicit ``backend`` / ``config`` keyword overrides (tests / SDK).
        2. ``approvals.store.{backend,config}`` from ``abt.yaml``.
        3. Default (``sqlite`` backend, SQLite at
           ``target/approvals/approvals.sqlite``).

    Raises:
        KeyError: ``backend`` does not match any registered provider.
    """
    root = Path(project_root).resolve()
    if backend is None and config is None:
        backend, config = _read_store_spec(root)
    else:
        backend = backend or "sqlite"
        config = config or {}
    _lazy_load_optional_provider(backend)
    try:
        provider_cls = APPROVAL_STORE_PROVIDERS[backend]
    except KeyError as exc:
        known = sorted(APPROVAL_STORE_PROVIDERS)
        raise KeyError(
            f"Unknown approval store backend {backend!r}; registered providers: "
            f"{known}. Register your backend via "
            f"register_approval_store_provider()."
        ) from exc
    return provider_cls.build(root, config)


#: Well-known backend names that live in an optional module.  Importing the
#: module self-registers the provider (see ``dynamodb_store._self_register``).
#: Keeps ``abt-core`` backend-agnostic while still giving users the "just set
#: ``backend: dynamodb`` in abt.yaml" ergonomics.
_OPTIONAL_PROVIDER_MODULES: dict[str, str] = {
    "dynamodb": "abt.infra.approvals.dynamodb_store",
}


def _lazy_load_optional_provider(backend: str) -> None:
    """Import the module that self-registers *backend* (if any).

    A ``ModuleNotFoundError`` means the optional extra that ships the provider
    is not installed — surface it as a :class:`RuntimeError` pointing at the
    right extra rather than the bare ``KeyError`` the registry would otherwise
    raise.  Other import errors (e.g. broken plugin) bubble up verbatim.
    """
    if backend in APPROVAL_STORE_PROVIDERS:
        return
    module_name = _OPTIONAL_PROVIDER_MODULES.get(backend)
    if module_name is None:
        return
    try:
        import importlib

        importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        # Only rewrite when the provider module itself is missing (extra not installed).
        # Transitive import failures inside an installed provider must bubble verbatim.
        if exc.name != module_name:
            raise
        raise RuntimeError(
            f"Approval store backend {backend!r} requires the 'approvals-{backend}' extra. "
            f"Install it with: uv pip install 'abt-core[approvals-{backend}] @ git+https://github.com/getyourguide/abt-core.git'"
        ) from exc
