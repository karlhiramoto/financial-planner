"""Deterministic zero-dependency OOXML (.xlsx) parser for ClickTrade / Saxo reports.

Supports:
- ClickTrade / Saxo Audit Balance Report (`AuditRequest_*.xlsx`, Spanish & English headers):
  extracts exact account cash balance (`Dinero en efectivo` / `Cash`) and updates the masked
  `clicktrade_<tail4>` (or `clicktrade_<tail4>_<ccy>`) account monotonically without clobbering
  newer balances.
- ClickTrade / Saxo Transactions Export (`Transactions_*.xlsx`, Spanish & English headers):
  parses the primary `Transacciones` / `Transactions` summary sheet (lazily skipping
  `_Transacciones` and `Bookings` detail tabs before decompressing them), normalizes Saxo
  MIC symbols to Yahoo Finance tickers, strips IBAN/owner PII, and upserts deduplicated
  brokerage transactions.

Malformed, encrypted, truncated, corrupt-deflate, oversized, or unrecognized `.xlsx` workbooks
return `None` cleanly before any SQLite write so ingestion routes them to `needs_review`.
"""

from __future__ import annotations

import contextlib
import hashlib
import math
import posixpath
import re
import sqlite3
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Generator
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, utc_now_iso
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ..market_data import normalize_ticker_for_yahoo
from ._common import (
    _PLACEHOLDER_CELL_VALUES,
    ISO_DATE_RE,
    _MONTH_ABBR_TO_NUM,
    EU_THOUSANDS_DECIMAL_RE,
    SHORT_EU_COMMA_RE,
    US_THOUSANDS_RE,
    _strip_bounded_edge_currency,
    normalize_date_str,
)
from .broker_csv_ofx import (
    _ensure_import_account,
    _extract_clicktrade_currency_tag,
    _first_header,
    _normalize_header_name,
    extract_statement_date_from_filename,
    format_clicktrade_account_name,
    mask_clicktrade_account_id,
    resolve_clicktrade_institution_id,
)

MAX_XLSX_BYTES = 25 * 1024 * 1024
MAX_XML_ENTRY_BYTES = 15 * 1024 * 1024
MAX_XLSX_TOTAL_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_XLSX_ROWS = 50_000
MAX_XLSX_COLS = 256
MAX_XLSX_SHEETS = 64
MAX_HEADER_SCAN_ROWS = 10

_XLSX_READ_ERRORS = (
    zipfile.BadZipFile,
    ET.ParseError,
    OSError,
    ValueError,
    KeyError,
    RuntimeError,
    NotImplementedError,
    zlib.error,
    EOFError,
    struct.error,
)

_FORBIDDEN_XML_STR_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_CELL_COL_RE = re.compile(r"^([A-Za-z]{1,3})\d+$")
_EXCEL_SERIAL_RE = re.compile(r"^\d+(?:\.\d+)?$")
_DOT_DMY_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.((?:19|20)\d{2})(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?$")
_ANCHORED_NAMED_DMY_RE = re.compile(
    r"^(\d{1,2})[-_\s]+([A-Za-z]{3,4})\.?[-_\s]+((?:19|20)\d{2})(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?$"
)
_ANCHORED_STANDARD_DATE_RE = re.compile(
    r"^(?:(?:19|20)\d{2}(?:[-/]\d{1,2}[-/]\d{1,2}|\d{4})|\d{1,2}[/-]\d{1,2}[/-](?:19|20)\d{2})"
    r"(?:[T\s]\d{1,2}:\d{2}(?::\d{2})?(?:Z)?)?$"
)
_SCIENTIFIC_NUM_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")
_PLAIN_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")
_EU_THOUSANDS_INT_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3})+$")
_MULTI_DOT_EU_THOUSANDS_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3}){2,}$")
_CURRENCY_CODE_RE = re.compile(r"^[A-Z]{3}$")
_FRACTIONAL_SHARES_RE = re.compile(r"\b(?:fracci[oó]n(?:es)?|fractional\s+shares?)\b", re.IGNORECASE)

_STRONG_AUDIT_SIGNATURE_HEADERS: frozenset[str] = frozenset(
    {
        "acumulaciones totales",
        "total accruals",
        "equidad total",
        "productos cotizados (etf, etc, etn)",
        "exchange traded products (etf, etc, etn)",
        "fx options",
        "cfd sobre opciones",
    }
)
_DETAIL_SHEET_NAMES: frozenset[str] = frozenset({"bookings", "reservas", "_transactions", "_transacciones"})
_SUMMARY_ACCOUNT_LABELS: frozenset[str] = frozenset(
    {"total", "totals", "totales", "total general", "grand total", "subtotal", "summary", "resumen"}
)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _strip_edge_currency(
    text: str,
    *,
    allow_sym: bool = True,
    allow_iso: bool = True,
) -> tuple[str, bool, bool]:
    return _strip_bounded_edge_currency(text, allow_percent=False, allow_sym=allow_sym, allow_iso=allow_iso)


