"""Optional strictly read-only one-time Google Sheets bootstrap importer.

Reads exported JSON arrays produced by `gsheets readonly read ... --json`
(strictly confined inside `${PLUGIN_DATA}/imports/`) and seeds historical Net
Worth snapshots, holdings, ticker category overrides (`Setup` tab), and
allocation targets into local SQLite. Contains zero hardcoded user spreadsheet
IDs or account names.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from ..db.repository import LedgerRepository, utc_now_iso
from ..util.currency import DEFAULT_FX_USD_PER_EUR
from ..util.text import CONTROL_CHAR_RE as _CONTROL_CHAR_RE
from ..util.text import sha256_file
from .asset_classification import (
    extract_explicit_source_category,
    extract_generic_raw_asset_class,
    infer_asset_category,
    validate_investment_category_label,
)
from .gdrive_statements import resolve_confined_path
from .market_data import normalize_ticker_for_yahoo
from .statement_parsers.broker_csv_ofx import parse_number

_ROW_INDEX_RE = re.compile(r"^#?\d+\.?$")
_ISO_CURRENCIES: frozenset[str] = frozenset(
    {
        "USD",
        "EUR",
        "GBP",
        "CHF",
        "CAD",
        "JPY",
        "AUD",
        "NZD",
        "SEK",
        "NOK",
        "DKK",
        "HKD",
        "SGD",
        "MXN",
        "BRL",
        "PLN",
        "CZK",
        "$",
        "€",
        "£",
    }
)
_PRIMARY_TICKER_HEADER_TERMS: tuple[str, ...] = (
    "ticker",
    "symbol",
    "stock / etf",
    "código",
    "codigo",
    "símbolo",
    "simbolo",
)
_FALLBACK_TICKER_HEADER_TERMS: tuple[str, ...] = ("security",)
_TICKER_HEADER_TERMS: tuple[str, ...] = _PRIMARY_TICKER_HEADER_TERMS + _FALLBACK_TICKER_HEADER_TERMS
_CATEGORY_HEADER_TERMS: tuple[str, ...] = (
    "investment category",
    "asset category",
    "asset_category",
    "category",
    "asset class",
    "categoría",
    "categoria",
)
_SUMMARY_ROW_LABELS: frozenset[str] = frozenset(
    {
        "total",
        "totals",
        "sum",
        "grand total",
        "portfolio total",
        "account total",
        "positions total",
        "cash",
        "cash & cash investments",
        "cash and cash investments",
    }
)


_SHEET_EDGE_CURRENCY_SYMBOLS: frozenset[str] = frozenset({"$", "€", "£"})
_SHEET_EDGE_CURRENCY_ISO_CODES: frozenset[str] = frozenset(
    code for code in _ISO_CURRENCIES if len(code) == 3 and code.isalpha()
)
_SHEET_NUMBER_SENTINELS: frozenset[str] = frozenset({"-", "--", "–", "—", "N/A", "n/a"})
_NUMERIC_BODY_RE = re.compile(r"^[0-9.,]+(?:[eE][+-]?\d+)?$")
_MULTI_DOT_EU_THOUSANDS_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3}){2,}$")
_EU_THOUSANDS_INT_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3})+$")
_EU_THOUSANDS_DECIMAL_RE = re.compile(r"^[1-9]\d{0,2}(?:\.\d{3})+,\d+$")
_EU_UNAMBIGUOUS_COMMA_RE = re.compile(r"^(?:0,\d+|\d+,(?:\d{1,2}|\d{4,}))$")
_US_THOUSANDS_DECIMAL_RE = re.compile(r"^[1-9]\d{0,2}(?:,\d{3})+\.\d+$")
_MULTI_COMMA_US_THOUSANDS_RE = re.compile(r"^[1-9]\d{0,2}(?:,\d{3}){2,}$")
_EU_TARGET_3DEC_COMMA_RE = re.compile(r"^(?:100|\d{1,2}),\d{3}$")


def _strip_sheet_edge_currency(
    text: str,
    *,
    allow_percent: bool = True,
    allow_sym: bool = True,
    allow_iso: bool = True,
) -> tuple[str, bool, bool, bool, bool, bool]:
    """Strip at most one currency symbol/`US$` token, one ISO code, and one `%` at string edges in O(1) time.

    Returns `(stripped, stripped_sym, stripped_iso, stripped_pct, stripped_eur, stripped_non_eur)`.
    """
    s = text.strip()
    if not s:
        return s, False, False, False, False, False

    used_sym = not allow_sym
    used_iso = not allow_iso
    used_pct = not allow_percent
    stripped_sym = False
    stripped_iso = False
    stripped_pct = False
    stripped_eur = False
    stripped_non_eur = False

    for _ in range(2):
        if not s:
            break
        if not used_sym and not used_iso and len(s) >= 3 and s[:3].upper() == "US$":
            s = s[3:].strip()
            used_sym = True
            used_iso = True
            stripped_sym = True
            stripped_iso = True
            stripped_non_eur = True
        elif not used_sym and s[0] in _SHEET_EDGE_CURRENCY_SYMBOLS:
            ch = s[0]
            s = s[1:].strip()
            used_sym = True
            stripped_sym = True
            if ch == "€":
                stripped_eur = True
            else:
                stripped_non_eur = True
        elif not used_iso and len(s) >= 3 and s[:3].upper() in _SHEET_EDGE_CURRENCY_ISO_CODES:
            code = s[:3].upper()
            s = s[3:].strip()
            used_iso = True
            stripped_iso = True
            if code == "EUR":
                stripped_eur = True
            else:
                stripped_non_eur = True
        else:
            break

    for _ in range(3 if allow_percent else 2):
        if not s:
            break
        if not used_pct and s[-1] == "%":
            s = s[:-1].strip()
            used_pct = True
            stripped_pct = True
        elif not used_sym and not used_iso and len(s) >= 3 and s[-3:].upper() == "US$":
            s = s[:-3].strip()
            used_sym = True
            used_iso = True
            stripped_sym = True
            stripped_iso = True
            stripped_non_eur = True
        elif not used_sym and s[-1] in _SHEET_EDGE_CURRENCY_SYMBOLS:
            ch = s[-1]
            s = s[:-1].strip()
            used_sym = True
            stripped_sym = True
            if ch == "€":
                stripped_eur = True
            else:
                stripped_non_eur = True
        elif not used_iso and len(s) >= 3 and s[-3:].upper() in _SHEET_EDGE_CURRENCY_ISO_CODES:
            code = s[-3:].upper()
            s = s[:-3].strip()
            used_iso = True
            stripped_iso = True
            if code == "EUR":
                stripped_eur = True
            else:
                stripped_non_eur = True
        else:
            break

    return s, stripped_sym, stripped_iso, stripped_pct, stripped_eur, stripped_non_eur


def _unwrap_sheet_number(raw: str) -> tuple[str, bool, bool, bool] | None:
    """Normalize NBSP/NNBSP, strip bounded edge currencies/percent and a single sign or parens.

    Returns `(numeric_body, negative, is_pure_eur_ccy, had_pct)` or `None` on empty,
    sentinel, Sheets error (`#...`), or conflicting-sign inputs.
    """
    s = raw.replace("\u202f", " ").replace("\u00a0", " ").strip()
    if not s or s in _SHEET_NUMBER_SENTINELS or s.startswith("#"):
        return None

    s, had_sym, had_iso, had_pct, had_eur, had_non_eur = _strip_sheet_edge_currency(s)
    if not s:
        return None

    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative = True
        s, _, _, p2, e2, ne2 = _strip_sheet_edge_currency(
            s[1:-1],
            allow_percent=not had_pct,
            allow_sym=not had_sym,
            allow_iso=not had_iso,
        )
        had_pct = had_pct or p2
        had_eur = had_eur or e2
        had_non_eur = had_non_eur or ne2
        if not s or s[0] in "+-()":
            return None
    elif s.startswith("-"):
        negative = True
        s, _, _, p2, e2, ne2 = _strip_sheet_edge_currency(
            s[1:],
            allow_percent=not had_pct,
            allow_sym=not had_sym,
            allow_iso=not had_iso,
        )
        had_pct = had_pct or p2
        had_eur = had_eur or e2
        had_non_eur = had_non_eur or ne2
        if not s or s[0] in "+-()":
            return None
    elif s.startswith("+"):
        s, _, _, p2, e2, ne2 = _strip_sheet_edge_currency(
            s[1:],
            allow_percent=not had_pct,
            allow_sym=not had_sym,
            allow_iso=not had_iso,
        )
        had_pct = had_pct or p2
        had_eur = had_eur or e2
        had_non_eur = had_non_eur or ne2
        if not s or s[0] in "+-()":
            return None

    if "(" in s or ")" in s:
        return None

    s = s.replace(" ", "")
    if not s or "_" in s:
        return None

    is_pure_eur = had_eur and not had_non_eur
    return s, negative, is_pure_eur, had_pct


def _infer_sheet_eu_locale(rows: Iterable[Any]) -> bool | None:
    """Infer sheet-level number locale from formatted string cells in a tab.

    Returns `True` when unambiguous EU markers appear (`1.234,56`, `12,5`, `12,50`,
    `1,0850`, `0,500`, `1.250.000`, or `€`/`EUR` dot-thousands) and no unambiguous US
    markers (`1,234.56`, `1,250,000`) appear; `False` when only US markers appear;
    and `None` when neither or both appear.
    """
    has_eu = False
    has_us = False
    for row in rows:
        if not isinstance(row, (list, tuple)):
            continue
        for cell in row:
            if not isinstance(cell, str):
                continue
            unwrapped = _unwrap_sheet_number(cell)
            if unwrapped is None:
                continue
            body, _neg, is_pure_eur, _had_pct = unwrapped
            if not _NUMERIC_BODY_RE.fullmatch(body):
                continue
            if (
                _EU_THOUSANDS_DECIMAL_RE.fullmatch(body)
                or _EU_UNAMBIGUOUS_COMMA_RE.fullmatch(body)
                or _MULTI_DOT_EU_THOUSANDS_RE.fullmatch(body)
                or (is_pure_eur and _EU_THOUSANDS_INT_RE.fullmatch(body))
            ):
                has_eu = True
            elif _US_THOUSANDS_DECIMAL_RE.fullmatch(body) or _MULTI_COMMA_US_THOUSANDS_RE.fullmatch(body):
                has_us = True
            if has_eu and has_us:
                return None
    if has_eu and not has_us:
        return True
    if has_us and not has_eu:
        return False
    return None


def _infer_target_pct_eu_locale(cells: Iterable[str]) -> bool:
    """Detect EU 3-decimal percent targets (e.g. `'33,333%'`) in allocation columns with no dot-decimals."""
    has_3dec_comma_pct = False
    for cell in cells:
        unwrapped = _unwrap_sheet_number(cell)
        if unwrapped is None:
            continue
        body, _neg, _is_pure_eur, had_pct = unwrapped
        if not _NUMERIC_BODY_RE.fullmatch(body):
            continue
        if "." in body:
            return False
        if had_pct and _EU_TARGET_3DEC_COMMA_RE.fullmatch(body):
            has_3dec_comma_pct = True
    return has_3dec_comma_pct


def _clean_number(val: Any, *, eu_locale: bool | None = None) -> float:
    if val is None or val == "" or isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        try:
            num = float(val)
        except OverflowError:
            return 0.0
        if not math.isfinite(num):
            return 0.0
        return 0.0 if num == 0.0 else num
    # Sheets exports carry locale-formatted strings (`1.234,56`, `US$1.234,56`, `1.250.000`,
    # `€100.000`), so unwrap Sheets-specific formatting safely before delegating to the
    # statement parsers' US/EU/accounting-aware `parse_number`.
    unwrapped = _unwrap_sheet_number(str(val))
    if unwrapped is None:
        return 0.0
    body, negative, is_pure_eur, _had_pct = unwrapped
    if not _NUMERIC_BODY_RE.fullmatch(body):
        return 0.0
    if _MULTI_DOT_EU_THOUSANDS_RE.fullmatch(body) or (
        _EU_THOUSANDS_INT_RE.fullmatch(body)
        and (eu_locale is True or (eu_locale is None and is_pure_eur))
    ):
        body = body.replace(".", "")
    parsed = parse_number(body, eu_locale=eu_locale)
    if parsed == 0.0:
        return 0.0
    signed = -abs(parsed) if negative else parsed
    return 0.0 if signed == 0.0 else signed


def _normalize_date(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m-%d-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def _load_rows(json_path: Path, allowed_root: Path | None = None) -> tuple[Path, list[list[Any]]]:
    resolved = resolve_confined_path(json_path, allowed_root) if allowed_root is not None else json_path.resolve()
    data = json.loads(resolved.read_text(encoding="utf-8"))
    if isinstance(data, dict) and isinstance(data.get("values"), list):
        return resolved, list(data["values"])
    if isinstance(data, list):
        return resolved, data
    raise ValueError(f"Unsupported JSON sheet export format in {resolved.name}")


def _looks_like_currency(token: str) -> bool:
    return token.strip().upper() in _ISO_CURRENCIES


def _is_row_index_token(token: str) -> bool:
    return bool(_ROW_INDEX_RE.fullmatch(token.strip()))


def _is_header_cell(cell_lower: str, terms: tuple[str, ...]) -> bool:
    return any(term in cell_lower for term in terms)


def _detect_ticker_category_header(rows: list[list[Any]]) -> tuple[int, int, int] | None:
    """Return `(header_row_idx, ticker_col_idx, category_col_idx)` if a header row is found.

    Prefers explicit ticker/symbol headers over generic `security` headers (so
    `["Security Name", "Ticker", "Currency", "Category"]` selects `"Ticker"`), and in
    multi-table sheets prefers the nearest category header column to the right of the
    ticker column before falling back to a reversed `[Category, Ticker]` layout.
    """
    for idx, row in enumerate(rows[:15]):
        if not isinstance(row, (list, tuple)):
            continue
        lowered = [
            str(c if c is not None else "").lstrip("\ufeff").strip().lower()
            for c in row
        ]
        cat_indices = [
            i for i, cell in enumerate(lowered) if cell and _is_header_cell(cell, _CATEGORY_HEADER_TERMS)
        ]
        if not cat_indices:
            continue
        primary_tickers = [
            i for i, cell in enumerate(lowered) if cell and _is_header_cell(cell, _PRIMARY_TICKER_HEADER_TERMS)
        ]
        fallback_tickers = [
            i
            for i, cell in enumerate(lowered)
            if cell and i not in primary_tickers and _is_header_cell(cell, _FALLBACK_TICKER_HEADER_TERMS)
        ]
        for ticker_group in (primary_tickers, fallback_tickers):
            if not ticker_group:
                continue
            for ticker_idx in ticker_group:
                right_cats = [i for i in cat_indices if i > ticker_idx]
                if right_cats:
                    return idx, ticker_idx, right_cats[0]
            # Fallback for reversed 2-col [Category, Ticker] layouts
            for ticker_idx in ticker_group:
                left_cats = [i for i in cat_indices if i < ticker_idx]
                if left_cats:
                    return idx, ticker_idx, left_cats[-1]
    return None


def parse_ticker_category_rows(
    rows: list[list[Any]],
    *,
    known_categories: Iterable[str] = (),
) -> dict[str, Any]:
    """Parse 2-, 3-, or 4-column ticker -> category rows (TMOAP `Setup` tab or generic tables).

    Supported layouts:
    - Header-detected columns (`Ticker`/`Symbol` + `Category`/`Investment Category`)
    - Headerless 2-col: `[Ticker, Category]`
    - Headerless 3-col: `[Ticker, Currency, Category]` (or `[#, Ticker, Category]`)
    - Headerless 4-col: `[#, Ticker, Currency, Category]` (or `["", Ticker, Currency, Category]`)

    Returns `{"mappings": [...], "skipped_rows": int, "warnings": list[str]}`.
    """
    batch_known: list[str] = [str(c) for c in known_categories if isinstance(c, str) and c.strip()]
    batch_known_cf: set[str] = {c.casefold() for c in batch_known}
    header_info = _detect_ticker_category_header(rows)
    if header_info is not None:
        start_idx = header_info[0] + 1
        header_ticker_idx: int | None = header_info[1]
        header_cat_idx: int | None = header_info[2]
    else:
        start_idx = 0
        header_ticker_idx = None
        header_cat_idx = None

    seen: dict[str, dict[str, str]] = {}
    skipped_rows = 0
    warnings: list[str] = []

    for row_num, row in enumerate(rows[start_idx:], start=start_idx + 1):
        if not isinstance(row, (list, tuple)):
            skipped_rows += 1
            continue
        cells = [
            str(c if c is not None else "").lstrip("\ufeff").strip() if i == 0 else str(c if c is not None else "").strip()
            for i, c in enumerate(row)
        ]
        if not any(cells):
            continue

        if header_ticker_idx is not None and header_cat_idx is not None:
            raw_ticker = cells[header_ticker_idx] if header_ticker_idx < len(cells) else ""
            raw_cat = cells[header_cat_idx] if header_cat_idx < len(cells) else ""
        else:
            trimmed = list(cells)
            while trimmed and not trimmed[-1]:
                trimmed.pop()
            if len(trimmed) < 2:
                skipped_rows += 1
                warnings.append(f"Row {row_num}: skipped incomplete row '{trimmed[0] if trimmed else ''}'.")
                continue
            if len(trimmed) == 2:
                raw_ticker, raw_cat = trimmed[0], trimmed[1]
            elif len(trimmed) == 3:
                if not trimmed[0] or (
                    _is_row_index_token(trimmed[0]) and not _looks_like_currency(trimmed[1])
                ):
                    raw_ticker, raw_cat = trimmed[1], trimmed[2]
                else:
                    raw_ticker, raw_cat = trimmed[0], trimmed[2]
            else:
                if not trimmed[0] or (
                    _is_row_index_token(trimmed[0]) and not _looks_like_currency(trimmed[1])
                ):
                    raw_ticker = trimmed[1]
                    raw_cat = (
                        trimmed[3]
                        if trimmed[3]
                        else (trimmed[2] if not _looks_like_currency(trimmed[2]) else "")
                    )
                elif _looks_like_currency(trimmed[1]):
                    raw_ticker, raw_cat = trimmed[0], trimmed[2]
                elif _looks_like_currency(trimmed[2]):
                    raw_ticker, raw_cat = trimmed[0], trimmed[3]
                else:
                    raw_ticker, raw_cat = trimmed[0], trimmed[1]

        ticker_lower = raw_ticker.lower()
        cat_lower = raw_cat.lower()

        # Skip repeated header rows embedded inside pasted sheets
        if (
            raw_ticker
            and raw_cat
            and _is_header_cell(ticker_lower, _TICKER_HEADER_TERMS)
            and _is_header_cell(cat_lower, _CATEGORY_HEADER_TERMS)
        ):
            continue

        if not raw_ticker or not raw_cat:
            skipped_rows += 1
            continue

        if ticker_lower in _SUMMARY_ROW_LABELS:
            skipped_rows += 1
            continue

        if _CONTROL_CHAR_RE.search(raw_ticker):
            skipped_rows += 1
            warnings.append(f"Row {row_num}: skipped ticker containing control characters.")
            continue

        norm_ticker = normalize_ticker_for_yahoo(raw_ticker)
        if not norm_ticker or len(norm_ticker) > 64:
            skipped_rows += 1
            warnings.append(f"Row {row_num}: skipped invalid ticker '{raw_ticker[:32]}'.")
            continue

        try:
            clean_cat = validate_investment_category_label(
                raw_cat,
                allow_uncategorized=False,
                known_categories=batch_known,
            )
        except ValueError as exc:
            skipped_rows += 1
            warnings.append(f"Row {row_num} ({norm_ticker}): {exc}")
            continue

        if clean_cat.casefold() not in batch_known_cf:
            batch_known.append(clean_cat)
            batch_known_cf.add(clean_cat.casefold())

        prev = seen.get(norm_ticker)
        if prev is not None:
            if prev["category"].casefold() != clean_cat.casefold():
                warnings.append(
                    f"Conflicting categories for '{norm_ticker}': "
                    f"'{prev['category']}' vs '{clean_cat}' (kept '{clean_cat}')."
                )
        seen[norm_ticker] = {
            "ticker": raw_ticker,
            "normalized_ticker": norm_ticker,
            "category": clean_cat,
        }

    return {
        "mappings": list(seen.values()),
        "skipped_rows": skipped_rows,
        "warnings": warnings,
    }


def parse_ticker_category_text(
    raw_text: str,
    *,
    known_categories: Iterable[str] = (),
) -> dict[str, Any]:
    """Auto-detect TSV/CSV delimiter and parse pasted ticker -> category text."""
    if not isinstance(raw_text, str):
        return {"mappings": [], "skipped_rows": 0, "warnings": []}
    cleaned_text = raw_text.lstrip("\ufeff")
    if not cleaned_text.strip():
        return {"mappings": [], "skipped_rows": 0, "warnings": []}

    sample_lines = [ln for ln in cleaned_text.splitlines() if ln.strip()][:10]
    tab_lines = sum(1 for ln in sample_lines if "\t" in ln)
    if tab_lines > 0 and tab_lines >= len(sample_lines) / 2:
        delim = "\t"
    else:
        semicolons = sum(ln.count(";") for ln in sample_lines)
        commas = sum(ln.count(",") for ln in sample_lines)
        delim = ";" if semicolons > commas else ","

    try:
        rows = [list(row) for row in csv.reader(io.StringIO(cleaned_text), delimiter=delim)]
    except csv.Error:
        # Python 3.10 raises csv.Error on NUL bytes; split line-by-line so control-char
        # rows are rejected with row warnings instead of crashing the whole import.
        rows = [ln.split(delim) for ln in cleaned_text.splitlines()]
    return parse_ticker_category_rows(rows, known_categories=known_categories)


def import_tmoap_setup_json(
    repo: LedgerRepository,
    setup_json_path: Path,
    *,
    spreadsheet_id: str | None = None,
    allowed_root: Path | None = None,
) -> dict[str, Any]:
    """Import TMOAP `Setup` tab ticker -> category mappings atomically into `ticker_categories`."""
    resolved, rows = _load_rows(setup_json_path, allowed_root=allowed_root)
    file_hash = sha256_file(resolved)

    with repo.immediate_transaction() as conn:
        known_categories = repo.list_available_investment_categories(conn=conn)
        parsed = parse_ticker_category_rows(rows, known_categories=known_categories)
        existing_doc = repo.find_existing_document(
            source_type="sheets_bootstrap",
            external_id=spreadsheet_id,
            modified_time=None,
            file_hash_sha256=file_hash,
            conn=conn,
        )
        if not existing_doc:
            repo.record_ingested_document(
                {
                    "source_type": "sheets_bootstrap",
                    "external_id": spreadsheet_id,
                    "filename": resolved.name,
                    "mime_type": "application/json",
                    "file_hash_sha256": file_hash,
                    "parser_used": "sheets_tmoap_setup",
                    "status": "parsed",
                    "extracted_summary_json": {
                        "mappings_parsed": len(parsed["mappings"]),
                        "skipped_rows": parsed["skipped_rows"],
                    },
                },
                conn=conn,
            )

        if parsed["mappings"]:
            upsert_res = repo.bulk_upsert_ticker_categories(
                parsed["mappings"],
                source="sheets_setup",
                conn=conn,
            )
        else:
            upsert_res = {"imported_count": 0, "holdings_updated": 0, "mappings": []}

    return {
        "mappings_imported": upsert_res["imported_count"],
        "holdings_updated": upsert_res["holdings_updated"],
        "skipped_rows": parsed["skipped_rows"],
        "warnings": parsed["warnings"],
    }


def parse_rebalancing_targets_with_warnings(
    rebalancing_json_path: Path,
    *,
    allowed_root: Path | None = None,
    known_categories: Iterable[str] = (),
) -> dict[str, Any]:
    """Parse target asset allocation weights from a rebalancing JSON export without writing to SQLite.

    Invalid per-row category labels (e.g. `Uncategorized`, >80-char labels, control chars) are
    skipped with descriptive entries in `warnings` rather than aborting the whole bootstrap.
    Returns `{"targets": list[dict[str, Any]], "warnings": list[str]}`.
    """
    _, r_rows = _load_rows(rebalancing_json_path, allowed_root=allowed_root)
    r_header = -1
    cat_col = -1
    tgt_col = -1

    for idx, row in enumerate(r_rows[:15]):
        if not isinstance(row, (list, tuple)):
            continue
        lowered = [str(c if c is not None else "").lstrip("\ufeff").strip().lower() for c in row]
        cat_candidates = [i for i, c in enumerate(lowered) if "investment category" in c]
        tgt_candidates = [i for i, c in enumerate(lowered) if "target asset allocation" in c]
        pair = next(
            ((ci, ti) for ci in cat_candidates for ti in tgt_candidates if ti > ci),
            None,
        ) or next(
            ((ci, ti) for ci in cat_candidates for ti in tgt_candidates if ci != ti),
            None,
        )
        if pair is not None:
            r_header = idx
            cat_col, tgt_col = pair
            break

    if r_header < 0:
        for idx, row in enumerate(r_rows[:15]):
            if not isinstance(row, (list, tuple)):
                continue
            lowered = [str(c if c is not None else "").lstrip("\ufeff").strip().lower() for c in row]
            cat_candidates = [i for i, c in enumerate(lowered) if "category" in c]
            tgt_candidates = [i for i, c in enumerate(lowered) if "target" in c]
            pair = next(
                ((ci, ti) for ci in cat_candidates for ti in tgt_candidates if ti > ci),
                None,
            ) or next(
                ((ci, ti) for ci in cat_candidates for ti in tgt_candidates if ci != ti),
                None,
            )
            if pair is not None:
                r_header = idx
                cat_col, tgt_col = pair
                break

    if r_header < 0:
        return {"targets": [], "warnings": []}

    data_rows = r_rows[r_header + 1 :]
    eu_locale = _infer_sheet_eu_locale(data_rows)
    if eu_locale is None and _infer_target_pct_eu_locale(
        row[tgt_col]
        for row in data_rows
        if isinstance(row, (list, tuple)) and len(row) > tgt_col and isinstance(row[tgt_col], str)
    ):
        eu_locale = True

    deduped_raw: dict[str, tuple[str, float]] = {}
    batch_known: list[str] = [str(c) for c in known_categories if isinstance(c, str) and c.strip()]
    batch_known_cf: set[str] = {c.casefold() for c in batch_known}
    warnings: list[str] = []
    skipped_w = 0.0
    for row_num, row in enumerate(data_rows, start=r_header + 2):
        if not isinstance(row, (list, tuple)) or len(row) <= max(cat_col, tgt_col):
            continue
        cat_name = str(row[cat_col] if row[cat_col] is not None else "").strip()
        if not cat_name or cat_name.lower() in {"total", "totals", "grand total", "portfolio total", "sum"}:
            continue
        pct = _clean_number(row[tgt_col], eu_locale=eu_locale)
        if pct > 0:
            try:
                clean_cat = validate_investment_category_label(
                    cat_name,
                    allow_uncategorized=False,
                    known_categories=batch_known,
                )
            except ValueError as exc:
                skipped_w += pct
                preview = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", cat_name)[:40].strip()
                warnings.append(f"Row {row_num} ('{preview}'): skipped invalid target category — {exc}")
                continue
            key = clean_cat.casefold()
            if key not in batch_known_cf:
                batch_known.append(clean_cat)
                batch_known_cf.add(key)
            deduped_raw[key] = (clean_cat, pct)

    if not deduped_raw:
        return {"targets": [], "warnings": warnings}

    # Auto-scale decimal weights (e.g., 0.30 + 0.70 == 1.0) to 0..100 percentages,
    # accounting for positive weights on skipped invalid rows so valid decimal targets are not under-scaled 100x.
    total_w = sum(v for _, v in deduped_raw.values())
    is_decimal_weights = (0.9 <= total_w <= 1.1) or (
        skipped_w > 0
        and 0.9 <= (total_w + skipped_w) <= 1.1
        and all(v <= 1.0 for _, v in deduped_raw.values())
    )
    scale = 100.0 if is_decimal_weights else 1.0

    targets: list[dict[str, Any]] = []
    for name, val in deduped_raw.values():
        pct_val = round(val * scale, 4)
        if not (0.0 <= pct_val <= 100.0):
            warnings.append(
                f"Skipped target '{name}' ({pct_val}%): target allocation must be between 0 and 100."
            )
            continue
        targets.append(
            {
                "category": name,
                "target_pct": pct_val,
                "drift_band_abs_pct": 2.0,
                "drift_band_rel_pct": 20.0,
                "preferred_ticker": None,
            }
        )

    return {"targets": targets, "warnings": warnings}


def parse_rebalancing_targets_json(
    rebalancing_json_path: Path,
    *,
    allowed_root: Path | None = None,
    known_categories: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """Parse target asset allocation weights from a rebalancing JSON export without writing to SQLite."""
    return list(
        parse_rebalancing_targets_with_warnings(
            rebalancing_json_path,
            allowed_root=allowed_root,
            known_categories=known_categories,
        )["targets"]
    )


def import_rebalancing_targets_json(
    repo: LedgerRepository,
    rebalancing_json_path: Path,
    *,
    allowed_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Import target asset allocation weights from a TMOAP or generic rebalancing JSON export."""
    known = repo.list_available_investment_categories()
    targets = parse_rebalancing_targets_json(
        rebalancing_json_path,
        allowed_root=allowed_root,
        known_categories=known,
    )
    if targets:
        repo.replace_allocation_targets(targets)
    return targets


