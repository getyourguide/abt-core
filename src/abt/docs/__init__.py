"""Manifest-driven HTML docs generation.

Catalog rows and workflow lineage come from the compiled manifest (see
:func:`~abt.docs.collector.build_data_from_manifest`).
"""

from __future__ import annotations

from abt.docs.collector import build_data_from_manifest
from abt.docs.generate import generate
from abt.docs.renderer import render_html, write_html

__all__ = [
    "build_data_from_manifest",
    "generate",
    "render_html",
    "write_html",
]
