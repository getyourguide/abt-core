"""Shared helpers for ``sdk_smoke.py`` / ``heavy_smoke.py`` (temp workspace + env)."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def tmp_workspace(prefix: str = "abt-smoke-") -> Iterator[Path]:
    ws = Path(tempfile.mkdtemp(prefix=prefix))
    prev = os.environ.get("AGENT_WORKSPACE_DIR")
    os.environ["AGENT_WORKSPACE_DIR"] = str(ws)
    try:
        yield ws
    finally:
        if prev is None:
            os.environ.pop("AGENT_WORKSPACE_DIR", None)
        else:
            os.environ["AGENT_WORKSPACE_DIR"] = prev
        shutil.rmtree(ws, ignore_errors=True)