def _parse_xlsx_number(raw: str) -> float | None:
    """Strictly parse an XLSX numeric cell (supports scientific notation, US/EU formats, edge currency symbols).

    Handles rounded EU-thousands currency strings like `'25.000 EUR'` / `'-EUR 25.000'` / `'(25.000 EUR)'`
    (requiring a non-zero leading digit so `'0.500 EUR'` remains `0.5`) and multi-dot EU integers like
    `'1.250.000'`. Returns `None` on placeholders, Excel error cells, non-numeric prose, embedded currency
    noise (e.g. `'12EUR34'`), malformed multi-separator strings (e.g. `'1.2.3'`), or non-finite values —
    never silently coercing unparseable text to `0.0`.
    """
    s = (raw or "").strip()
    if not s or s.lower() in _PLACEHOLDER_CELL_VALUES or s.startswith("#"):
        return None
    s, had_sym, had_iso = _strip_edge_currency(s)
    had_ccy = had_sym or had_iso
    negative = False
    if s.startswith("-"):
        negative = True
        s, s2, i2 = _strip_edge_currency(s[1:], allow_sym=not had_sym, allow_iso=not had_iso)
        had_ccy = had_ccy or s2 or i2
    elif s.startswith("+"):
        s, s2, i2 = _strip_edge_currency(s[1:], allow_sym=not had_sym, allow_iso=not had_iso)
        had_ccy = had_ccy or s2 or i2
    elif s.startswith("(") and s.endswith(")"):
        negative = True
        s, s3, i3 = _strip_edge_currency(s[1:-1], allow_sym=not had_sym, allow_iso=not had_iso)
        had_ccy = had_ccy or s3 or i3
    s = s.replace("\u00a0", "").replace(" ", "")
    if not s or s[0] in "+-":
        return None

    if (had_ccy and _EU_THOUSANDS_INT_RE.match(s)) or _MULTI_DOT_EU_THOUSANDS_RE.match(s):
        norm = s.replace(".", "")
    elif _SCIENTIFIC_NUM_RE.match(s) or _PLAIN_DECIMAL_RE.match(s):
        norm = s
    elif EU_THOUSANDS_DECIMAL_RE.match(s):
        norm = s.replace(".", "").replace(",", ".")
    elif US_THOUSANDS_RE.match(s):
        norm = s.replace(",", "")
    elif SHORT_EU_COMMA_RE.match(s) and "." not in s:
        norm = s.replace(",", ".")
    else:
        return None

    try:
        val = float(norm)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    signed = -abs(val) if negative else val
    return 0.0 if abs(signed) < 1e-12 else signed


def _normalize_xlsx_currency(raw_ccy: str, raw_acct: str) -> str:
    cand = (raw_ccy or "").strip().upper()
    if _CURRENCY_CODE_RE.match(cand):
        return cand
    return _extract_clicktrade_currency_tag(raw_acct) or "EUR"


def _decode_xml_for_safety_scan(raw: bytes) -> str:
    """Decode XML bytes (UTF-8 / UTF-16LE / UTF-16BE) so DOCTYPE/ENTITY cannot hide behind UTF-16."""
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"<\x00\x00\x00", b"\x00\x00\x00<")):
        raise ValueError("Unsupported UTF-32 XML encoding in XLSX.")
    if raw.startswith(b"\xff\xfe"):
        decoded = raw.decode("utf-16-le", errors="replace")
    elif raw.startswith(b"\xfe\xff"):
        decoded = raw.decode("utf-16-be", errors="replace")
    elif b"\x00" in raw[:256]:
        if raw.startswith(b"<\x00"):
            decoded = raw.decode("utf-16-le", errors="replace")
        elif raw.startswith(b"\x00<"):
            decoded = raw.decode("utf-16-be", errors="replace")
        else:
            raise ValueError("Unexpected NUL byte in XLSX XML payload.")
    else:
        decoded = raw.decode("utf-8", errors="replace")
    if "\x00" in decoded:
        raise ValueError("Unexpected NUL character in decoded XLSX XML.")
    return decoded


