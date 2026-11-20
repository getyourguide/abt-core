"""Compile-time walk of ``paths.handlers`` → :class:`HandlerRegistry`.

Mirrors the tool / agent discovery pattern from
:func:`abt.artifacts.discovery.AgentDiscovery.discover`: walk ``handlers_dir/**/*.py``,
import each module through :func:`abt.infra.module_loader.load_module_from_path`,
collect :class:`abt.sdk.Handler` subclasses, enforce class-name uniqueness, and
return a :class:`HandlerRegistry`.

Import failures are recoverable: compilation continues with the affected handler
unavailable and emits one :class:`~abt.exceptions.ManifestError` entry with
``code=E_HANDLER_IMPORT_FAILED``. ``abt doctor`` re-runs the imports for a clean
signal.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from pathlib import Path

from abt.core.handlers.registry import DiscoveredHandler, HandlerRegistry, describe_init_signature, source_hash_for
from abt.exceptions import ManifestError
from abt.infra.module_loader import load_module_from_path
from abt.log import get_logger
from abt.sdk import Handler

__all__ = [
    "HandlerDiscoveryResult",
    "discover_handlers",
    "register_builtins",
]

logger = get_logger(__name__)


@dataclass(slots=True)
class HandlerDiscoveryResult:
    """Output of :func:`discover_handlers`: registry + recoverable import errors."""

    registry: HandlerRegistry
    import_errors: list[ManifestError] = field(default_factory=list)


def _iter_candidate_files(handlers_dir: Path):
    """``handlers_dir/**/*.py`` excluding private / test / ``__init__`` files."""
    if not handlers_dir.is_dir():
        return
    for p in sorted(handlers_dir.rglob("*.py")):
        if not p.is_file():
            continue
        name = p.name
        if name == "__init__.py" or name.startswith("_") or name.startswith("test_"):
            continue
        yield p


def _collect_handler_classes(module: object) -> list[type[Handler]]:
    """Return concrete :class:`Handler` subclasses declared in *module*.

    Handlers imported from other modules are skipped (matches tool-discovery
    behavior) so re-exports don't double-register a class. Membership is
    decided via ``cls.__module__`` matching the loaded module's ``__name__``
    because modules loaded from a file path are not inserted into
    ``sys.modules`` and :func:`inspect.getfile` therefore fails on them.
    """
    found: list[type[Handler]] = []
    module_name = getattr(module, "__name__", None)
    for _, obj in vars(module).items():
        if not inspect.isclass(obj):
            continue
        if obj is Handler or not issubclass(obj, Handler):
            continue
        if inspect.isabstract(obj):
            continue
        if module_name is not None and getattr(obj, "__module__", None) != module_name:
            continue
        found.append(obj)
    return found


def discover_handlers(handlers_dir: Path) -> HandlerDiscoveryResult:
    """Walk *handlers_dir* and build a :class:`HandlerRegistry`.

    Duplicate class names across files raise :class:`ManifestError`
    (``E_HANDLER_DUPLICATE``) immediately — there is no ambiguity-tolerant mode.
    Per-file import errors are accumulated on
    :attr:`HandlerDiscoveryResult.import_errors`; the caller decides whether to
    surface them as warnings or fail the compile (default: warn + continue).
    """
    registry = HandlerRegistry()
    result = HandlerDiscoveryResult(registry=registry)
    register_builtins(registry)

    if not handlers_dir.is_dir():
        logger.debug("handlers_dir not found at %s — no project handlers registered", handlers_dir)
        return result

    for py_path in _iter_candidate_files(handlers_dir):
        try:
            module = load_module_from_path(py_path, module_prefix="_abt_handlers", module_kind="handler")
        except RuntimeError as exc:
            result.import_errors.append(
                ManifestError(
                    f"Failed to import handler module {py_path}: {exc}",
                    code="E_HANDLER_IMPORT_FAILED",
                )
            )
            continue

        handler_classes = _collect_handler_classes(module)
        for handler_cls in handler_classes:
            class_name = handler_cls.__name__
            existing = registry.get(class_name)
            if existing is not None:
                if existing.source_hash == "builtin":
                    logger.debug("Project handler %r overrides built-in", class_name)
                else:
                    raise ManifestError(
                        f"Duplicate handler class {class_name!r} defined in "
                        f"{py_path} (already defined in {existing.file_path})",
                        code="E_HANDLER_DUPLICATE",
                    )
            init_sig, accepts_var_kw = describe_init_signature(handler_cls)
            registry.entries[class_name] = DiscoveredHandler(
                class_name=class_name,
                handler_cls=handler_cls,
                file_path=py_path,
                module_path=getattr(module, "__name__", f"_abt_handlers_{py_path.stem}"),
                is_async_run=asyncio.iscoroutinefunction(handler_cls.run),
                init_signature=init_sig,
                accepts_var_keyword=accepts_var_kw,
                source_hash=source_hash_for(py_path),
                description=inspect.cleandoc(handler_cls.__dict__.get("__doc__") or ""),
            )

    logger.info("[COMPILE] Discovered %d handler(s) under %s", len(registry), handlers_dir)
    return result


def register_builtins(registry: HandlerRegistry) -> None:
    """Register built-in handlers shipped with abt-core (idempotent)."""
    from abt.core.handlers.builtins import BUILTIN_HANDLER_CLASSES

    for handler_cls in BUILTIN_HANDLER_CLASSES:
        class_name = handler_cls.__name__
        if class_name in registry:
            continue
        init_sig, accepts_var_kw = describe_init_signature(handler_cls)
        registry.entries[class_name] = DiscoveredHandler(
            class_name=class_name,
            handler_cls=handler_cls,
            file_path=Path(inspect.getfile(handler_cls)),
            module_path=handler_cls.__module__,
            is_async_run=asyncio.iscoroutinefunction(handler_cls.run),
            init_signature=init_sig,
            accepts_var_keyword=accepts_var_kw,
            source_hash="builtin",
            description=inspect.cleandoc(handler_cls.__dict__.get("__doc__") or ""),
        )
