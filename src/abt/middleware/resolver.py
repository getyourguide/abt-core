"""Parse and normalize middleware declarations from YAML."""

from __future__ import annotations

from typing import Any


def framework_default_middleware() -> list[dict[str, Any]]:
    """Middleware every agent gets unless a layer sets ``enabled: false``.

    The first layer of the cascade, so it also sits first in the stack: ``steering`` must precede the budget,
    compaction and loop hooks, and no declared order can put it behind them.
    """
    return [{"steering": {}}]


def later_stage_middleware() -> list[dict[str, Any]]:
    """What a workflow node that runs after another agent drops from the framework defaults.

    A message sent mid-run is addressed to the work that is still being decided, not to the agent that
    only formats or follows up on it, so such a node reads messages only when a later layer declares
    ``steering``. An unread message runs as its own turn when the workflow ends.
    """
    return [{"steering": {"enabled": False}}]


def parse_middleware_list(raw: Any) -> list[dict[str, Any]] | None:
    """Parse a YAML middleware: value into normalized list of single-key dicts.

    Returns None if not declared (absent or explicitly null).
    """
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise ValueError(f"middleware: must be a list, got {type(raw).__name__}")
    result: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        if isinstance(item, str):
            item = {item: {}}
        if isinstance(item, dict):
            if len(item) != 1:
                raise ValueError(
                    f"middleware[{i}]: each entry must have exactly one key (the middleware name), "
                    f"got {len(item)} keys: {list(item.keys())}"
                )
            name = next(iter(item))
            config = item[name]
            if config is None:
                config = {}
            if not isinstance(config, dict):
                raise ValueError(
                    f"middleware[{i}] '{name}': config must be a mapping, got {type(config).__name__}. "
                    f"Use '- {name}:\\n      key: value' syntax"
                )
            result.append({name: config})
        else:
            raise ValueError(
                f"middleware[{i}]: expected a mapping like '- name: {{config}}', got {type(item).__name__}"
            )
    return result


def _deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` onto ``base``. Override wins per-key; nested dicts merge."""
    result = dict(base)
    for key, value in override.items():
        base_value = result.get(key)
        if isinstance(base_value, dict) and isinstance(value, dict):
            result[key] = _deep_merge_dicts(base_value, value)
        else:
            result[key] = value
    return result


def merge_middleware_layers(
    base: list[dict[str, Any]],
    override: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge override layer onto base. Same name = deep-merge config. New names appended.

    Unset fields in an override keep the inherited value instead of being wiped out by
    wholesale replacement, so a project-level default (e.g. ``prefer_native: false``)
    survives an agent-level override that only touches unrelated fields.

    ``enabled: false`` in override removes that middleware from the stack entirely
    (disables an inherited middleware without replacing it with something else).

    Duplicate entries for the same name within ``override`` are folded sequentially
    in declaration order, so the last occurrence always wins deterministically
    (each later entry merges onto the running state, not onto the original base).
    """
    base_by_name = {(name := next(iter(e))): e[name] or {} for e in base}

    disabled: set[str] = set()
    active_overrides: dict[str, Any] = {}
    override_order: list[str] = []
    for entry in override:
        name = next(iter(entry.keys()))
        config = entry[name] or {}
        if name not in override_order:
            override_order.append(name)
        if isinstance(config, dict) and config.get("enabled") is False:
            disabled.add(name)
            active_overrides.pop(name, None)
            continue
        disabled.discard(name)
        prior = active_overrides.get(name, base_by_name.get(name))
        if isinstance(prior, dict) and isinstance(config, dict):
            config = _deep_merge_dicts(prior, config)
        active_overrides[name] = config

    # Reconfigured entries keep their base position (pop as placed); only names with
    # no base entry at all are genuinely new and get appended at the end. Middleware
    # ordering is a real, enforced invariant (see the @middleware decorator's
    # must_precede/must_follow in middleware/builtins.py) — moving a merely-reconfigured
    # entry to the end would silently violate it.
    result = []
    for e in base:
        name = next(iter(e.keys()))
        if name in disabled:
            continue
        result.append({name: active_overrides.pop(name)} if name in active_overrides else e)
    result.extend({name: active_overrides[name]} for name in override_order if name in active_overrides)
    return result