def _read_zip_xml_bounded(
    zf: zipfile.ZipFile,
    entry_name: str,
    total_read_counter: list[int],
) -> ET.Element | None:
    try:
        info = zf.getinfo(entry_name)
    except KeyError:
        return None
    remaining = MAX_XLSX_TOTAL_UNCOMPRESSED_BYTES - total_read_counter[0]
    if remaining <= 0:
        raise ValueError("XLSX uncompressed XML total exceeds safety limit.")
    if info.file_size > MAX_XML_ENTRY_BYTES or info.file_size > remaining:
        raise ValueError(f"XLSX XML entry '{entry_name}' exceeds uncompressed size limit.")
    read_cap = min(MAX_XML_ENTRY_BYTES, remaining)
    with zf.open(info, "r") as fh:
        raw = fh.read(read_cap + 1)
    if len(raw) > read_cap:
        raise ValueError(f"XLSX XML entry '{entry_name}' exceeded read bound.")
    total_read_counter[0] += len(raw)
    decoded_scan = _decode_xml_for_safety_scan(raw)
    if _FORBIDDEN_XML_STR_RE.search(decoded_scan):
        raise ValueError("Rejected XML containing DOCTYPE or ENTITY declaration.")
    return ET.fromstring(raw)  # noqa: S314


def _resolve_workbook_target(raw_target: str) -> str | None:
    cleaned = raw_target.strip().replace("\\", "/")
    if not cleaned:
        return None
    if cleaned.startswith("/"):
        normalized = posixpath.normpath(cleaned.lstrip("/"))
    else:
        normalized = posixpath.normpath(posixpath.join("xl", cleaned))
    if normalized.startswith("..") or "/../" in f"/{normalized}/":
        return None
    return normalized


def _parse_shared_strings(zf: zipfile.ZipFile, total_read_counter: list[int]) -> list[str]:
    root = _read_zip_xml_bounded(zf, "xl/sharedStrings.xml", total_read_counter)
    if root is None:
        return []
    strings: list[str] = []
    for child in root:
        if _local_name(child.tag) != "si":
            continue
        parts: list[str] = []
        # Collect direct <t> and rich-text <r>/<t> runs only, skipping <rPh> phonetic ruby runs
        for sub in child:
            sub_name = _local_name(sub.tag)
            if sub_name == "t" and sub.text:
                parts.append(sub.text)
            elif sub_name == "r":
                for run_child in sub:
                    if _local_name(run_child.tag) == "t" and run_child.text:
                        parts.append(run_child.text)
        strings.append("".join(parts))
    return strings


def _extract_cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = (cell.attrib.get("t") or "").strip()
    if cell_type == "inlineStr":
        parts: list[str] = []
        for sub in cell:
            if _local_name(sub.tag) != "is":
                continue
            for is_child in sub:
                name = _local_name(is_child.tag)
                if name == "t" and is_child.text:
                    parts.append(is_child.text)
                elif name == "r":
                    for run_child in is_child:
                        if _local_name(run_child.tag) == "t" and run_child.text:
                            parts.append(run_child.text)
        return "".join(parts).strip()

    val_text: str | None = None
    for child in cell:
        if _local_name(child.tag) == "v":
            val_text = child.text
            break
    if val_text is None:
        return ""
    if cell_type == "s":
        try:
            idx = int(val_text)
            return shared_strings[idx].strip() if 0 <= idx < len(shared_strings) else ""
        except ValueError:
            return ""
    if cell_type == "b":
        return "TRUE" if val_text == "1" else "FALSE"
    return val_text.strip()


def _extract_sheet_rows(
    sheet_root: ET.Element,
    shared_strings: list[str],
) -> list[list[str]]:
    sheet_data: ET.Element | None = None
    for child in sheet_root:
        if _local_name(child.tag) == "sheetData":
            sheet_data = child
            break
    if sheet_data is None:
        return []

    rows: list[list[str]] = []
    for row_el in sheet_data:
        if _local_name(row_el.tag) != "row":
            continue
        if len(rows) >= MAX_XLSX_ROWS:
            raise ValueError(f"XLSX worksheet exceeds row limit ({MAX_XLSX_ROWS}).")
        row_cells: dict[int, str] = {}
        next_col = 0
        for cell in row_el:
            if _local_name(cell.tag) != "c":
                continue
            ref = (cell.attrib.get("r") or "").strip()
            if ref:
                m_col = _CELL_COL_RE.match(ref)
                if not m_col:
                    raise ValueError(f"Invalid or out-of-range XLSX cell reference '{ref}'.")
                col_idx = _col_letters_to_index(m_col.group(1))
            else:
                col_idx = next_col
            if col_idx < 0 or col_idx >= MAX_XLSX_COLS:
                raise ValueError(f"XLSX column index {col_idx} exceeds limit ({MAX_XLSX_COLS}).")
            next_col = col_idx + 1
            row_cells[col_idx] = _extract_cell_text(cell, shared_strings)
        if not row_cells:
            continue
        width = max(row_cells.keys()) + 1
        row_list = [row_cells.get(i, "") for i in range(width)]
        if any(row_list):
            rows.append(row_list)
    return rows


def _is_ignored_detail_sheet(sheet_name: str) -> bool:
    cleaned = sheet_name.strip()
    return cleaned.startswith("_") or cleaned.lower() in _DETAIL_SHEET_NAMES


