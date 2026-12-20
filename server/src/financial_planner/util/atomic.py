"""Pure-stdlib Windows-safe atomic file write & copy helpers.

Leaf module: must never import third-party packages or other ``financial_planner`` modules so
``profile.py``, ``backup.py``, ``updater.py``, ``_release_common.py``, and ``rebuild.py`` can all
share it without circular imports or runtime dependencies.
"""

from __future__ import annotations

import os
import shutil
import sys
import threading
import time
from pathlib import Path


def set_private_file_mode(path: Path) -> None:
    """Best-effort owner-only ``0o600`` permission tightening on POSIX platforms."""
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _replace_with_retry(
    tmp: Path,
    dest: Path,
    *,
    attempts: int = 4,
    base_delay_seconds: float = 0.05,
) -> None:
    """Replace ``dest`` with ``tmp``, retrying transient Windows AV/indexer ``PermissionError``."""
    try:
        for attempt in range(attempts):
            try:
                tmp.replace(dest)
                break
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(base_delay_seconds * (attempt + 1))
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def atomic_write_bytes(
    dest: Path,
    data: bytes,
    *,
    private: bool = False,
    reject_symlink: bool = False,
    symlink_error_cls: type[Exception] = ValueError,
    attempts: int = 4,
    base_delay_seconds: float = 0.05,
) -> None:
    """Atomically write ``data`` to ``dest`` via a sibling temp file and retryable replace."""
    if reject_symlink and dest.is_symlink():
        raise symlink_error_cls(f"Refusing to overwrite symlink inside target directory: '{dest.name}'.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_bytes(data)
        if private:
            set_private_file_mode(tmp)
        _replace_with_retry(tmp, dest, attempts=attempts, base_delay_seconds=base_delay_seconds)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    if private:
        set_private_file_mode(dest)


def atomic_copy_file(
    src: Path,
    dest: Path,
    *,
    preserve_mode: bool = True,
    reject_symlink: bool = False,
    symlink_error_cls: type[Exception] = ValueError,
    attempts: int = 4,
    base_delay_seconds: float = 0.05,
) -> None:
    """Atomically copy ``src`` to ``dest`` via a sibling temp file and retryable replace."""
    if reject_symlink and dest.is_symlink():
        raise symlink_error_cls(f"Refusing to overwrite symlink inside target directory: '{dest.name}'.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        shutil.copyfile(src, tmp)
        if preserve_mode and sys.platform != "win32":
            try:
                shutil.copymode(src, tmp)
            except OSError:
                pass
        _replace_with_retry(tmp, dest, attempts=attempts, base_delay_seconds=base_delay_seconds)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
