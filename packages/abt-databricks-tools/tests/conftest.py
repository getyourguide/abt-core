"""Package test configuration."""

from __future__ import annotations

import sys
from pathlib import Path

from abt.infra.module_loader import load_package_tools_module

_ROOT = Path(__file__).resolve().parent.parent
_SRC = _ROOT.parent.parent / "src"
for p in (_ROOT, _SRC):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

TOOLS_DIR = _ROOT / "tools"


def load_databricks_tools():
    """Load ``tools/__init__.py`` the way abt does, so the relative imports between tool modules resolve."""
    return load_package_tools_module(TOOLS_DIR)


def submodule(filename: str):
    """An already-imported tool module, found by its source file, for patching what it imported."""
    target = (TOOLS_DIR / filename).resolve()
    for mod in list(sys.modules.values()):
        path = getattr(mod, "__file__", None)
        if path and Path(path).resolve() == target:
            return mod
    raise RuntimeError(f"abt-databricks-tools module not loaded: {filename}")