def _iter_xlsx_sheets_lazy(path: Path) -> Generator[tuple[bool, str, list[list[str]]], None, None]:
    """Lazily yield `(date1904, sheet_name, rows)`, skipping ignored detail tabs before decompression."""
    if path.stat().st_size > MAX_XLSX_BYTES:
        raise ValueError("XLSX file exceeds maximum supported size.")
    total_read = [0]
    with zipfile.ZipFile(path, "r") as zf:
        wb_root = _read_zip_xml_bounded(zf, "xl/workbook.xml", total_read)
        rels_root = _read_zip_xml_bounded(zf, "xl/_rels/workbook.xml.rels", total_read)
        if wb_root is None or rels_root is None:
            return

        date1904 = False
        for elem in wb_root.iter():
            if _local_name(elem.tag) == "workbookPr":
                raw_1904 = (elem.attrib.get("date1904") or "").strip().lower()
                date1904 = raw_1904 in {"1", "true"}
                break

        rel_map: dict[str, str] = {}
        for rel in rels_root:
            if _local_name(rel.tag) != "Relationship":
                continue
            rid = rel.attrib.get("Id")
            target = rel.attrib.get("Target")
            if rid and target:
                resolved = _resolve_workbook_target(target)
                if resolved:
                    rel_map[rid] = resolved

        shared_strings = _parse_shared_strings(zf, total_read)
        seen_targets: set[str] = set()
        sheets_inspected = 0
        for elem in wb_root.iter():
            if _local_name(elem.tag) != "sheet":
                continue
            name = (elem.attrib.get("name") or "").strip()
            if _is_ignored_detail_sheet(name):
                continue
            rid = None
            for attr_k, attr_v in elem.attrib.items():
                if _local_name(attr_k) == "id":
                    rid = attr_v
                    break
            if not rid or rid not in rel_map:
                continue
            target = rel_map[rid]
            if target in seen_targets:
                continue
            seen_targets.add(target)
            sheets_inspected += 1
            if sheets_inspected > MAX_XLSX_SHEETS:
                raise ValueError(f"XLSX workbook exceeds maximum supported sheets ({MAX_XLSX_SHEETS}).")
            sheet_root = _read_zip_xml_bounded(zf, target, total_read)
            if sheet_root is None:
                continue
            yield date1904, name, _extract_sheet_rows(sheet_root, shared_strings)


def _validate_iso_calendar_date(iso_str: str) -> str | None:
    if not ISO_DATE_RE.match(iso_str):
        return None
    try:
        return date.fromisoformat(iso_str).isoformat()
    except ValueError:
        return None


def _parse_clicktrade_xlsx_date(raw: str, *, date1904: bool = False) -> str | None:
    cleaned = (raw or "").strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_CELL_VALUES or cleaned.startswith("#"):
        return None
    if _EXCEL_SERIAL_RE.match(cleaned):
        num = float(cleaned)
        # Only treat plausible Excel serial numbers (1..100000) as serial dates;
        # compact YYYYMMDD strings (e.g. "20261102") fall through to anchored date parsing.
        if 1.0 <= num <= 100_000.0:
            base = date(1904, 1, 1) if date1904 else date(1899, 12, 30)
            try:
                dt = base + timedelta(days=int(num))
            except OverflowError:
                return None
            return dt.isoformat() if 1990 <= dt.year <= 2099 else None
    m_dot = _DOT_DMY_DATE_RE.match(cleaned)
    if m_dot:
        try:
            return date(int(m_dot.group(3)), int(m_dot.group(2)), int(m_dot.group(1))).isoformat()
        except ValueError:
            return None
    m_named = _ANCHORED_NAMED_DMY_RE.match(cleaned)
    if m_named:
        mo = _MONTH_ABBR_TO_NUM.get(m_named.group(2).lower())
        if mo is not None:
            try:
                return date(int(m_named.group(3)), mo, int(m_named.group(1))).isoformat()
            except ValueError:
                return None
        return None
    if not _ANCHORED_STANDARD_DATE_RE.match(cleaned):
        return None
    norm = normalize_date_str(cleaned, day_first=True)
    return _validate_iso_calendar_date(norm)


def _is_known_clicktrade_header_row(row_norm_set: set[str]) -> bool:
    has_acct = bool(row_norm_set & {"id de cuenta", "account id", "cuenta", "account"})
    if not has_acct:
        return False
    has_audit = bool(row_norm_set & {"divisa de la cuenta", "account currency", "divisa", "currency"}) and bool(
        row_norm_set & {"dinero en efectivo", "cash balance", "cash", "efectivo"}
    )
    has_tx = (
        bool(row_norm_set & {"fecha de transacción", "fecha de transaccion", "trade date", "transaction date"})
        and bool(row_norm_set & {"tipo de transacción", "tipo de transaccion", "transaction type"})
        and bool(row_norm_set & {"evento", "event"})
        and bool(row_norm_set & {"importe liquidado", "booked amount"})
    )
    return has_audit or has_tx


