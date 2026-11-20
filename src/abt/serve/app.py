"""Starlette app: static docs + chat API (SSE).

Implementation lives in :mod:`abt.serve.routes`; this module re-exports the public surface
so imports like ``from abt.serve.app import create_docs_app`` stay stable.
"""

from __future__ import annotations

from abt.serve.routes import (
    create_docs_app,
    run_docs_server,
)

__all__ = [
    "create_docs_app",
    "run_docs_server",
]
