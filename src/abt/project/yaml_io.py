"""``abt.yaml``/``vars.yaml`` raw IO: parsing, caching, ``var()`` templating, ``flags:`` reading.

Everything here reads and merges YAML without validating it into a typed model — that's
:mod:`abt.project.config` (``ProjectConfig``) and :mod:`abt.project.context`
(``ProjectContext``), both of which depend on this module for the raw document.
"""

from __future__ import annotations

import copy
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from abt.exceptions import ProjectConfigError
from abt.infra.yaml.yaml_helpers import safe_load_unique_keys
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.context import VarCallable

logger = get_logger(__name__)


def load_template_vars_from_vars_yaml(root: Path) -> dict[str, Any]:
    """Load variables from ``vars.yaml`` at project root (dbt 1.12 style)."""
    cfg_path = root.absolute() / "vars.yaml"
    if not cfg_path.is_file():
        return {}
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    if not text.strip():
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ProjectConfigError(
            f"Failed to parse vars.yaml: {exc}",
            code="E_INVALID_VARS_YAML",
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ProjectConfigError(
            f"vars.yaml must be a YAML mapping (got {type(data).__name__}). Each key should be a variable name.",
            code="E_INVALID_VARS_YAML",
        )
    return {str(k): val for k, val in data.items()}


def load_template_vars_from_abt_yaml(root: Path) -> dict[str, Any]:
    """Top-level ``vars:`` from ``abt.yaml`` (dbt-style project defaults)."""
    data = _load_abt_yaml(root)
    v = data.get("vars")
    if not isinstance(v, dict):
        return {}
    return {str(k): val for k, val in v.items()}


def merge_template_var_dicts(
    project_vars: dict[str, Any] | None,
    cli_vars: dict[str, Any] | None,
) -> dict[str, str]:
    """Merge CLI over project; values stringified for prompt substitution."""
    out: dict[str, str] = {}
    for k, v in (project_vars or {}).items():
        key = str(k)
        out[key] = "" if v is None else str(v)
    for k, v in (cli_vars or {}).items():
        key = str(k)
        out[key] = "" if v is None else str(v)
    return out


def project_var_callable(root: Path, cli_vars: dict[str, Any] | None = None) -> VarCallable:
    """Strict ``var()`` for one compile: ``vars.yaml`` < ``abt.yaml`` ``vars:`` < CLI ``--vars``.

    The same callable prompts use — a missing name raises instead of rendering ``""``.
    """
    from abt.context import VarCallable

    return VarCallable(
        merge_template_var_dicts(
            {**load_template_vars_from_vars_yaml(root), **load_template_vars_from_abt_yaml(root)},
            cli_vars,
        )
    )


def _coerce_yaml_bool(value: Any) -> bool:
    """Coerce abt.yaml scalars to bool (string ``"false"`` must not become true)."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("false", "0", "no", "off", ""):
            return False
        if s in ("true", "1", "yes", "on"):
            return True
        return bool(s)
    if isinstance(value, (int, float)):
        return value != 0
    return bool(value)


@lru_cache(maxsize=512)
def _parse_abt_yaml_document(yaml_text: str) -> dict[str, Any]:
    """Parse *yaml_text* (empty string when ``abt.yaml`` is absent).

    Cached by **exact file contents**, not (mtime, size): those can match across
    different bodies on fast writers (e.g. ``strict_tools: 1`` vs ``0``
    are the same byte length and sometimes share mtime_ns), which would serve stale YAML.
    """
    if not yaml_text.strip():
        return {}
    try:
        data = safe_load_unique_keys(yaml_text) or {}
    except yaml.YAMLError as exc:
        raise ProjectConfigError(
            f"Failed to parse abt.yaml: {exc}",
            code="E_INVALID_ABT_YAML",
        ) from exc
    if not isinstance(data, dict):
        return {}
    return data


def clear_abt_yaml_cache() -> None:
    """Clear :func:`_parse_abt_yaml_document` LRU cache (tests and long-lived workers)."""
    _parse_abt_yaml_document.cache_clear()


def _load_abt_yaml(root: Path) -> dict[str, Any]:
    r = root.absolute()
    cfg_path = r / "abt.yaml"
    try:
        text = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    except OSError as exc:
        raise ProjectConfigError(
            f"Failed to read abt.yaml at {cfg_path}: {exc}",
            code="E_INVALID_ABT_YAML",
        ) from exc
    # Deep copy so callers mutating nested dicts cannot poison the cached dict.
    return copy.deepcopy(_parse_abt_yaml_document(text))


def _merge_dict(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_dict(out[k], v)
        else:
            out[k] = v
    return out


def read_yaml_flags_dict(root: Path | str) -> dict[str, Any]:
    """Return ``flags:`` entries from ``abt.yaml`` (``None`` values omitted)."""
    raw_abt = _load_abt_yaml(Path(root).absolute())
    raw_flags = raw_abt.get("flags") if isinstance(raw_abt.get("flags"), dict) else {}
    return {str(k): v for k, v in raw_flags.items() if v is not None}


def yaml_flag_bool(
    root: Path | str,
    name: str,
    *,
    default: bool = False,
) -> bool:
    """Read a boolean project flag from ``flags:`` in ``abt.yaml``."""
    path = Path(root).absolute()
    flags = read_yaml_flags_dict(path)
    if name in flags:
        return _coerce_yaml_bool(flags[name])
    return default
