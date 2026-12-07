"""Shared, dependency-free helpers for statement parsers.

Home for helpers that several parser modules need (bounded file reads today; number, date, and
header helpers move here incrementally), so parsers stop importing each other's private names.
"""

from __future__ import annotations

from pathlib import Path

# DoS cap for text statements (OFX/QFX, broker/bank CSV), matching the 25 MiB PDF/XLSX caps.
MAX_TEXT_STATEMENT_BYTES = 25 * 1024 * 1024


def read_bounded_text(path: Path, *, max_bytes: int | None = None) -> str | None:
    """Read a UTF-8 (BOM-tolerant) text file, or return `None` if it is oversized or unreadable.

    The size is checked with `stat()` before reading so oversized files never reach memory.
    `max_bytes` defaults to the module-level `MAX_TEXT_STATEMENT_BYTES`, read at call time.
    """
    limit = MAX_TEXT_STATEMENT_BYTES if max_bytes is None else max_bytes
    try:
        if path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
