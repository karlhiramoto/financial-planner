"""Cross-process shared/exclusive lock beside a SQLite ledger (stdlib-only leaf module).

`AppRuntime`'s own locks only cover one process, but Claude Desktop always runs two servers on one
ledger, and Antigravity or Claude Code may share it too. Syncs hold the lock shared, so they still
run side by side; a restore holds it exclusively, so no sync can write into the restored ledger.

The lock is a separate, always-empty SQLite file: SQLite supplies shared locks on every platform
(`msvcrt` has none), and the OS releases them if a process dies.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path


class LedgerBusyError(RuntimeError):
    """Another process holds a conflicting lock on the ledger."""


def acquire_ledger_lock(db_path: Path, *, exclusive: bool, busy_message: str) -> sqlite3.Connection:
    """Take the lock for `db_path` without waiting; closing the returned handle releases it.

    Raises `LedgerBusyError(busy_message)` when another holder conflicts.
    """
    lock_path = db_path.with_name(f"{db_path.name}.lock")
    # An async tool may release the lock on a different thread than it took it on.
    conn = sqlite3.connect(str(lock_path), timeout=0, isolation_level=None, check_same_thread=False)
    try:
        if exclusive:
            conn.execute("BEGIN EXCLUSIVE;")
        else:
            conn.execute("BEGIN;")
            # A deferred transaction takes its shared lock on the first read and keeps it.
            conn.execute("SELECT count(*) FROM sqlite_master;").fetchone()
    except BaseException as exc:
        conn.close()
        if isinstance(exc, sqlite3.OperationalError) and exc.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY:
            raise LedgerBusyError(busy_message) from exc
        raise
    return conn
