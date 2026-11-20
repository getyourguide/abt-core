"""Typed model for one agent markdown file under ``paths.agents``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from abt.infra.yaml.yaml_helpers import iter_named_list_items
from abt.packages.tool_specs import split_tool_specs as split_tool_specs
from abt.runtime.agent_spec import AgentSpecCore

__all__ = ["ActivatesEntry", "AgentNode", "split_tool_specs"]

# Keys allowed on an ActivatesEntry-shaped dict (JSON / manifest); anything else is parsed as a named-list item.
_ACTIVATES_ENTRY_KEYS = frozenset(
    {
        "name",
        "model_id",
        "model_id_override",
        "temperature",
        "temperature_override",
        "recursion_limit",
        "recursion_limit_override",
        "depth",
        "depth_override",
        "mode",
        "mode_override",
    }
)


class ActivatesEntry(BaseModel):
    """One ``subagents`` target, declared via the YAML ``subagents:`` frontmatter list."""

    model_config = ConfigDict(extra="ignore")

    name: str
    model_id_override: str | None = None
    temperature_override: float | None = None
    recursion_limit_override: int | None = None
    #: Per-reference upstream delegation depth for a **loom** dep (how deep to build the
    #: upstream agent's own subtree). ``None`` = unbounded. Ignored for local deps.
    depth_override: int | None = None
    #: Per-reference dispatch mode override (``"sync"``/``"async"``), unvalidated here —
    #: validated downstream by :func:`abt.runtime.effective_config.resolve_subagent_mode`.
    mode_override: str | None = None


class AgentNode(AgentSpecCore):
    """Parsed and validated metadata for one agent markdown file."""

    system_prompt: str
    #: Markdown body before Jinja (``context.*()`` / ``var()``) compile-time expansion (empty for ``.py`` agents).
    raw_system_prompt: str = ""
    agent_dir: Path
    source_path: Path

    #: Upstream dependency list. ``subagents:`` is the only frontmatter keyword for it. The
    #: attribute keeps the name ``activates`` for internal code, decoupled from the YAML key.
    activates: list[ActivatesEntry] | None = Field(default=None, validation_alias="subagents")
    few_shots: list[str] | None = None
    #: Raw ``on_success`` entries from YAML frontmatter (bare class name or single-key map).
    #: Resolved to :class:`~abt.contracts.handlers.HandlerUseSiteRef` by the compile workflow.
    on_success: list[Any] = Field(default_factory=list)
    #: Raw ``on_failure`` entries from YAML frontmatter — same shape as :attr:`on_success`.
    on_failure: list[Any] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce_tools_with_confirmations(cls, data: Any) -> Any:
        """Parse inline tool config entries from the ``tools:`` frontmatter list.

        Plain string items are kept as-is.  Single-key map items whose value
        is a dict (possibly empty) are split into two separate per-tool
        specs on the fly:

        - *confirmation* keys — ``{confirmation_required, approval_timeout,
          on_approval_timeout, on_missing_gate}`` — go into
          ``tool_confirmations``.
        - *runtime* keys — ``{execution_timeout}`` (more to come) — go
          into ``tool_runtime_specs``.

        A per-tool YAML blob may freely mix the two; the split happens
        here so each downstream concern reads a pure model and can never
        see fields it should not care about.  A tool whose blob only
        carries runtime keys is **not** added to ``tool_confirmations``
        (it does not need approval); conversely, a tool with only
        confirmation keys is not added to ``tool_runtime_specs``.

        This runs after
        :meth:`~abt.runtime.agent_spec.AgentSpecCore._normalize_and_extract_var_templates`
        so ``tools`` is guaranteed to be a list (never ``None``).
        """
        if not isinstance(data, dict):
            return data
        raw_tools = data.get("tools")
        if not isinstance(raw_tools, list):
            return data

        # Keep in sync with the two spec classes in :mod:`abt.runtime.agent_spec`.
        _CONFIRMATION_KEYS = frozenset(
            {
                "confirmation_required",
                "approval_timeout",
                "on_approval_timeout",
                "on_missing_gate",
            }
        )
        _RUNTIME_KEYS = frozenset(
            {
                "execution_timeout",
            }
        )
        _ALL_TOOL_KEYS = _CONFIRMATION_KEYS | _RUNTIME_KEYS
        clean_tools: list[str] = []
        tool_confirmations: dict[str, Any] = dict(data.get("tool_confirmations") or {})
        tool_runtime_specs: dict[str, Any] = dict(data.get("tool_runtime_specs") or {})

        for item in raw_tools:
            if isinstance(item, str):
                clean_tools.append(item)
            elif isinstance(item, dict) and len(item) == 1:
                name, cfg = next(iter(item.items()))
                if not isinstance(name, str):
                    raise ValueError(f"Tool name must be a string, got {type(name).__name__!r}")
                clean_tools.append(name)
                # cfg may be None (bare `- tool_name:` YAML) or a dict
                if cfg is None:
                    # Bare ``- tool_name:`` signals "default confirmation
                    # behaviour applies" — same as ``- tool_name: {}``.
                    tool_confirmations[name] = {}
                    continue
                if not isinstance(cfg, dict):
                    raise ValueError(f"Tool config for {name!r} must be a mapping or null, got {type(cfg).__name__!r}")
                unknown = set(cfg.keys()) - _ALL_TOOL_KEYS
                if unknown:
                    raise ValueError(
                        f"Unknown keys in tool config for {name!r}: "
                        f"{sorted(unknown)}. Allowed: {sorted(_ALL_TOOL_KEYS)}"
                    )
                # Split into per-concern blobs.  Empty blob on either side
                # means "this tool does not opt into that concern" and is
                # simply not registered, keeping the downstream maps sparse.
                conf_blob = {k: v for k, v in cfg.items() if k in _CONFIRMATION_KEYS}
                runtime_blob = {k: v for k, v in cfg.items() if k in _RUNTIME_KEYS}
                if conf_blob or not runtime_blob:
                    # If the blob is empty the map entry itself still signals
                    # "confirmation required".
                    tool_confirmations[name] = conf_blob
                if runtime_blob:
                    tool_runtime_specs[name] = runtime_blob
            else:
                raise ValueError(
                    f"Invalid tools entry {item!r}: expected a string or a single-key mapping "
                    "{{tool_name: {{tool_config}}}}."
                )

        data["tools"] = clean_tools
        if tool_confirmations:
            data["tool_confirmations"] = tool_confirmations
        if tool_runtime_specs:
            data["tool_runtime_specs"] = tool_runtime_specs
        return data

    @field_validator("on_success", "on_failure", mode="before")
    @classmethod
    def _coerce_hook_refs(cls, value: Any) -> list[Any]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("must be a list of handler references (strings or single-key maps).")
        return list(value)

    @field_validator("activates", mode="before")
    @classmethod
    def _coerce_activates(cls, value: Any) -> list[ActivatesEntry] | None:
        if value is None:
            return None
        if isinstance(value, list) and value and isinstance(value[0], ActivatesEntry):
            return value  # type: ignore[return-value]
        out: list[ActivatesEntry] = []
        # JSON / manifest may emit ActivatesEntry-shaped dicts (including ``{\"name\": \"x\"}`` only).
        # Map ``model_id`` → ``model_id_override`` so a single ``model_validate`` path preserves overrides.
        named_items: list[Any] = []
        for item in value or []:
            if isinstance(item, dict) and "name" in item and set(item.keys()) <= _ACTIVATES_ENTRY_KEYS:
                cand = dict(item)
                if "model_id" in cand and "model_id_override" not in cand:
                    cand["model_id_override"] = cand.pop("model_id")
                if "temperature" in cand and "temperature_override" not in cand:
                    cand["temperature_override"] = cand.pop("temperature")
                if "recursion_limit" in cand and "recursion_limit_override" not in cand:
                    cand["recursion_limit_override"] = cand.pop("recursion_limit")
                if "depth" in cand and "depth_override" not in cand:
                    cand["depth_override"] = cand.pop("depth")
                if "mode" in cand and "mode_override" not in cand:
                    cand["mode_override"] = cand.pop("mode")
                try:
                    out.append(ActivatesEntry.model_validate(cand))
                except ValidationError:
                    named_items.append(item)
            else:
                named_items.append(item)
        for item in named_items:
            if isinstance(item, str):
                continue
            if isinstance(item, dict) and len(item) == 1:
                key, cfg = next(iter(item.items()))
                if not isinstance(key, str):
                    raise ValueError(f"Invalid subagents item {item!r} — agent name key must be a string.")
                if cfg is not None and not isinstance(cfg, dict):
                    raise ValueError(
                        f"Invalid subagents override for {key!r} — expected a mapping or null, "
                        f"got {type(cfg).__name__}."
                    )
                continue
            raise ValueError(
                f"Invalid subagents item {item!r} — expected a string or a single-key mapping "
                f"{{agent_name: {{overrides}}}}."
            )
        for dep_name, overrides in iter_named_list_items(named_items, kind="subagents"):
            rid = overrides.get("recursion_limit")
            opt_rl: int | None
            if rid is None:
                opt_rl = None
            else:
                try:
                    opt_rl = int(rid)
                except (TypeError, ValueError):
                    opt_rl = None
                if opt_rl is not None and opt_rl < 1:
                    opt_rl = None
            out.append(
                ActivatesEntry(
                    name=dep_name,
                    model_id_override=overrides.get("model_id") if overrides.get("model_id") is not None else None,
                    temperature_override=(
                        float(overrides["temperature"]) if overrides.get("temperature") is not None else None
                    ),
                    recursion_limit_override=opt_rl,
                    depth_override=overrides.get("depth"),
                    mode_override=overrides.get("mode"),
                )
            )
        return out

    @field_validator("description", "system_prompt")
    @classmethod
    def _non_empty_str(cls, value: str, info: ValidationInfo) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("few_shots")
    @classmethod
    def _few_shots_list(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not all(isinstance(v, str) for v in value):
            raise ValueError("must be a list of strings")
        return value

    def iter_activates_items(self) -> list[tuple[str, dict]]:
        """Return normalized ``activates`` references and override mappings."""
        if not self.activates:
            return []
        out: list[tuple[str, dict]] = []
        for e in self.activates:
            overrides: dict[str, Any] = {}
            if e.model_id_override is not None:
                overrides["model_id"] = e.model_id_override
            if e.temperature_override is not None:
                overrides["temperature"] = e.temperature_override
            if e.recursion_limit_override is not None:
                overrides["recursion_limit"] = e.recursion_limit_override
            if e.depth_override is not None:
                overrides["depth"] = e.depth_override
            if e.mode_override is not None:
                overrides["mode"] = e.mode_override
            out.append((e.name, overrides))
        return out