def import_net_worth_totals_json(
    repo: LedgerRepository,
    totals_json_path: Path,
    *,
    spreadsheet_id: str | None = None,
    allowed_root: Path | None = None,
) -> dict[str, int]:
    """Import historical Net Worth `Totals` tab rows into `net_worth_snapshots`."""
    resolved, rows = _load_rows(totals_json_path, allowed_root=allowed_root)
    if not rows:
        return {"snapshots_imported": 0}

    header_idx = -1
    col_map: dict[str, int] = {}
    for idx, row in enumerate(rows[:10]):
        lowered = [str(c).strip().lower() for c in row]
        if "date" in lowered and any("total usd" in c for c in lowered):
            header_idx = idx
            col_map = {c: i for i, c in enumerate(lowered) if c}
            break
    if header_idx < 0:
        raise ValueError("Could not locate header row with 'Date' and 'Total USD' columns")

    date_i = col_map["date"]
    usd_i = col_map.get("total usd")
    eur_i = col_map.get("total eur")
    fx_i = col_map.get("usd/eur")
    brokers_i = col_map.get("stock brokers")
    # An explicit total wins over its components; otherwise every component column is summed.
    retirement_cols = [col_map[k] for k in ("retirement", "retirement accounts") if k in col_map][:1] or [
        col_map[k] for k in ("401k", "pension", "pensions") if k in col_map
    ]
    cash_i = col_map.get("cash")

    file_hash = sha256_file(resolved)
    existing_doc = repo.find_existing_document(
        source_type="sheets_bootstrap",
        external_id=spreadsheet_id,
        modified_time=None,
        file_hash_sha256=file_hash,
    )
    if not existing_doc:
        repo.record_ingested_document(
            {
                "source_type": "sheets_bootstrap",
                "external_id": spreadsheet_id,
                "filename": resolved.name,
                "mime_type": "application/json",
                "file_hash_sha256": file_hash,
                "parser_used": "sheets_net_worth_totals",
                "status": "parsed",
            }
        )

    data_rows = rows[header_idx + 1 :]
    eu_locale = _infer_sheet_eu_locale(data_rows)
    imported = 0
    for row in data_rows:
        if len(row) <= date_i:
            continue
        dt = _normalize_date(str(row[date_i]))
        if not dt:
            continue
        total_usd = (
            _clean_number(row[usd_i], eu_locale=eu_locale) if usd_i is not None and len(row) > usd_i else 0.0
        )
        if total_usd == 0.0:
            continue
        fx = (
            _clean_number(row[fx_i], eu_locale=eu_locale)
            if fx_i is not None and len(row) > fx_i
            else DEFAULT_FX_USD_PER_EUR
        )
        if fx <= 0:
            fx = DEFAULT_FX_USD_PER_EUR
        raw_eur = row[eur_i] if eur_i is not None and len(row) > eur_i else None
        total_eur = (
            _clean_number(raw_eur, eu_locale=eu_locale)
            if (raw_eur is not None and str(raw_eur).strip() != "")
            else 0.0
        )
        if total_eur == 0.0:
            total_eur = round(total_usd / fx, 2)
        brokers_usd = (
            _clean_number(row[brokers_i], eu_locale=eu_locale)
            if brokers_i is not None and len(row) > brokers_i
            else 0.0
        )
        retirement_usd = sum(
            (_clean_number(row[i], eu_locale=eu_locale) for i in retirement_cols if len(row) > i), 0.0
        )
        cash_usd = (
            _clean_number(row[cash_i], eu_locale=eu_locale) if cash_i is not None and len(row) > cash_i else 0.0
        )
        re_net = max(0.0, round(total_usd - brokers_usd - retirement_usd - cash_usd, 2))

        repo.upsert_fx_rate(dt, "EUR", "USD", fx, "sheets_bootstrap")
        repo.upsert_net_worth_snapshot(
            {
                "as_of_date": dt,
                "fx_usd_per_eur": fx,
                "brokers_usd": round(brokers_usd, 2),
                "retirement_usd": round(retirement_usd, 2),
                "cash_usd": round(cash_usd, 2),
                "primary_residence_net_usd": 0.0,
                "rental_real_estate_net_usd": re_net,
                "total_debt_usd": 0.0,
                "total_usd": round(total_usd, 2),
                "total_eur": round(total_eur, 2),
                "source": "sheets_bootstrap",
            }
        )
        imported += 1
    return {"snapshots_imported": imported}


