"""Ensure the abt-gh-tools package root is importable when pytest runs from the monorepo."""

from __future__ import annotations

import sys
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parent.parent
_root = str(_PKG_ROOT)
if _root in sys.path:
    sys.path.remove(_root)
sys.path.insert(0, _root)
