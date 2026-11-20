"""Resolve ``output_schema`` dotted paths to Pydantic models under ``contracts/``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, create_model


def resolve_contract(
    dotted_path: str,
    contracts_dir: Path,
    *,
    project_root: Path | None = None,
) -> type[BaseModel]:
    """Load a :class:`~pydantic.BaseModel` subclass from *contracts_dir*.

    *dotted_path* format: ``module.path.ClassName``

    - ``summary.SummaryResponse`` → ``contracts_dir/summary.py``, attribute ``SummaryResponse``
    - ``incident.triage.TriageResult`` → ``contracts_dir/incident/triage.py``, attribute ``TriageResult``

    When *project_root* is set, a leading segment that matches an installed package's
    ``abt_package.yaml`` ``name:`` (underscore-normalized) resolves under that package's
    ``contracts/`` directory instead.

    Uses file-based import (``spec_from_file_location``); no ``__init__.py`` is required.
    """
    if not dotted_path or not str(dotted_path).strip():
        raise ValueError("output_schema must be a non-empty dotted path like 'summary.SummaryResponse'")
    dotted_path = dotted_path.strip()
    if project_root is not None and dotted_path.count(".") >= 2:
        from abt.packages.discovery import resolve_package_root_by_python_id

        head, _, tail = dotted_path.partition(".")
        pkg = resolve_package_root_by_python_id(project_root.resolve(), head)
        if pkg is not None:
            return resolve_contract(tail, pkg / "contracts", project_root=None)
    if "." not in dotted_path:
        raise ValueError(
            f"output_schema must be 'module.ClassName' (got {dotted_path!r}). Example: summary.SummaryResponse"
        )

    module_rel, class_name = dotted_path.rsplit(".", 1)
    if not module_rel or not class_name:
        raise ValueError(
            f"output_schema must be 'module.ClassName' (got {dotted_path!r}). Example: summary.SummaryResponse"
        )
    if not class_name.isidentifier():
        raise ValueError(f"output_schema class name must be a valid Python identifier (got {dotted_path!r})")
    if ".." in module_rel or "/" in module_rel or "\\" in module_rel:
        raise ValueError(f"output_schema module path must be dot-separated identifiers (got {dotted_path!r})")

    # Build a relative path from segments so ``.foo.Bar`` cannot become ``/foo`` via str.replace.
    segments = module_rel.split(".")
    if any(not seg for seg in segments):
        raise ValueError(f"output_schema module path must be dot-separated identifiers (got {dotted_path!r})")

    # ``.resolve()`` here is safe (unlike ``get_contracts_dir()``'s own caller-visible return
    # value): this ``py_file`` is only ever used synchronously within this single call
    # (import it right below) and is never cached/held across a git-sync rotation. Resolving
    # is also required to reject symlink escapes out of ``contracts_dir`` (security, not just
    # traversal-by-``..``), which a purely lexical normalization would miss.
    contracts_root = contracts_dir.resolve()
    py_file = (contracts_root / Path(*segments)).with_suffix(".py").resolve()
    try:
        py_file.relative_to(contracts_root)
    except ValueError as exc:
        raise ValueError(f"output_schema path must stay under the contracts directory (got {dotted_path!r})") from exc
    if not py_file.is_file():
        raise ValueError(f"Contract module not found: {py_file} (from output_schema={dotted_path!r})")

    mod_name = f"_abt_contracts_{module_rel.replace('.', '_')}"

    cached = sys.modules.get(mod_name)
    if cached is not None and getattr(cached, "__file__", None) == str(py_file):
        module = cached
    else:
        spec = importlib.util.spec_from_file_location(mod_name, py_file)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Cannot create import spec for {py_file}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            del sys.modules[mod_name]
            raise

    attr = getattr(module, class_name, None)
    if attr is None:
        raise ValueError(f"Class {class_name!r} not found in {py_file} (from output_schema={dotted_path!r})")
    if not isinstance(attr, type) or not issubclass(attr, BaseModel):
        raise TypeError(f"{dotted_path!r} resolves to {type(attr).__name__!r}, not a Pydantic BaseModel subclass")
    return attr


def inline_schema_to_model(schema: dict[str, Any], *, name: str = "InlineSchema") -> type[BaseModel]:
    """Build a Pydantic model from a JSON Schema dict (object inferred at top level)."""

    def _to_python(prop: dict[str, Any], prop_name: str) -> Any:
        enum_vals = prop.get("enum")
        if enum_vals is not None:
            if not isinstance(enum_vals, (list, tuple)):
                return Any
            valid = [v for v in enum_vals if isinstance(v, (str, int, float, bool))]
            if not valid:
                return Any
            return Literal[tuple(valid)]  # type: ignore[return-value]
        typ = prop.get("type", "")
        if typ == "string":
            return str
        if typ == "integer":
            return int
        if typ == "number":
            return float
        if typ == "boolean":
            return bool
        if typ == "array":
            items = prop.get("items", {})
            inner = _to_python(items, prop_name) if isinstance(items, dict) and items else Any
            return list[inner]  # type: ignore[valid-type]
        if typ == "object":
            return inline_schema_to_model(prop, name=prop_name.title().replace("_", ""))
        return Any

    raw_props = schema.get("properties", {})
    if not isinstance(raw_props, dict):
        raise ValueError(f"inline output_schema 'properties' must be a mapping, got {type(raw_props).__name__!r}")
    raw_optional = schema.get("optional", [])
    if not isinstance(raw_optional, (list, tuple, set)):
        raise ValueError(f"inline output_schema 'optional' must be a list, got {type(raw_optional).__name__!r}")
    optional: set[str] = set(raw_optional)

    def _field(v: Any, k: str) -> Any:
        is_optional = k in optional
        if not isinstance(v, dict):
            return (Any | None, None) if is_optional else (Any, ...)
        python_type = _to_python(v, k)
        desc = v.get("description")
        default = v.get("default")
        if is_optional:
            return python_type | None, (Field(default, description=desc) if desc else default)  # type: ignore[return-value]
        return python_type, (Field(..., description=desc) if desc else ...)

    model_name = str(schema.get("title") or name).strip() or name
    fields: dict[str, Any] = {k: _field(v, k) for k, v in raw_props.items()}
    if not fields:
        if "properties" in schema:
            raise ValueError(
                "inline output_schema declares 'properties' with zero fields — an output_schema "
                "with nothing in it discards all structured output; add at least one field or "
                "remove output_schema entirely."
            )
        extra_keys = sorted(set(schema.keys()) - {"title", "optional"})
        if extra_keys:
            raise ValueError(
                "inline output_schema resolves to zero fields — did you forget the 'properties:' "
                f"wrapper? (got top-level keys: {sorted(schema.keys())!r})"
            )
        raise ValueError("inline output_schema is empty — add at least one field under 'properties:'.")
    return create_model(model_name, **fields)  # type: ignore[call-overload]


__all__ = ["inline_schema_to_model", "resolve_contract"]
