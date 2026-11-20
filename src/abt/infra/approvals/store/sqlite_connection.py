"""SQLite connection lifecycle shared by approval store phase mixins."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from abt.infra.approvals.store.sqlite_schema import SQLITE_APPROVAL_STORE_SCHEMA
from abt.infra.io.private_files import create_private_file


class SqliteConnectionMixin:
    """Thread-safe SQLite connection with WAL mode and schema bootstrap."""

    _path: Path
    _lock: threading.Lock
    _conn: sqlite3.Connection | None

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._lock = threading.Lock()
        self._conn = None

    def _ensure_conn(self) -> sqlite3.Connection:
        # Guard the entire init under the lock so two threads cannot both observe
        # _conn is None and create duplicate connections.
        with self._lock:
            if self._conn is None:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                create_private_file(self._path)  # sqlite gives its -wal and -shm files this file's mode
                conn = sqlite3.connect(str(self._path), check_same_thread=False)
                try:
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA synchronous=NORMAL")
                    conn.executescript(SQLITE_APPROVAL_STORE_SCHEMA)
                    conn.commit()
                except Exception:
                    conn.close()
                    raise
                self._conn = conn
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def _cursor(self):
        conn = self._ensure_conn()
        with self._lock:
            cur = conn.cursor()
            try:
                yield cur
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                cur.close()
