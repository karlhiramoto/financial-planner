"""Shared, dependency-free helpers for statement parsers.

Home for helpers that several parser modules need (bounded file reads today; number, date, and
header helpers move here incrementally), so parsers stop importing each other's private names.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

# DoS cap for text statements (OFX/QFX, broker/bank CSV), matching the 25 MiB PDF/XLSX caps.
MAX_TEXT_STATEMENT_BYTES = 25 * 1024 * 1024


def read_bounded_text(path: Path, *, max_bytes: int | None = None) -> str | None:
    """Read a UTF-8 (BOM-tolerant) text file, or return `None` if it is oversized or unreadable.

    Validates `S_ISREG` and `st_size` before opening (so oversized regular files, directories,
    and FIFOs are never opened), re-validates `os.fstat(fh.fileno())` on the open descriptor,
    and reads strictly `limit + 1` bytes before rejecting oversized payloads and decoding with
    universal-newline normalization. `max_bytes` defaults to `MAX_TEXT_STATEMENT_BYTES`, read at
    call time.
    """
    limit = MAX_TEXT_STATEMENT_BYTES if max_bytes is None else max_bytes
    if isinstance(limit, bool) or limit < 0:
        return None
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        with path.open("rb") as fh:
            fd_st = os.fstat(fh.fileno())
            if not stat.S_ISREG(fd_st.st_mode) or fd_st.st_size > limit:
                return None
            raw = fh.read(limit + 1)
    except OSError:
        return None
    if len(raw) > limit:
        return None
    return raw.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
