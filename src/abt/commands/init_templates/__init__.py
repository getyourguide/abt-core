"""Scaffold presets for ``abt init`` (basic, intermediate, and advanced templates).

Each preset lives in its own module to keep scaffold bodies small and editable.
The package re-exports the three entry points (:func:`scaffold_basic`,
:func:`scaffold_intermediate`, :func:`scaffold_advanced`) plus the canonical
template name constants used by the CLI.
"""

from __future__ import annotations

from abt.commands.init_templates._common import (
    INIT_TEMPLATE_ADVANCED,
    INIT_TEMPLATE_BASIC,
    INIT_TEMPLATE_INTERMEDIATE,
)
from abt.commands.init_templates.advanced import scaffold_advanced
from abt.commands.init_templates.basic import scaffold_basic
from abt.commands.init_templates.intermediate import scaffold_intermediate

__all__ = [
    "INIT_TEMPLATE_ADVANCED",
    "INIT_TEMPLATE_BASIC",
    "INIT_TEMPLATE_INTERMEDIATE",
    "scaffold_advanced",
    "scaffold_basic",
    "scaffold_intermediate",
]