def import_tmoap_holdings_json(
    repo: LedgerRepository,
    holdings_json_path: Path,
    *,
    rebalancing_json_path: Path | None = None,
    default_account_id: str = "bootstrap_portfolio",
    dedup_tickers: set[str] | None = None,
    allowed_root: Path | None = None,
) -> dict[str, int]:
    """Import holdings & optional target allocation weights from TMOAP-style sheet JSON exports."""
    _, rows = _load_rows(holdings_json_path, allowed_root=allowed_root)
    header_idx = -1
    col_map: dict[str, int] = {}
    for idx, row in enumerate(rows[:15]):
        lowered = [str(c).strip().lower() for c in row]
        if any("ticker" in c for c in lowered) and any("quantity" in c for c in lowered):
            header_idx = idx
            col_map = {c: i for i, c in enumerate(lowered) if c}
            break
    if header_idx < 0:
        raise ValueError("Could not find holdings header row containing 'Ticker' and 'Quantity'")

    ticker_i = next(i for k, i in col_map.items() if "ticker" in k)
    ccy_i = col_map.get("currency")
    cat_i = next((i for k, i in col_map.items() if "category" in k), None)
    qty_i = next(i for k, i in col_map.items() if "quantity" in k)
    cost_i = col_map.get("cost base")
    gf_price_i = next((i for k, i in col_map.items() if "google finance" in k), None)
    man_price_i = next((i for k, i in col_map.items() if "manual" in k), None)

    repo.upsert_institution(
        {
            "id": "sheets_bootstrap",
            "name": "Spreadsheet Bootstrap (Read-Only Migration)",
            "connector_type": "sheets_bootstrap",
            "country_group": "GLOBAL",
            "require_vpn_match": False,
            "last_synced_at": utc_now_iso(),
            "last_sync_status": "ok",
        }
    )
    repo.upsert_account(
        {
            "id": default_account_id,
            "institution_id": "sheets_bootstrap",
            "name": "Bootstrapped Investment Portfolio",
            "account_type": "taxable",
            "tax_bucket": "taxable",
            "currency": "USD",
        }
    )

    fx_rate, _ = repo.get_latest_fx_rate("EUR", "USD")
    as_of = utc_now_iso()[:10]
    skip_set = {t.upper() for t in (dedup_tickers or set())}
    data_rows = rows[header_idx + 1 :]
    eu_locale = _infer_sheet_eu_locale(data_rows)
    holdings_imported = 0

    for row in data_rows:
        if len(row) <= max(ticker_i, qty_i):
            continue
        raw_ticker = str(row[ticker_i]).strip()
        qty = _clean_number(row[qty_i], eu_locale=eu_locale)
        if not raw_ticker or abs(qty) < 1e-6 or raw_ticker.upper() in skip_set:
            continue
        ccy = str(row[ccy_i]).strip().upper() if ccy_i is not None and len(row) > ccy_i and row[ccy_i] else "USD"
        raw_cat_cell = str(row[cat_i]) if cat_i is not None and len(row) > cat_i and row[cat_i] is not None else ""
        source_cat = extract_explicit_source_category(raw_cat_cell)
        raw_cls = extract_generic_raw_asset_class(raw_cat_cell)
        resolved_cat = (
            source_cat
            if source_cat is not None
            else infer_asset_category(
                raw_ticker,
                raw_asset_class=raw_cls,
                currency=ccy,
            )
        )
        cost_unit = (
            _clean_number(row[cost_i], eu_locale=eu_locale) if cost_i is not None and len(row) > cost_i else 0.0
        )
        gf_px = (
            _clean_number(row[gf_price_i], eu_locale=eu_locale)
            if gf_price_i is not None and len(row) > gf_price_i
            else 0.0
        )
        man_px = (
            _clean_number(row[man_price_i], eu_locale=eu_locale)
            if man_price_i is not None and len(row) > man_price_i
            else 0.0
        )
        px = gf_px if gf_px > 0 else man_px
        mv_local = qty * px
        mv_usd, _ = repo.convert_to_usd(mv_local, ccy)
        mv_eur = mv_usd / fx_rate if fx_rate > 0 else mv_usd

        repo.upsert_holding(
            {
                "account_id": default_account_id,
                "as_of_date": as_of,
                "ticker": raw_ticker,
                "normalized_ticker": normalize_ticker_for_yahoo(raw_ticker),
                "asset_category": resolved_cat,
                "raw_asset_class": raw_cls,
                "source_category": source_cat,
                "currency": ccy,
                "quantity": qty,
                "cost_basis_local": round(qty * cost_unit, 2),
                "market_price_local": round(px, 6),
                "market_value_local": round(mv_local, 2),
                "market_value_usd": round(mv_usd, 2),
                "market_value_eur": round(mv_eur, 2),
                "source": "sheets_bootstrap",
            }
        )
        holdings_imported += 1

    targets_imported = 0
    if rebalancing_json_path:
        imported_targets = import_rebalancing_targets_json(
            repo,
            rebalancing_json_path,
            allowed_root=allowed_root,
        )
        targets_imported = len(imported_targets)

    return {"holdings_imported": holdings_imported, "targets_imported": targets_imported}
