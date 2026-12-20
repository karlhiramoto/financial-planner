"""Statement parser dispatch registry (routes AppFolio, Propertyware, Tax/Mortgage, HOA, OFX/QFX, XLSX, and CSV/TSV parsers)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from .appfolio_pdf import parse_appfolio_owner_pdf
from .bankofamerica_csv import parse_bankofamerica_csv
from .broker_csv_ofx import parse_broker_or_bank_csv, parse_ofx_qfx_statement
from .clicktrade_xlsx import parse_clicktrade_xlsx
from .guideline import parse_guideline_csv, parse_guideline_statement_pdf
from .ibkr_statement import parse_ibkr_activity_csv, parse_ibkr_flex_xml_file
from .mortgage_tax_pdf import parse_mortgage_or_tax_pdf
from .property_statements import (
    parse_hoa_statement_csv,
    parse_hoa_statement_pdf,
    parse_mortgage_payment_csv,
    parse_pm_owner_csv,
)
from .propertyware_pdf import parse_propertyware_owner_pdf
from .santander_pension_pdf import parse_santander_pension_pdf
from .schwab_eac import parse_schwab_eac_csv, parse_schwab_eac_pdf

TEXT_STATEMENT_EXTENSIONS = {".csv", ".tsv", ".txt"}
XLSX_MIME_MARKER = "spreadsheetml.sheet"


def _read_header_bytes(path: Path, max_bytes: int) -> bytes:
    """Read at most `max_bytes` from `path` without loading the full file into memory."""
    with path.open("rb") as fh:
        return fh.read(max_bytes)


def _is_pdf_file(path: Path, suffix: str, mime_l: str) -> bool:
    """Return True if the file is a PDF by extension, MIME type, or magic header."""
    if suffix == ".pdf" or "pdf" in mime_l:
        return True
    try:
        return _read_header_bytes(path, 5) == b"%PDF-"
    except OSError:
        return False


def _is_xlsx_file(suffix: str, mime_l: str) -> bool:
    """Return True if the file looks like an OOXML `.xlsx` spreadsheet workbook."""
    return suffix == ".xlsx" or XLSX_MIME_MARKER in mime_l


def _is_binary_file(path: Path) -> bool:
    """Return True if the file header contains NUL bytes or ZIP/PDF binary magic signatures."""
    try:
        head = _read_header_bytes(path, 1024)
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
    default_property_id: str | None = None,
    portal_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Dispatch a downloaded statement file to the highest-confidence deterministic parser."""
    suffix = path.suffix.lower()
    mime_l = (mime_type or "").lower()
    hint = (parser_hint or "auto").lower()

    # 1. PDF statements (AppFolio, Propertyware, 1099/1098, Mortgage, HOA)
    if _is_pdf_file(path, suffix, mime_l):
        if hint == "appfolio_pdf":
            return parse_appfolio_owner_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint == "propertyware_pdf":
            return parse_propertyware_owner_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"mortgage_pdf", "tax_doc_pdf"}:
            return parse_mortgage_or_tax_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_account_id=default_account_id,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint == "hoa_statement":
            return parse_hoa_statement_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                conn=conn,
            )
        if hint in {"guideline", "guideline_pdf"}:
            return parse_guideline_statement_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"santander_pension_pdf", "santander_pension"}:
            return parse_santander_pension_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"schwab_eac", "schwab_eac_pdf"}:
            return parse_schwab_eac_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        pdf_parsers = (
            lambda: parse_propertyware_owner_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
            lambda: parse_appfolio_owner_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
            lambda: parse_mortgage_or_tax_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_account_id=default_account_id,
                default_property_id=default_property_id,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
            lambda: parse_hoa_statement_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                conn=conn,
            ),
            lambda: parse_guideline_statement_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
            lambda: parse_santander_pension_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                portal_id=portal_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
            lambda: parse_schwab_eac_pdf(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            ),
        )
        for parser_fn in pdf_parsers:
            result = parser_fn()
            if result is not None:
                return result
        return None

    # 1.5. Supported OOXML spreadsheet statements (ClickTrade / Saxo .xlsx)
    if _is_xlsx_file(suffix, mime_l):
        return parse_clicktrade_xlsx(
            path,
            repo,
            document_id=document_id,
            default_account_id=default_account_id,
            fx_usd_per_eur=fx_usd_per_eur,
            conn=conn,
        )

    # Never attempt text-based OFX/CSV parsing on binary files (other ZIPs, images, etc.)
    if _is_binary_file(path):
        return None

    # 2. OFX / QFX statements (by extension, MIME, or file header sniff)
    is_ofx = suffix in {".ofx", ".qfx"} or "ofx" in mime_l or "qfx" in mime_l
    if not is_ofx:
        try:
            head = _read_header_bytes(path, 512).decode("utf-8", errors="ignore").upper()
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

    # 2.5. IBKR Flex Query XML statements
    is_xml = suffix == ".xml" or "xml" in mime_l
    if not is_xml:
        try:
            head_xml = _read_header_bytes(path, 512).decode("utf-8", errors="ignore")
            if "<FlexQueryResponse" in head_xml or "<FlexStatement" in head_xml:
                is_xml = True
        except OSError:
            pass
    if is_xml:
        ibkr_xml_res = parse_ibkr_flex_xml_file(
            path,
            repo,
            document_id=document_id,
            fx_usd_per_eur=fx_usd_per_eur,
            conn=conn,
        )
        if ibkr_xml_res is not None:
            return ibkr_xml_res

    # 3. Specialized Real Estate CSVs (Mortgage Payment History, PM Owner Statements, HOA Ledgers)
    #    followed by Brokerage / Bank CSV/TSV statements
    if suffix in TEXT_STATEMENT_EXTENSIONS or "csv" in mime_l or "tab-separated" in mime_l:
        if hint == "hoa_statement":
            return parse_hoa_statement_csv(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                conn=conn,
            )
        if hint in {"mortgage_pdf", "mortgage_csv"}:
            return parse_mortgage_payment_csv(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                conn=conn,
            )
        if hint in {"appfolio_pdf", "propertyware_pdf"}:
            return parse_pm_owner_csv(
                path,
                repo,
                document_id=document_id,
                parser_hint=hint,
                default_property_id=default_property_id,
                portal_id=portal_id,
                conn=conn,
            )
        if hint in {"guideline", "guideline_csv"}:
            return parse_guideline_csv(
                path,
                repo,
                document_id=document_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"schwab_eac", "schwab_eac_csv"}:
            return parse_schwab_eac_csv(
                path,
                repo,
                document_id=document_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"bankofamerica", "bankofamerica_csv", "bofa", "bofa_csv"}:
            return parse_bankofamerica_csv(
                path,
                repo,
                document_id=document_id,
                default_account_id=default_account_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint in {"ibkr_activity_csv", "ibkr_csv"}:
            return parse_ibkr_activity_csv(
                path,
                repo,
                document_id=document_id,
                fx_usd_per_eur=fx_usd_per_eur,
                conn=conn,
            )
        if hint == "auto":
            for re_csv_fn in (
                lambda: parse_ibkr_activity_csv(
                    path,
                    repo,
                    document_id=document_id,
                    fx_usd_per_eur=fx_usd_per_eur,
                    conn=conn,
                ),
                lambda: parse_schwab_eac_csv(
                    path,
                    repo,
                    document_id=document_id,
                    fx_usd_per_eur=fx_usd_per_eur,
                    conn=conn,
                ),
                lambda: parse_bankofamerica_csv(
                    path,
                    repo,
                    document_id=document_id,
                    default_account_id=default_account_id,
                    fx_usd_per_eur=fx_usd_per_eur,
                    conn=conn,
                ),
                lambda: parse_mortgage_payment_csv(
                    path,
                    repo,
                    document_id=document_id,
                    parser_hint=hint,
                    default_property_id=default_property_id,
                    portal_id=portal_id,
                    conn=conn,
                ),
                lambda: parse_pm_owner_csv(
                    path,
                    repo,
                    document_id=document_id,
                    parser_hint=hint,
                    default_property_id=default_property_id,
                    portal_id=portal_id,
                    conn=conn,
                ),
                lambda: parse_hoa_statement_csv(
                    path,
                    repo,
                    document_id=document_id,
                    parser_hint=hint,
                    default_property_id=default_property_id,
                    portal_id=portal_id,
                    conn=conn,
                ),
                lambda: parse_guideline_csv(
                    path,
                    repo,
                    document_id=document_id,
                    fx_usd_per_eur=fx_usd_per_eur,
                    conn=conn,
                ),
            ):
                re_res = re_csv_fn()
                if re_res is not None:
                    return re_res

        return parse_broker_or_bank_csv(
            path,
            repo,
            document_id=document_id,
            default_account_id=default_account_id,
            fx_usd_per_eur=fx_usd_per_eur,
            conn=conn,
        )

    # 4. Unrecognized formats fall back to `needs_review` queue
    return None
