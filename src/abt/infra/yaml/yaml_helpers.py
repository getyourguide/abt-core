"""Shared parsing helpers for agent YAML.

Single source of truth for named YAML list iteration (e.g. subagents) — used by
config loading, docs generation, and structural tests.

"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode, ScalarNode

from abt.log import get_logger

logger = get_logger(__name__)


def normalize_non_empty_str_list(value: Any, *, field_name: str) -> list[str]:
    """Coerce YAML list values to stripped non-empty strings (shared by manifests, inputs, outputs)."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field_name} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field_name} must contain non-empty strings")
        out.append(item.strip())
    return out


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects a mapping key written twice.

    PyYAML keeps the last value silently, so a second ``config:`` block would erase the first
    one without a trace. Config files must fail loudly instead.
    """

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[str] = set()
        for key_node, _value_node in node.value:
            if isinstance(key_node, ScalarNode):
                if key_node.value in seen:
                    raise ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        f"duplicate key {key_node.value!r}",
                        key_node.start_mark,
                    )
                seen.add(key_node.value)
        return super().construct_mapping(node, deep=deep)


def safe_load_unique_keys(text: str) -> Any:
    """``yaml.safe_load`` that raises :class:`yaml.constructor.ConstructorError` on a duplicate key at any depth."""
    return yaml.load(text, Loader=_UniqueKeySafeLoader)


def iter_named_list_items(
    items: list | None,
    *,
    kind: str,
) -> Iterator[tuple[str, dict]]:
    """Yield ``(name, config)`` from a YAML list of strings or single-key mappings.

    *kind* appears in warning messages (e.g. ``"hook"``, ``"subagent"``).
    Invalid items are logged and skipped.
    """
    for item in items or []:
        if isinstance(item, str):
            yield item, {}
            continue
        if isinstance(item, dict) and len(item) == 1:
            key, cfg = next(iter(item.items()))
            if cfg is None:
                yield key, {}
                continue
            if isinstance(cfg, dict):
                yield key, cfg
                continue
            logger.warning(
                "Invalid %s config for '%s': expected mapping or null, got %s",
                kind,
                key,
                type(cfg).__name__,
            )
            continue
        logger.warning(
            "Invalid %s item %r — expected string or single-key mapping",
            kind,
            item,
        )
