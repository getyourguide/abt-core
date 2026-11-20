"""Project-level path resolution for pluggable components.

Split by seam:

* :mod:`abt.project.yaml_io` — raw ``abt.yaml``/``vars.yaml`` IO, caching, ``var()`` templating.
* :mod:`abt.project.config` — ``ProjectConfig`` (the typed ``config:`` section) and its
  guardrail/config-key hygiene helpers.
* :mod:`abt.project.artifacts` — ``workspace/target`` reset between CLI runs.
* :mod:`abt.project.context` — ``ProjectContext`` (resolved on-disk layout).

The handful of underscore-prefixed names below are not part of the public API (absent from
``__all__``) but stay re-exported here — a few call sites already reach into them directly
(``from abt.project import _load_abt_yaml``) and moving to submodule paths is out of scope for
a pure structural split.
"""

from __future__ import annotations

from abt.project.artifacts import (
    reset_artifacts_dir,
)

# Re-exported for direct-import/attribute-access call sites (abt.sources, abt.commands.flags,
# abt.profiles.loader, tests) — not part of the public API, so deliberately absent from __all__.
from abt.project.config import (
    AgentScopedConfig,
    ProjectConfig,
    WatchRetentionConfig,
    load_watch_retention,
    warn_unknown_scoped_abt_yaml_blocks,
)
from abt.project.context import ProjectContext, active_project_context
from abt.project.yaml_io import (
    _coerce_yaml_bool,  # noqa: F401
    _load_abt_yaml,  # noqa: F401
    _merge_dict,  # noqa: F401
    clear_abt_yaml_cache,
    load_template_vars_from_abt_yaml,
    load_template_vars_from_vars_yaml,
    merge_template_var_dicts,
    project_var_callable,
    read_yaml_flags_dict,
    yaml_flag_bool,
)

__all__ = [
    "AgentScopedConfig",
    "ProjectConfig",
    "ProjectContext",
    "WatchRetentionConfig",
    "active_project_context",
    "clear_abt_yaml_cache",
    "load_template_vars_from_abt_yaml",
    "load_template_vars_from_vars_yaml",
    "load_watch_retention",
    "merge_template_var_dicts",
    "project_var_callable",
    "read_yaml_flags_dict",
    "reset_artifacts_dir",
    "warn_unknown_scoped_abt_yaml_blocks",
    "yaml_flag_bool",
]
