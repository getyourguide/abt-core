"""Plugin discovery and registry (no abt.* imports).

Canonical home for :class:`PluginRegistry`, :class:`TwoLayerRegistry`, and
discovery helpers.
"""

from __future__ import annotations

import functools
import importlib.metadata
import importlib.util
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from cachetools import LRUCache

# stdlib logger, not ``abt.log``: abt.contracts is the import floor and loads no other abt module.
logger = logging.getLogger(__name__)

U = TypeVar("U")


def _strip_key(s: str) -> str:
    return str(s or "").strip()


# ── entry-point snapshot (cached once per process) ───────────────────────────


@functools.lru_cache(maxsize=1)
def entrypoints_snapshot() -> dict[str, list[importlib.metadata.EntryPoint]]:
    """Cache ``importlib.metadata.entry_points()`` once per process.

    Returns a dict mapping group name to list of entry points. Calling this
    repeatedly avoids re-scanning installed packages on every registry resolve.
    """
    all_eps = importlib.metadata.entry_points()
    out: dict[str, list[importlib.metadata.EntryPoint]] = {}
    for ep in all_eps:
        out.setdefault(ep.group, []).append(ep)
    return out


# ── discovery functions ──────────────────────────────────────────────────────


def discover_entrypoint_plugins(
    group: str,
    *,
    accept: Callable[[Any], bool],
    validate: Callable[[Any, str], None] | None = None,
    on_duplicate: Callable[[str, Any, Any], None] | None = None,
) -> dict[str, Any]:
    """Load setuptools entry points in *group*; keep objects where *accept(obj)* is true.

    Uses :func:`entrypoints_snapshot` so the underlying ``importlib.metadata``
    scan is performed at most once per process regardless of how many groups are
    resolved during a single compile / run.

    *validate*, if given, is called as ``validate(obj, name)`` right after *accept*
    passes — raise to reject a candidate with a rich, descriptive error. A raise is
    caught and logged the same way a failed ``ep.load()`` is (one malformed entry
    point must not block resolution of every other, unrelated entry in the same
    group). *on_duplicate*, if given, is called as ``on_duplicate(name, existing,
    new)`` when two entry points in this group claim the same name — this is
    allowed to propagate: it's a genuine, unresolvable packaging conflict the
    operator must fix, not a one-off bad plugin to skip past.
    """
    out: dict[str, Any] = {}
    try:
        eps = entrypoints_snapshot().get(group, [])
    except Exception:
        logger.warning("Failed to load entry point group %r", group)
        return out
    for ep in eps:
        try:
            obj = ep.load()
        except Exception as exc:
            logger.warning("Failed to load %s entry point %r: %s", group, ep.name, exc)
            continue
        if not accept(obj):
            continue
        name = str(ep.name).strip()
        if validate is not None:
            try:
                validate(obj, name)
            except Exception as exc:
                logger.warning("Rejected %s entry point %r: %s", group, ep.name, exc)
                continue
        if on_duplicate is not None and name in out:
            on_duplicate(name, out[name], obj)
        out[name] = obj
    return out