def _rows_to_dicts(rows: list[list[str]]) -> tuple[dict[str, str], list[dict[str, str]]]:
    if len(rows) < 2:
        return {}, []
    header_idx = 0
    for idx, candidate in enumerate(rows[:MAX_HEADER_SCAN_ROWS]):
        cand_set = {_normalize_header_name(c) for c in candidate if c and c.strip()}
        if _is_known_clicktrade_header_row(cand_set):
            header_idx = idx
            break
    if header_idx + 1 >= len(rows):
        return {}, []

    raw_headers = rows[header_idx]
    headers_norm: dict[str, str] = {}
    col_keys: list[str] = []
    for idx, raw_h in enumerate(raw_headers):
        norm_h = _normalize_header_name(raw_h)
        if not norm_h:
            key = f"__col_{idx}"
        elif norm_h not in headers_norm:
            key = norm_h
            headers_norm[norm_h] = key
        else:
            # Preserve first-column-wins semantics so duplicate headers (e.g. second "Divisa") never clobber column 1
            key = f"{norm_h}__dup_{idx}"
        col_keys.append(key)

    dict_rows: list[dict[str, str]] = []
    for row in rows[header_idx + 1 :]:
        item: dict[str, str] = {}
        for idx, key in enumerate(col_keys):
            item[key] = row[idx].strip() if idx < len(row) else ""
        if any(item.values()):
            dict_rows.append(item)
    return headers_norm, dict_rows


def _map_clicktrade_tx_type(tx_type_raw: str, event_raw: str, amount: float) -> tuple[str, str]:
    tt = (tx_type_raw or "").strip().lower()
    ev = (event_raw or "").strip().lower()

    if any(k in tt for k in ("operar", "operación", "operacion", "trade")):
        if any(k in ev for k in ("venta", "sell", "sold")):
            return "sell", "Investment"
        if any(k in ev for k in ("compra", "buy", "bought")):
            return "buy", "Investment"
        return ("sell" if amount > 0 else "buy"), "Investment"

    if any(k in tt for k in ("acción corporativa", "accion corporativa", "corporate action")):
        if any(k in ev for k in ("retención", "retencion", "impuesto", "withholding", "tax")):
            return "tax", "Taxes"
        if any(k in ev for k in ("dividendo", "dividend")):
            return "dividend", "Dividends"
        if any(k in ev for k in ("cash in lieu", "efectivo en lugar")) or _FRACTIONAL_SHARES_RE.search(ev):
            return "sell", "Investment"
        # Neutral non-cashflow type so merger cash / return of capital / reorganizations neither inflate
        # dividend income nor distort Modified Dietz TWR/XIRR external cashflows or spending transfer dedup.
        return "corporate_action", "Investment"

    if any(k in tt for k in ("transferencia de efectivo", "cash transfer", "funding")):
        if any(k in ev for k in ("retirada", "withdrawal", "withdraw")):
            return "withdrawal", "Transfer"
        if any(k in ev for k in ("depósito", "deposito", "deposit")):
            return "deposit", "Transfer"
        return ("deposit" if amount >= 0 else "withdrawal"), "Transfer"

    if any(k in tt for k in ("interés", "interes", "interest")) or any(
        k in ev for k in ("interés", "interes", "interest")
    ):
        return "interest", "Interest"

    if any(k in tt for k in ("comisión", "comision", "fee", "custody", "mantenimiento")) or any(
        k in ev for k in ("comisión", "comision", "fee", "custody")
    ):
        return "fee", "Investment"

    if any(k in tt for k in ("impuesto", "tax", "retención", "retencion")) or any(
        k in ev for k in ("impuesto", "tax", "retención", "retencion")
    ):
        return "tax", "Taxes"

    return "other", "Uncategorized"


def _resolve_clicktrade_account_id(raw_acct: str, default_account_id: str | None) -> str:
    """Prefer masked per-row ClickTrade account ID over fallback manifest account/institution ID."""
    masked = mask_clicktrade_account_id(raw_acct) if raw_acct else ""
    return masked or default_account_id or "clicktrade_account"


