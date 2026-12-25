"""Cross-process shared/exclusive lock beside a SQLite ledger (stdlib-only leaf module).

`AppRuntime`'s own locks only cover one process, but Claude Desktop always runs two servers on one
ledger, and Antigravity or Claude Code may share it too. Syncs hold the lock shared, so they still
run side by side; a restore holds it exclusively, so no sync can write into the restored ledger.

The lock is a separate, always-empty SQLite file: SQLite supplies shared locks on every platform
(`msvcrt` has none), and the OS releases them if a process dies.
"""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path


_PREPARE_LOCK = threading.Lock()


class LedgerBusyError(RuntimeError):
    """Another process holds a conflicting lock on the ledger."""


def _prepare_lock_path(lock_path: Path) -> None:
    """Reject symlink/non-regular lock paths and create absent lock files with mode 0o600 on POSIX.

    Never opens and closes an already-existing lock file on POSIX: closing any fd to an existing
    inode releases all active `fcntl` record locks held by this process on that inode.
    """
    if lock_path.is_symlink():
        raise OSError(errno.ELOOP, f"Refusing to follow symlinked ledger lock file: '{lock_path}'")
    if sys.platform != "win32":
        # Serialize first-creation open+fchmod+close against sibling threads in the same process so
        # no sibling can connect and take a POSIX `fcntl` lock on the new inode before `os.close(fd)`
        # runs (closing any fd on a POSIX inode drops all active `fcntl` locks held by the process).
        with _PREPARE_LOCK:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                st = os.lstat(lock_path)
                if stat.S_ISLNK(st.st_mode):
                    raise OSError(errno.ELOOP, f"Refusing to follow symlinked ledger lock file: '{lock_path}'") from None
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(errno.EINVAL, f"Refusing non-regular ledger lock file: '{lock_path}'") from None
            else:
                try:
                    if hasattr(os, "fchmod"):
                        os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
    elif lock_path.exists() and not lock_path.is_file():
        raise OSError(errno.EINVAL, f"Refusing non-regular ledger lock file: '{lock_path}'")


def acquire_ledger_lock(db_path: Path, *, exclusive: bool, busy_message: str) -> sqlite3.Connection:
    """Take the lock for `db_path` without waiting; closing the returned handle releases it.

    Raises `LedgerBusyError(busy_message)` when another holder conflicts.
    """
    lock_path = db_path.with_name(f"{db_path.name}.lock")
    _prepare_lock_path(lock_path)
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
        if (
            isinstance(exc, sqlite3.OperationalError)
            and ((getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF) == sqlite3.SQLITE_BUSY
        ):
            raise LedgerBusyError(busy_message) from exc
        raise
    return conn
