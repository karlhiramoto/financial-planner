"""Statement parser dispatch registry (routes OFX/QFX, CSV/TSV, and future PDF parsers)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from .broker_csv_ofx import parse_broker_or_bank_csv, parse_ofx_qfx_statement

TEXT_STATEMENT_EXTENSIONS = {".csv", ".tsv", ".txt"}


def _is_binary_file(path: Path) -> bool:
    """Return True if the file header contains NUL bytes or ZIP/PDF binary magic signatures."""
    try:
        head = path.read_bytes()[:1024]
    except OSError:
        return True
    if b"\x00" in head:
        return True
    if head.startswith((b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff", b"GIF8")):
        return True
    return False


def dispatch_statement_parser(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    mime_type: str = "",
    default_account_id: str | None = None,
    fx_usd_per_eur: float = 1.10,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Dispatch a downloaded statement file to the highest-confidence deterministic parser."""
    suffix = path.suffix.lower()
    mime_l = (mime_type or "").lower()
    hint = (parser_hint or "auto").lower()

    # Never attempt text-based OFX/CSV parsing on binary files (PDF, XLSX, images, ZIP)
    if _is_binary_file(path):
        return None

    # 1. OFX / QFX statements (by extension, MIME, or file header sniff)
    is_ofx = suffix in {".ofx", ".qfx"} or "ofx" in mime_l or "qfx" in mime_l
    if not is_ofx:
        try:
            head = path.read_bytes()[:512].decode("utf-8", errors="ignore").upper()
            if "<OFX>" in head or "OFXHEADER:" in head:
                is_ofx = True
        except OSError:
            pass
    if is_ofx:
        return parse_ofx_qfx_statement(
            path,
            repo,
            document_id=document_id,
            default_account_id=default_account_id,
            fx_usd_per_eur=fx_usd_per_eur,
            conn=conn,
        )

    # 2. Brokerage or bank CSV/TSV statements
    if suffix in TEXT_STATEMENT_EXTENSIONS or "csv" in mime_l or "tab-separated" in mime_l:
        return parse_broker_or_bank_csv(
            path,
            repo,
            document_id=document_id,
            default_account_id=default_account_id,
            fx_usd_per_eur=fx_usd_per_eur,
            conn=conn,
        )

    # 3. Unrecognized formats fall back to `needs_review` queue
    return None
