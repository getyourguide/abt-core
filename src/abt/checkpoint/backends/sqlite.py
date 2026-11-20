"""SQLite checkpoint backend (requires ``abt-core[checkpoint-sqlite]``)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from abt.infra.io.private_files import create_private_file

_DEFAULT_RELATIVE_PATH = "target/checkpoint/checkpoints.sqlite"


def _default_sqlite_path(workspace_dir: Path | None) -> Path:
    base = workspace_dir if workspace_dir is not None else Path.cwd()
    return base / _DEFAULT_RELATIVE_PATH


class SqliteBackend:
    """Persistent SQLite backend using ``AsyncSqliteSaver``.

    Install the extra: ``uv pip install "abt-core[checkpoint-sqlite] @ git+https://github.com/getyourguide/abt-core.git"``.

    Config keys:
    - ``path`` (str) — path to the SQLite file.  Default:
      ``{workspace}/target/checkpoint/checkpoints.sqlite``.
    """

    @asynccontextmanager
    async def build(self, *, spec_config: dict[str, Any], workspace_dir: Path | None):
        try:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        except ImportError as exc:
            raise RuntimeError(
                "SQLite checkpoint backend requires the 'checkpoint-sqlite' extra. "
                "Install it with: uv pip install 'abt-core[checkpoint-sqlite] @ git+https://github.com/getyourguide/abt-core.git'"
            ) from exc

        raw_path = spec_config.get("path")
        if raw_path:
            configured = Path(str(raw_path))
            if configured.is_absolute():
                db_path = configured
            else:
                base = workspace_dir if workspace_dir is not None else Path.cwd()
                db_path = (base / configured).resolve()
        else:
            db_path = _default_sqlite_path(workspace_dir).resolve()

        db_path.parent.mkdir(parents=True, exist_ok=True)
        create_private_file(db_path)  # sqlite gives its -wal and -shm files this file's mode
        async with AsyncSqliteSaver.from_conn_string(str(db_path)) as saver:
            yield saver

    def extra_configurable(self, spec_config: dict[str, Any]) -> dict[str, Any]:
        return {}


#: Singleton registered in the checkpoint registry.
sqlite_backend = SqliteBackend()

__all__ = ["SqliteBackend", "sqlite_backend"]