def _load_module_from_path(
    module_path: Path,
    *,
    module_prefix: str = "_abt_plugin",
    module_kind: str = "plugin",
) -> Any:
    """Load a Python module from a filesystem path (inlined from infra.module_loader)."""
    spec = importlib.util.spec_from_file_location(f"{module_prefix}_{module_path.stem}", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to create import spec for {module_path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ImportError as exc:
        raise RuntimeError(
            f"Failed to import {module_kind} module '{module_path}'. "
            "Check the module imports and optional extras. "
            f"Original error: {exc}"
        ) from exc
    except Exception as exc:
        raise RuntimeError(
            f"Failed while loading {module_kind} module "
            f"'{module_path}'.\n"
            "Inspect the module for runtime/import-time errors.\n"
            f"Original error: {exc}"
        ) from exc
    return module


def discover_project_plugins(
    providers_dir: Path | None,
    *,
    attr_mark: str,
    module_prefix: str,
    module_kind: str,
    accept: Callable[[Any, str], bool],
    validate: Callable[[Any, str], None] | None = None,
    on_duplicate: Callable[[str, Any, Any], None] | None = None,
) -> dict[str, Any]:
    """Scan ``providers_dir/*.py`` for callables/objects marked with *attr_mark* (string type name).

    See :func:`discover_entrypoint_plugins` for *validate*/*on_duplicate* semantics.
    """
    if providers_dir is None or not providers_dir.is_dir():
        return {}
    out: dict[str, Any] = {}
    for file_path in sorted(providers_dir.glob("*.py")):
        if file_path.name.startswith("_"):
            continue
        module = _load_module_from_path(file_path, module_prefix=module_prefix, module_kind=module_kind)
        for attr in vars(module).values():
            typ = getattr(attr, attr_mark, None)
            if not (isinstance(typ, str) and typ.strip() and accept(attr, typ.strip())):
                continue
            name = typ.strip()
            if validate is not None:
                try:
                    validate(attr, name)
                except Exception as exc:
                    logger.warning("Rejected %s %r in %s: %s", module_kind, name, file_path, exc)
                    continue
            if on_duplicate is not None and name in out:
                on_duplicate(name, out[name], attr)
            out[name] = attr
    return out


def resolve_first_match(type_name: str, *layers: dict[str, Any]) -> Any | None:
    """Return the value for *type_name* from the first *layers* dict that contains it."""
    key = str(type_name or "").strip()
    if not key:
        return None
    for layer in layers:
        if key in layer:
            return layer[key]
    return None


def _normalize_dict_keys(d: dict[str, U], *, normalize_key: Callable[[str], str]) -> dict[str, U]:
    out: dict[str, U] = {}
    for k, v in d.items():
        nk = normalize_key(str(k))
        if nk:
            out[nk] = v
    return out


# ── project-layer cache ────────────────────────────────────────────────────

_PROJECT_LAYER_CACHE_MAXSIZE = 32
_project_layer_cache: LRUCache[tuple[str, str, str, str], dict[str, Any]] = LRUCache(
    maxsize=_PROJECT_LAYER_CACHE_MAXSIZE
)


def _dir_content_fingerprint(providers_dir: Path | None) -> str:
    """Fingerprint of all non-private *.py files (name+mtime+size). Empty string if missing."""
    if providers_dir is None or not providers_dir.is_dir():
        return ""
    try:
        entries = []
        for f in sorted(providers_dir.glob("*.py")):
            if f.name.startswith("_"):
                continue
            st = f.stat()
            entries.append((f.name, st.st_mtime_ns, st.st_size))
        return repr(entries)
    except OSError:
        return ""


# ── registries ───────────────────────────────────────────────────────────────


class DuplicateProviderError(Exception):
    """Raised when two providers in the same discovery layer claim the same key."""

    def __init__(self, key: str, sources: list[str]) -> None:
        self.key = key
        self.sources = sources
        super().__init__(f"Duplicate provider {key!r} registered by: " + ", ".join(sources))


@dataclass(frozen=True)
class PluginRegistry[T]:
    """Typed registry: project ``providers/*.py`` -> builtins -> setuptools entry points.

    Precedence matches :func:`resolve_first_match` (first layer wins). *validate* and
    *on_duplicate* default to ``None``, preserving today's silent-accept/silent-override
    behavior for every existing consumer — they're opt-in for registries (e.g. external
    approvals) that need rich validation errors or a hard failure on name collisions
    instead of quiet last-loaded-wins. A *validate* rejection is scoped to the one
    rejected candidate (logged and skipped, same as a failed entry-point load) — it
    never blocks resolving other, unrelated names discovered in the same call.
    """

    entry_point_group: str
    attr_mark: str
    module_prefix: str
    module_kind: str
    entrypoint_accept: Callable[[Any], bool]
    project_accept: Callable[[Any, str], bool]
    load_builtins: Callable[[], dict[str, T]] = lambda: {}
    normalize_key: Callable[[str], str] = _strip_key
    validate: Callable[[T, str], None] | None = None
    on_duplicate: Callable[[str, T, T], None] | None = None

    def _project_layer(self, providers_dir: Path | None) -> dict[str, T]:
        dir_str = str(providers_dir) if providers_dir else ""
        fp = _dir_content_fingerprint(providers_dir)
        cache_key = (self.entry_point_group, self.attr_mark, dir_str, fp)
        cached = _project_layer_cache.get(cache_key)
        if cached is not None:
            return cached
        raw = discover_project_plugins(
            providers_dir,
            attr_mark=self.attr_mark,
            module_prefix=self.module_prefix,
            module_kind=self.module_kind,
            accept=self.project_accept,
            validate=self.validate,
            on_duplicate=self.on_duplicate,
        )
        result = _normalize_dict_keys(raw, normalize_key=self.normalize_key)
        _project_layer_cache[cache_key] = result
        return result

    def _entrypoint_layer(self) -> dict[str, T]:
        raw = discover_entrypoint_plugins(
            self.entry_point_group,
            accept=self.entrypoint_accept,
            validate=self.validate,
            on_duplicate=self.on_duplicate,
        )
        return _normalize_dict_keys(raw, normalize_key=self.normalize_key)

    def resolve(
        self,
        type_name: str,
        *,
        providers_dir: Path | None = None,
        package_provider_dirs: Sequence[Path] | None = None,
    ) -> T | None:
        key = self.normalize_key(str(type_name or ""))
        if not key:
            return None
        layers: list[dict[str, T]] = [self._project_layer(providers_dir)]
        for pd in package_provider_dirs or ():
            layers.append(self._project_layer(pd))
        layers.append(_normalize_dict_keys(self.load_builtins(), normalize_key=self.normalize_key))
        layers.append(self._entrypoint_layer())
        return resolve_first_match(key, *layers)

    def list_available(
        self,
        *,
        providers_dir: Path | None = None,
        package_provider_dirs: Sequence[Path] | None = None,
    ) -> dict[str, T]:
        """All names with effective bindings (project overrides builtins overrides entry points)."""
        out: dict[str, T] = {}
        layers: list[dict[str, T]] = [self._project_layer(providers_dir)]
        for pd in package_provider_dirs or ():
            layers.append(self._project_layer(pd))
        layers.append(_normalize_dict_keys(self.load_builtins(), normalize_key=self.normalize_key))
        layers.append(self._entrypoint_layer())
        for layer in layers:
            for k, v in layer.items():
                out.setdefault(k, v)
        return out

    def all_names(
        self,
        *,
        providers_dir: Path | None = None,
        package_provider_dirs: Sequence[Path] | None = None,
    ) -> frozenset[str]:
        """Union of type names from every layer (for doctor / diagnostics)."""
        layers: list[dict[str, T]] = [self._project_layer(providers_dir)]
        for pd in package_provider_dirs or ():
            layers.append(self._project_layer(pd))
        layers.append(_normalize_dict_keys(self.load_builtins(), normalize_key=self.normalize_key))
        layers.append(self._entrypoint_layer())
        names: set[str] = set()
        for layer in layers:
            names |= frozenset(layer)
        return frozenset(names)


@dataclass(frozen=True)
class TwoLayerRegistry[T]:
    """Resolve from *load_primary* first, then *load_secondary* (no project scan)."""

    load_primary: Callable[[], dict[str, T]]
    load_secondary: Callable[[], dict[str, T]]
    normalize_key: Callable[[str], str] = _strip_key

    def resolve(self, type_name: str) -> T | None:
        key = self.normalize_key(str(type_name or ""))
        if not key:
            return None
        primary = _normalize_dict_keys(self.load_primary(), normalize_key=self.normalize_key)
        secondary = _normalize_dict_keys(self.load_secondary(), normalize_key=self.normalize_key)
        return resolve_first_match(key, primary, secondary)

    def all_names(self) -> frozenset[str]:
        a = _normalize_dict_keys(self.load_primary(), normalize_key=self.normalize_key)
        b = _normalize_dict_keys(self.load_secondary(), normalize_key=self.normalize_key)
        return frozenset(a) | frozenset(b)


__all__ = [
    "DuplicateProviderError",
    "PluginRegistry",
    "TwoLayerRegistry",
    "discover_entrypoint_plugins",
    "discover_project_plugins",
    "entrypoints_snapshot",
    "resolve_first_match",
]