def _parse_audit_balance_sheet(
    sheet_name: str,
    headers: dict[str, str],
    rows: list[dict[str, str]],
    *,
    path: Path,
    repo: LedgerRepository,
    default_account_id: str | None,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    acct_col = _first_header(headers, ("id de cuenta", "account id", "cuenta", "account"))
    ccy_col = _first_header(headers, ("divisa de la cuenta", "account currency", "divisa", "currency"))
    cash_col = _first_header(headers, ("dinero en efectivo", "cash balance", "cash", "efectivo"))
    if not (acct_col and ccy_col and cash_col):
        return None

    sheet_l = sheet_name.lower()
    header_keys = set(headers.keys())
    has_english_audit_pair = (
        "total equity" in header_keys
        and "account id" in header_keys
        and "account currency" in header_keys
    )
    has_signature = (
        bool(header_keys & _STRONG_AUDIT_SIGNATURE_HEADERS)
        or has_english_audit_pair
        or sheet_l.startswith("solicitud de auditor")
        or sheet_l.startswith("audit request")
    )
    if not has_signature:
        return None

    as_of = extract_statement_date_from_filename(path.name) or utc_now_iso()[:10]
    target_inst_id = resolve_clicktrade_institution_id(repo, path, conn=conn)

    cash_by_account: dict[str, float] = {}
    meta_by_account: dict[str, tuple[str, str]] = {}
    warnings: list[str] = []
    for row in rows:
        raw_acct = row.get(acct_col, "").strip()
        raw_cash = row.get(cash_col, "").strip()
        if (
            not raw_acct
            or raw_acct.lower() in _PLACEHOLDER_CELL_VALUES
            or raw_acct.lower() in _SUMMARY_ACCOUNT_LABELS
            or raw_acct.startswith("#")
        ):
            continue
        cash_bal = _parse_xlsx_number(raw_cash)
        if cash_bal is None:
            continue
        acc_id = _resolve_clicktrade_account_id(raw_acct, default_account_id)
        ccy = _normalize_xlsx_currency(row.get(ccy_col, ""), raw_acct)
        if acc_id in meta_by_account and meta_by_account[acc_id][1] != ccy:
            warnings.append(
                f"Skipped duplicate audit row for '{acc_id}' with mismatched currency '{ccy}' "
                f"(expected '{meta_by_account[acc_id][1]}')."
            )
            continue
        meta_by_account.setdefault(acc_id, (raw_acct, ccy))
        cash_by_account[acc_id] = cash_by_account.get(acc_id, 0.0) + cash_bal

    if not cash_by_account:
        return None

    accounts_seen: list[str] = []
    for acc_id, total_cash in cash_by_account.items():
        raw_acct, ccy = meta_by_account[acc_id]
        warn = _ensure_import_account(
            repo,
            acc_id,
            name=format_clicktrade_account_name(raw_acct, acc_id),
            account_type="taxable",
            tax_bucket="taxable",
            currency=ccy,
            balance_local=round(total_cash, 2) + 0.0,
            balance_as_of=as_of,
            target_institution_id=target_inst_id,
            conn=conn,
        )
        if warn:
            warnings.append(warn)
        accounts_seen.append(acc_id)

    summary: dict[str, Any] = {
        "record_type": "account_balances",
        "profile": "clicktrade_xlsx",
        "accounts": sorted(set(accounts_seen)),
        "cash_accounts_updated": len(set(accounts_seen)),
        "as_of_date": as_of,
    }
    if warnings:
        summary["warnings"] = warnings
    return "clicktrade_xlsx", summary


def _parse_transactions_sheet(
    sheet_name: str,
    headers: dict[str, str],
    rows: list[dict[str, str]],
    *,
    path: Path,
    repo: LedgerRepository,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    date1904: bool,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    if _is_ignored_detail_sheet(sheet_name):
        return None

    date_col = _first_header(
        headers,
        ("fecha de transacción", "fecha de transaccion", "trade date", "transaction date"),
    )
    acct_col = _first_header(headers, ("id de cuenta", "account id", "cuenta", "account"))
    type_col = _first_header(headers, ("tipo de transacción", "tipo de transaccion", "transaction type"))
    event_col = _first_header(headers, ("evento", "event"))
    amt_col = _first_header(headers, ("importe liquidado", "booked amount"))
    if not (date_col and acct_col and type_col and event_col and amt_col):
        return None

    # Prefer explicit account settlement currency headers ahead of generic "Divisa"/"Currency"
    # so multi-currency trades settled in account currency are never misbooked in instrument currency.
    acct_ccy_col = _first_header(headers, ("divisa de la cuenta", "account currency"))
    generic_ccy_col = _first_header(headers, ("divisa", "currency"))
    sym_col = _first_header(
        headers,
        ("símbolo del instrumento", "simbolo del instrumento", "instrument symbol", "symbol"),
    )
    inst_col = _first_header(
        headers,
        ("instrumento", "instrument", "descripción del instrumento", "instrument description"),
    )
    tx_id_col = _first_header(
        headers,
        ("id de transacción", "id de transaccion", "trade id", "transaction id"),
    )
    bk_rec_col = _first_header(headers, ("bk record id",))
    booking_id_col = _first_header(headers, ("booking id",))
    ca_id_col = _first_header(
        headers,
        ("id de acción corporativa", "id de accion corporativa", "corporate action id"),
    )
    qty_col = _first_header(headers, ("cantidad", "quantity", "unidades", "shares"))

    target_inst_id = resolve_clicktrade_institution_id(repo, path, conn=conn)

    ensured_accounts: set[str] = set()
    db_acct_ccy: dict[str, str] = {
        str(a["id"]): str(a["currency"]).strip().upper()
        for a in repo.list_accounts(active_only=False, conn=conn)
        if _CURRENCY_CODE_RE.match(str(a.get("currency") or "").strip().upper())
    }
    # Pre-scan explicit account-currency cells separately from existing DB currencies so row ordering
    # never leaves a blank row-1 `Divisa de la cuenta` stuck on stale DB or instrument currency.
    file_explicit_acct_ccy: dict[str, str] = {}
    if acct_ccy_col:
        for scan_row in rows:
            if not _parse_clicktrade_xlsx_date(scan_row.get(date_col, ""), date1904=date1904):
                continue
            scan_raw_acct = scan_row.get(acct_col, "").strip()
            if scan_raw_acct.lower() in _SUMMARY_ACCOUNT_LABELS or scan_raw_acct.startswith("#"):
                continue
            if scan_raw_acct.lower() in _PLACEHOLDER_CELL_VALUES:
                scan_raw_acct = ""
            if not scan_raw_acct and not default_account_id:
                continue
            if (
                scan_row.get(type_col, "").strip().lower() in _SUMMARY_ACCOUNT_LABELS
                or scan_row.get(event_col, "").strip().lower() in _SUMMARY_ACCOUNT_LABELS
            ):
                continue
            if _parse_xlsx_number(scan_row.get(amt_col, "").strip()) is None:
                continue
            scan_ccy = scan_row.get(acct_ccy_col, "").strip().upper()
            if _CURRENCY_CODE_RE.match(scan_ccy):
                scan_acc_id = _resolve_clicktrade_account_id(scan_raw_acct, default_account_id)
                file_explicit_acct_ccy.setdefault(scan_acc_id, scan_ccy)
    warnings: list[str] = []
    seen_sigs: dict[tuple[str, str, str, str, str, str], int] = {}
    count = 0

    for row in rows:
        dt = _parse_clicktrade_xlsx_date(row.get(date_col, ""), date1904=date1904)
        if not dt:
            continue
        raw_acct = row.get(acct_col, "").strip()
        if raw_acct.lower() in _SUMMARY_ACCOUNT_LABELS or raw_acct.startswith("#"):
            continue
        if raw_acct.lower() in _PLACEHOLDER_CELL_VALUES:
            raw_acct = ""
        if not raw_acct and not default_account_id:
            continue
        tx_type_raw = row.get(type_col, "").strip()
        event_raw = row.get(event_col, "").strip()
        if (
            tx_type_raw.lower() in _SUMMARY_ACCOUNT_LABELS
            or event_raw.lower() in _SUMMARY_ACCOUNT_LABELS
        ):
            continue
        raw_amt = row.get(amt_col, "").strip()
        amt = _parse_xlsx_number(raw_amt)
        if amt is None:
            continue
        amt_rounded = round(amt, 2) + 0.0

        acc_id = _resolve_clicktrade_account_id(raw_acct, default_account_id)
        acct_ccy_raw = row.get(acct_ccy_col, "") if acct_ccy_col else ""
        generic_ccy_raw = row.get(generic_ccy_col, "") if generic_ccy_col else ""
        # Prefer explicit account settlement currency (row -> sub-account tag -> file pre-scan -> existing DB)
        # before falling back to generic Divisa/Currency.
        has_explicit_acct_ccy = bool(acct_ccy_col and _CURRENCY_CODE_RE.match(acct_ccy_raw.strip().upper()))
        sub_acct_ccy = _extract_clicktrade_currency_tag(raw_acct)
        generic_ccy_clean = generic_ccy_raw.strip().upper()
        has_valid_generic_ccy = bool(generic_ccy_col and _CURRENCY_CODE_RE.match(generic_ccy_clean))
        if has_explicit_acct_ccy:
            ccy = acct_ccy_raw.strip().upper()
        elif acct_ccy_col and sub_acct_ccy:
            ccy = sub_acct_ccy
        elif acct_ccy_col and acc_id in file_explicit_acct_ccy:
            ccy = file_explicit_acct_ccy[acc_id]
        elif acct_ccy_col and acc_id in db_acct_ccy:
            ccy = db_acct_ccy[acc_id]
        elif has_valid_generic_ccy:
            ccy = generic_ccy_clean
        elif sub_acct_ccy:
            ccy = sub_acct_ccy
        elif acc_id in db_acct_ccy:
            ccy = db_acct_ccy[acc_id]
        else:
            ccy = "EUR"

        if acc_id not in ensured_accounts:
            warn = _ensure_import_account(
                repo,
                acc_id,
                name=format_clicktrade_account_name(raw_acct, acc_id),
                account_type="taxable",
                tax_bucket="taxable",
                currency=ccy,
                balance_local=None,
                preserve_existing_currency=not (has_explicit_acct_ccy or acc_id in file_explicit_acct_ccy),
                target_institution_id=target_inst_id,
                conn=conn,
            )
            if warn:
                warnings.append(warn)
            ensured_accounts.add(acc_id)
            db_acct_ccy.setdefault(acc_id, ccy)

        raw_sym = row.get(sym_col, "").strip() if sym_col else ""
        if raw_sym.lower() in _PLACEHOLDER_CELL_VALUES:
            raw_sym = ""
        norm_sym = normalize_ticker_for_yahoo(raw_sym) if raw_sym else ""
        instrument = row.get(inst_col, "").strip() if inst_col else ""
        if instrument.lower() in _PLACEHOLDER_CELL_VALUES:
            instrument = ""

        tx_type, category = _map_clicktrade_tx_type(tx_type_raw, event_raw, amt)
        amt_usd, _ = repo.convert_to_usd(amt, ccy)
        amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd

        merchant = norm_sym or instrument or event_raw or tx_type_raw or "ClickTrade"
        if instrument and norm_sym:
            description = f"{event_raw or tx_type_raw} - {instrument} ({norm_sym})"
        elif instrument:
            description = f"{event_raw or tx_type_raw} - {instrument}"
        elif norm_sym:
            description = f"{event_raw or tx_type_raw} ({norm_sym})"
        else:
            description = event_raw or tx_type_raw or "ClickTrade Transaction"

        stable_ref = "|".join(
            [
                row.get(tx_id_col, "").strip() if tx_id_col else "",
                row.get(bk_rec_col, "").strip() if bk_rec_col else "",
                row.get(booking_id_col, "").strip() if booking_id_col else "",
                row.get(ca_id_col, "").strip() if ca_id_col else "",
            ]
        )
        sig = (acc_id, dt, stable_ref, f"{amt_rounded:.2f}", event_raw.lower(), norm_sym.lower())
        occ = seen_sigs.get(sig, 0) + 1
        seen_sigs[sig] = occ
        ext_hash = hashlib.sha256(f"clicktrade_xlsx:{sig}:{occ}".encode("utf-8")).hexdigest()[:24]

        raw_qty_val = _parse_xlsx_number(row.get(qty_col, "").strip()) if qty_col else None
        tx_qty = abs(raw_qty_val) if (raw_qty_val is not None and abs(raw_qty_val) > 1e-9 and tx_type in {"buy", "sell"}) else None
        repo.upsert_transaction(
            {
                "account_id": acc_id,
                "external_tx_id": f"ct_{ext_hash}",
                "booking_date": dt,
                "amount_local": amt_rounded,
                "currency": ccy,
                "amount_usd": round(amt_usd, 2) + 0.0,
                "amount_eur": round(amt_eur, 2) + 0.0,
                "merchant": merchant,
                "description": description,
                "category": category,
                "tx_type": tx_type,
                "normalized_ticker": norm_sym or None,
                "quantity": tx_qty,
                "source": "clicktrade_xlsx",
                "source_document_id": document_id,
            },
            conn=conn,
        )
        count += 1

    if count == 0:
        return None
    summary: dict[str, Any] = {
        "record_type": "brokerage_transactions",
        "profile": "clicktrade_xlsx",
        "accounts": sorted(ensured_accounts),
        "transactions_ingested": count,
    }
    if warnings:
        summary["warnings"] = warnings
    return "clicktrade_xlsx", summary


def parse_clicktrade_xlsx(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse supported ClickTrade / Saxo `.xlsx` Audit Balance or Transactions workbooks."""
    with contextlib.closing(_iter_xlsx_sheets_lazy(path)) as sheet_iter:
        while True:
            try:
                date1904, sheet_name, rows = next(sheet_iter)
                headers, dict_rows = _rows_to_dicts(rows)
            except StopIteration:
                return None
            except _XLSX_READ_ERRORS:
                return None

            if not headers or not dict_rows:
                continue

            # DB writes execute outside the ZIP/XML read error handler so unexpected DB failures roll back atomically
            audit_res = _parse_audit_balance_sheet(
                sheet_name,
                headers,
                dict_rows,
                path=path,
                repo=repo,
                default_account_id=default_account_id,
                conn=conn,
            )
            if audit_res is not None:
                return audit_res

            tx_res = _parse_transactions_sheet(
                sheet_name,
                headers,
                dict_rows,
                path=path,
                repo=repo,
                document_id=document_id,
                default_account_id=default_account_id,
                fx_usd_per_eur=fx_usd_per_eur,
                date1904=date1904,
                conn=conn,
            )
            if tx_res is not None:
                return tx_res
