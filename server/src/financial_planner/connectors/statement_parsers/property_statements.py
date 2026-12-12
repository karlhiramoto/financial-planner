"""Deterministic parsers for Mortgage Payment History CSVs, HOA Statements/Ledgers (CSV & PDF),
and Property Manager (AppFolio / Propertyware) Owner Statement CSVs.

All parsers enforce strict file/row caps, strict negative-match isolation (never hijacking
brokerage or bank CSVs), masked identifiers, and `requires_review` flagging on unmatched properties.
"""

from __future__ import annotations

import csv
import io
import math
import re
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.text import EIN_RE as _PII_EIN_RE
from ...util.text import PII_LONG_DIGITS_RE as _PII_LONG_DIGITS_RE
from ...util.text import SSN_RE as _PII_SSN_RE
from ._common import ISO_DATE_RE, normalize_date_str, parse_number, read_bounded_text
from .appfolio_pdf import (
    APPFOLIO_MARKER_RE,
    OWNER_STATEMENT_RE,
    PROPERTYWARE_MARKER_RE,
    _extract_statement_month,
    _resolve_matching_property_candidate,
    extract_pdf_text_bounded,
    resolve_matching_property_id,
    upsert_owner_statement_cashflow,
)
from .mortgage_tax_pdf import (
    FORM_1098_RE,
    FORM_1099_B_RE,
    FORM_1099_DIV_RE,
    FORM_1099_INT_RE,
    MAX_TEXT_CHARS,
    MONEY_TOKEN,
    MORTGAGE_KEYWORDS_RE,
    _OPT_PAREN_LABEL,
    _VAL_SEP,
    _extract_first_amount,
    _parse_human_date,
    _sanitize_entity_name,
    extract_loan_suffix_from_text,
    resolve_matching_mortgage,
)

MAX_CSV_BYTES = 10 * 1024 * 1024
MAX_CSV_ROWS = 50_000
MAX_PREAMBLE_CHARS = 16_384


def _scrub_pii_text(text: str, max_len: int = 240) -> str:
    """Scrub SSNs, TINs, and 7+ digit account/loan numbers from persisted CSV text fields."""
    if not text:
        return ""
    cleaned = _PII_SSN_RE.sub("[REDACTED-SSN]", text)
    cleaned = _PII_EIN_RE.sub("[REDACTED-TIN]", cleaned)
    cleaned = _PII_LONG_DIGITS_RE.sub(lambda m: f"****{m.group(0)[-4:]}", cleaned)
    return cleaned.strip()[:max_len]


def _parse_optional_number(cell: str) -> float | None:
    """Parse a numeric CSV cell strictly, returning None for empty or placeholder values like '--' or 'N/A'."""
    raw = cell.strip()
    if not raw or not re.search(r"\d", raw):
        return None
    try:
        val = parse_number(raw)
    except ValueError:
        return None
    return val if math.isfinite(val) else None

BROKER_DISQUALIFIER_HEADERS = frozenset(
    {
        "symbol",
        "ticker",
        "cusip",
        "isin",
        "sedol",
        "símbolo",
        "simbolo",
        "código",
        "codigo",
        "shares",
        "units",
        "qty (quantity)",
        "quantity",
        "market value",
        "mkt val (market value)",
        "trade date",
        "settlement date",
        "share price",
        "accrued interest",
        "commissions",
        "commission",
    }
)
BROKER_DISQUALIFIER_SUBSTRINGS = (
    "ticker",
    "cusip",
    "isin",
    "sedol",
    "security symbol",
    "trade date",
    "settlement date",
    "share price",
    "accrued interest",
)
HOA_MARKER_RE = re.compile(
    r"\b(?:homeowners?\s+association|community\s+association|condo(?:minium)?\s+association|"
    r"property\s+owners?\s+association|hoa\b|association\s+(?:name|dues|assessment|ledger)|"
    r"(?:monthly|quarterly|semi-?annual|annual)\s+(?:hoa\s+)?assessment)\b",
    re.IGNORECASE,
)
SPECIAL_ASSESSMENT_RE = re.compile(
    r"\b(?:special\s+assessment|capital\s+assessment|roof\s+assessment|reserve\s+assessment|one-?time\s+assessment)\b",
    re.IGNORECASE,
)
HOA_PAYMENT_ROW_RE = re.compile(
    r"\b(?:payment|autopay|ach\s+payment|e-?check|online\s+payment|check\s*#|thank\s+you|paid)\b",
    re.IGNORECASE,
)
HOA_CHARGE_ROW_RE = re.compile(
    r"\b(?:assessment|dues|charge|fee|fine|late\s+fee|billing|invoice)\b",
    re.IGNORECASE,
)
REVERSAL_DESC_RE = re.compile(
    r"\b(?:revers(?:al|ed)|nsf|returned|chargeback|bounced|void(?:ed)?)\b",
    re.IGNORECASE,
)


def _net_reversal_rows(records: list[dict[str, Any]], *, amount_key: str) -> list[dict[str, Any]]:
    """Drop reversal / NSF rows and the payment each one cancels (same amount, on or before the reversal date).

    A row is a reversal when its description says so (`REVERSAL_DESC_RE`) or its signed `_signed` value is opposite to
    the dominant sign of the export. Unmatched reversals are dropped, never counted as extra payments.
    """
    pos = sum(1 for r in records if float(r.get("_signed") or 0.0) > 0.01)
    neg = sum(1 for r in records if float(r.get("_signed") or 0.0) < -0.01)
    dominant = 1.0 if pos >= neg else -1.0
    kept: list[dict[str, Any]] = []
    pending: list[tuple[str, float]] = []
    for rec in sorted(records, key=lambda r: str(r["entry_date"])):
        signed = float(rec.get("_signed") or 0.0)
        amt = float(rec[amount_key])
        is_rev = bool(rec.get("_reversal_desc")) or (abs(signed) > 0.01 and signed * dominant < 0.0)
        if is_rev:
            for idx in range(len(kept) - 1, -1, -1):
                if abs(float(kept[idx][amount_key]) - amt) <= 0.01:
                    kept.pop(idx)
                    break
            else:
                # Same-day reversal listed before its payment (descending exports): cancel the next matching payment
                pending.append((str(rec["entry_date"]), amt))
            continue
        match_idx = next(
            (i for i, (p_dt, p_amt) in enumerate(pending) if p_dt == rec["entry_date"] and abs(p_amt - amt) <= 0.01),
            None,
        )
        if match_idx is not None:
            pending.pop(match_idx)
            continue
        kept.append(rec)
    for rec in kept:
        rec.pop("_signed", None)
        rec.pop("_reversal_desc", None)
    return kept


def _read_bounded_csv_lines(path: Path) -> tuple[str, list[list[str]], str] | None:
    """Read a CSV/TSV file with bounded size and sniff delimiter, returning `(raw_text, rows, delimiter)`."""
    raw = read_bounded_text(path, max_bytes=MAX_CSV_BYTES)
    if raw is None or not raw.strip():
        return None

    sample = raw[:4096]
    delimiter = ","
    if sample.count("\t") > sample.count(",") and sample.count("\t") >= 2:
        delimiter = "\t"
    elif sample.count(";") > sample.count(",") and sample.count(";") >= 2:
        delimiter = ";"

    rows: list[list[str]] = []
    try:
        reader = csv.reader(io.StringIO(raw), delimiter=delimiter)
        for idx, row in enumerate(reader):
            if idx >= MAX_CSV_ROWS:
                break
            if any(cell.strip() for cell in row):
                rows.append([cell.strip() for cell in row])
    except csv.Error:
        return None
    return (raw, rows, delimiter) if rows else None


def _norm_header(cell: str) -> str:
    return re.sub(r"\s+", " ", cell.strip().lower().replace("_", " "))


def _find_header_row(
    rows: list[list[str]],
    predicate: Any,
    max_scan: int = 20,
) -> tuple[int, list[str], str] | None:
    """Scan up to `max_scan` preamble rows for the first header matching `predicate(norm_headers, preamble)`."""
    preamble_lines: list[str] = []
    preamble_len = 0
    for idx, row in enumerate(rows[:max_scan]):
        norm = [_norm_header(c) for c in row]
        if any(
            h in BROKER_DISQUALIFIER_HEADERS or any(tok in h for tok in BROKER_DISQUALIFIER_SUBSTRINGS)
            for h in norm
        ):
            return None
        preamble_text = "\n".join(preamble_lines)[:MAX_PREAMBLE_CHARS]
        if predicate(norm, preamble_text):
            return idx, norm, preamble_text
        if preamble_len < MAX_PREAMBLE_CHARS:
            line = " ".join(row)
            preamble_lines.append(line)
            preamble_len += len(line) + 1
    return None


def _col_index(
    headers: list[str],
    candidates: tuple[str, ...],
    *,
    exclude: set[int] | None = None,
    exact_only: bool = False,
) -> int | None:
    skip = exclude or set()
    for cand in candidates:
        for idx, h in enumerate(headers):
            if idx not in skip and h == cand:
                return idx
    if exact_only:
        return None
    for cand in candidates:
        for idx, h in enumerate(headers):
            if idx not in skip and cand in h:
                return idx
    return None


def _safe_parse_csv_date(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    # Strip trailing time component if present (e.g. "2025-03-01 00:00:00")
    cleaned = re.sub(r"[ \t]+\d{1,2}:\d{2}(?::\d{2})?(?:[ \t]*[AP]M)?$", "", cleaned, flags=re.IGNORECASE)
    parsed = _parse_human_date(cleaned) or normalize_date_str(cleaned)
    return parsed if (parsed and ISO_DATE_RE.match(parsed)) else None


def _extract_suffix_from_text(text: str) -> str | None:
    return extract_loan_suffix_from_text(text[:MAX_PREAMBLE_CHARS])


# ── 1. Mortgage Payment History CSV Parser ────────────────────────────────────


def parse_mortgage_payment_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    portal_id: str | None = None,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse multi-year mortgage servicer payment history CSV into `property_ledger_entries` + monotonic balance update."""
    loaded = _read_bounded_csv_lines(path)
    if loaded is None:
        return None
    raw_text, rows, _ = loaded
    hint = (parser_hint or "auto").strip().lower()

    def _is_mortgage_header(norm: list[str], preamble_text: str) -> bool:
        has_date = _col_index(norm, ("payment date", "transaction date", "effective date", "posted date", "date")) is not None
        if not has_date:
            return False
        bal_idx = _col_index(
            norm,
            ("unpaid principal balance", "unpaid principal", "principal balance", "ending balance", "remaining balance", "upb"),
        )
        used_hdr = {bal_idx} if bal_idx is not None else set()
        non_pay_hdrs = {
            i
            for i, h in enumerate(norm)
            if "balance" in h or "rate" in h or "accrued" in h
        }
        has_prin = (
            _col_index(
                norm,
                ("principal", "principal paid", "principal amount", "applied to principal"),
                exclude=used_hdr | non_pay_hdrs,
            )
            is not None
        )
        has_int = (
            _col_index(
                norm,
                ("interest", "interest paid", "interest amount", "applied to interest"),
                exclude=used_hdr | non_pay_hdrs,
            )
            is not None
        )
        has_esc = (
            _col_index(
                norm,
                ("escrow", "escrow paid", "escrow payment", "escrow amount", "applied to escrow", "impound"),
                exclude=used_hdr | non_pay_hdrs,
            )
            is not None
        )
        has_upb_col = _col_index(norm, ("unpaid principal balance", "unpaid principal", "principal balance", "upb")) is not None
        normalized_name = re.sub(r"[_-]+", " ", path.name)
        has_mtg_specific = (
            has_prin
            or has_esc
            or has_upb_col
            or hint in {"mortgage_pdf", "mortgage_csv"}
            or bool(MORTGAGE_KEYWORDS_RE.search(f"{normalized_name}\n{preamble_text}"))
        )
        if not has_mtg_specific:
            return False
        mtg_signals = int(has_prin) + int(has_int) + int(has_esc) + int(bal_idx is not None)
        return mtg_signals >= 2

    found = _find_header_row(rows, _is_mortgage_header)
    if found is None:
        return None
    header_idx, headers, preamble = found

    used_cols: set[int] = set()
    non_pay_cols = {
        i
        for i, h in enumerate(headers)
        if "balance" in h or "rate" in h or "accrued" in h
    }

    def _claim(candidates: tuple[str, ...], *, extra_exclude: set[int] | None = None) -> int | None:
        skip = used_cols | (extra_exclude or set())
        idx = _col_index(headers, candidates, exclude=skip)
        if idx is not None:
            used_cols.add(idx)
        return idx

    date_col = _claim(("payment date", "transaction date", "effective date", "posted date", "date"))
    desc_col = _claim(("description", "transaction type", "type", "memo"))
    bal_col = _claim(
        ("unpaid principal balance", "unpaid principal", "principal balance", "ending balance", "remaining balance", "upb")
    )
    prin_col = _claim(
        ("principal", "principal paid", "principal amount", "applied to principal"),
        extra_exclude=non_pay_cols,
    )
    int_col = _claim(
        ("interest", "interest paid", "interest amount", "applied to interest"),
        extra_exclude=non_pay_cols,
    )
    esc_col = _claim(
        ("escrow", "escrow paid", "escrow payment", "escrow amount", "applied to escrow", "impound"),
        extra_exclude=non_pay_cols,
    )
    fee_col = _claim(("fees", "late fee", "fee", "other fees", "late charge"), extra_exclude=non_pay_cols)
    total_col = _claim(("total payment", "payment amount", "total amount", "amount", "total"), extra_exclude=non_pay_cols)
    if date_col is None:
        return None

    parsed_rows: list[dict[str, Any]] = []
    for row in rows[header_idx + 1 :]:
        if len(row) <= date_col:
            continue
        dt = _safe_parse_csv_date(row[date_col])
        if not dt:
            continue
        raw_desc = row[desc_col].strip() if (desc_col is not None and desc_col < len(row)) else ""
        # Skip escrow-disbursement-only rows (tax/insurance paid OUT of escrow by servicer) so they don't count as mortgage payments!
        if raw_desc and re.search(
            r"\b(?:escrow\s+disbursement|tax\s+disbursement|hazard\s+ins(?:urance)?\s+disbursement)\b",
            raw_desc,
            re.IGNORECASE,
        ):
            continue
        desc = _scrub_pii_text(raw_desc)

        def _sval(col: int | None, row: list[str] = row) -> float:
            if col is None or col >= len(row):
                return 0.0
            parsed_num = _parse_optional_number(row[col])
            return parsed_num if parsed_num is not None else 0.0

        s_tot = _sval(total_col)
        s_split = _sval(prin_col) + _sval(int_col) + _sval(esc_col) + _sval(fee_col)
        p_amt = abs(_sval(prin_col))
        i_amt = abs(_sval(int_col))
        e_amt = abs(_sval(esc_col))
        f_amt = abs(_sval(fee_col))
        tot_amt = abs(s_tot)
        if tot_amt <= 0.01:
            tot_amt = round(p_amt + i_amt + e_amt + f_amt, 2)
        if tot_amt <= 0.01 and (p_amt + i_amt + e_amt) <= 0.01:
            continue

        end_bal: float | None = None
        if bal_col is not None and bal_col < len(row):
            cand_bal = _parse_optional_number(row[bal_col])
            if cand_bal is not None and abs(cand_bal) >= 0.0:
                end_bal = round(abs(cand_bal), 2)

        parsed_rows.append(
            {
                "entry_date": dt,
                "period_month": dt[:7],
                "amount_total": round(tot_amt, 2),
                "principal_amount": round(p_amt, 2),
                "interest_amount": round(i_amt, 2),
                "escrow_amount": round(e_amt, 2),
                "fee_amount": round(f_amt, 2),
                "ending_balance": end_bal,
                "description": desc or f"Mortgage Payment ({dt[:7]})",
                "_signed": s_tot if abs(s_tot) > 0.01 else s_split,
                "_reversal_desc": bool(raw_desc and REVERSAL_DESC_RE.search(raw_desc)),
            }
        )

    # Net payment reversals / NSF returns against the payments they cancel instead of counting them as extra payments
    parsed_rows = _net_reversal_rows(parsed_rows, amount_key="amount_total")
    if not parsed_rows:
        return None

    context_text = f"{preamble}\n{path.name}"
    loan_suffix = _extract_suffix_from_text(preamble) or _extract_suffix_from_text(path.name)
    matched_mtg = resolve_matching_mortgage(
        conn,
        default_property_id=default_property_id,
        portal_id=portal_id,
        loan_suffix=loan_suffix,
        raw_text=context_text,
    )

    eur_hits = len(re.findall(r"€|\bEUR\b", raw_text[:4096]))
    usd_hits = len(re.findall(r"\$|\bUSD\b", raw_text[:4096]))
    ccy = "EUR" if eur_hits > usd_hits else "USD"

    summary: dict[str, Any] = {
        "record_type": "mortgage_payment_history",
        "rows_parsed": len(parsed_rows),
        "earliest_date": min(r["entry_date"] for r in parsed_rows),
        "latest_date": max(r["entry_date"] for r in parsed_rows),
        "loan_suffix": loan_suffix,
        "currency": ccy,
        "warnings": [],
    }

    if matched_mtg is None:
        summary["mortgage_id"] = None
        summary["property_id"] = None
        summary["persisted_entries"] = 0
        summary["requires_review"] = True
        summary["warnings"].append(
            f"Parsed {len(parsed_rows)} mortgage payment row(s) from '{path.name}', "
            "but could not unambiguously match an active mortgage. Pass property_id or configure loan_suffix/portal."
        )
        return "mortgage_csv", summary

    mtg_ccy = str(matched_mtg.get("currency") or ccy).upper()
    summary["currency"] = mtg_ccy
    for row_item in parsed_rows:
        repo.upsert_property_ledger_entry(
            {
                "property_id": matched_mtg["property_id"],
                "mortgage_id": matched_mtg["id"],
                "entry_date": row_item["entry_date"],
                "period_month": row_item["period_month"],
                "entry_type": "mortgage_payment",
                "currency": mtg_ccy,
                "amount_total": row_item["amount_total"],
                "principal_amount": row_item["principal_amount"],
                "interest_amount": row_item["interest_amount"],
                "escrow_amount": row_item["escrow_amount"],
                "fee_amount": row_item["fee_amount"],
                "ending_balance": row_item["ending_balance"],
                "payee": matched_mtg.get("servicer"),
                "description": row_item["description"],
                "external_ref": f"mtg_csv:{matched_mtg['id']}:{row_item['entry_date']}:{row_item['amount_total']:.2f}",
                "source": "mortgage_csv",
                "source_document_id": document_id,
            },
            conn=conn,
        )

    # Monotonically update current principal_balance from the newest row carrying an ending_balance
    # (tie-break same-day curtailments by lowest ending balance!)
    newest_with_bal = max(
        (r for r in parsed_rows if r["ending_balance"] is not None),
        key=lambda r: (r["entry_date"], -float(r["ending_balance"])),
        default=None,
    )
    balance_updated = False
    if newest_with_bal is not None:
        balance_updated = repo.upsert_mortgage(
            {
                "id": matched_mtg["id"],
                "property_id": matched_mtg["property_id"],
                "servicer": matched_mtg.get("servicer"),
                "currency": mtg_ccy,
                "principal_balance": float(newest_with_bal["ending_balance"]),
                "interest_rate_pct": float(matched_mtg.get("interest_rate_pct") or 0.0),
                "monthly_pi": float(matched_mtg.get("monthly_pi") or 0.0),
                "monthly_escrow": float(matched_mtg.get("monthly_escrow") or 0.0),
                "maturity_date": matched_mtg.get("maturity_date"),
                "balance_as_of": newest_with_bal["entry_date"],
                "source_document_id": document_id,
            },
            monotonic_balance_date=True,
            conn=conn,
        )

    summary["mortgage_id"] = matched_mtg["id"]
    summary["property_id"] = matched_mtg["property_id"]
    summary["persisted_entries"] = len(parsed_rows)
    summary["balance_updated"] = balance_updated
    summary["matched_property_ids"] = [matched_mtg["property_id"]]
    return "mortgage_csv", summary


# ── 2. HOA Statement & Account Ledger Parsers (CSV & PDF) ─────────────────────


def _resolve_hoa_property_id(
    conn: sqlite3.Connection,
    *,
    default_property_id: str | None,
    portal_id: str | None,
    hoa_name: str | None,
    raw_text: str,
) -> str | None:
    """Resolve active property (rental OR primary) for an HOA document using portal_id, hoa_name, or aliases."""
    prop_id, prop_active = _resolve_matching_property_candidate(
        conn,
        default_property_id=default_property_id,
        property_name=hoa_name,
        raw_text=raw_text,
        portal_id=portal_id,
        exclude_primary=False,
    )
    if prop_id is not None:
        return prop_id if prop_active else None
    if default_property_id:
        return None

    # Try matching against properties.hoa_name explicitly (scoped strictly to portal_id when provided!).
    # Keep sold properties in the pool so a sold unit sharing an hoa_name/portal cannot collapse 2 -> 1
    # and mis-attach its HOA statement onto a remaining active unit.
    norm_body = re.sub(r"[^a-z0-9]+", " ", f"{hoa_name or ''} {raw_text[:10_000]}".lower()).strip()

    def _match_hoa_pool(pool: list[sqlite3.Row]) -> sqlite3.Row | None:
        hits = []
        for r in pool:
            hn = re.sub(r"[^a-z0-9]+", " ", str(r["hoa_name"] or "").lower()).strip()
            if len(hn) >= 4 and f" {hn} " in f" {norm_body} ":
                hits.append(r)
        return hits[0] if len(hits) == 1 else None

    if portal_id:
        clean_pt = str(portal_id).strip()
        pt_rows = conn.execute(
            "SELECT id, hoa_name, active FROM properties WHERE hoa_portal_id = ?",
            (clean_pt,),
        ).fetchall()
        if pt_rows:
            hit = _match_hoa_pool([r for r in pt_rows if r["hoa_name"]])
            if hit is not None:
                return str(hit["id"]) if hit["active"] else None
            return None

    rows = conn.execute("SELECT id, hoa_name, active FROM properties WHERE hoa_name IS NOT NULL").fetchall()
    hit = _match_hoa_pool(rows)
    return str(hit["id"]) if (hit is not None and hit["active"]) else None


def _reconcile_hoa_entry_type(
    conn: sqlite3.Connection,
    *,
    property_id: str,
    entry_date: str,
    external_ref: str,
    entry_type: str,
) -> str:
    """Keep one row per HOA payment across re-imports whose dues/assessment label differs.

    The ledger conflict key includes `entry_type`, so a payment labelled `hoa_assessment` in one export and `hoa_dues`
    in an overlapping export would otherwise be stored twice. `hoa_assessment` (which needed the charge row to be seen)
    wins: an existing dues row is relabelled, and a new dues label reuses an existing assessment row.
    """
    if entry_type not in {"hoa_dues", "hoa_assessment"}:
        return entry_type
    other = "hoa_assessment" if entry_type == "hoa_dues" else "hoa_dues"
    existing = conn.execute(
        """
        SELECT id FROM property_ledger_entries
        WHERE property_id = ? AND entry_date = ? AND external_ref = ? AND entry_type = ?
        """,
        (property_id, entry_date, external_ref, other),
    ).fetchone()
    if existing is None:
        return entry_type
    if entry_type == "hoa_dues":
        return "hoa_assessment"
    already_assessment = conn.execute(
        """
        SELECT 1 FROM property_ledger_entries
        WHERE property_id = ? AND entry_date = ? AND external_ref = ? AND entry_type = 'hoa_assessment'
        """,
        (property_id, entry_date, external_ref),
    ).fetchone()
    if already_assessment is not None:
        conn.execute("DELETE FROM property_ledger_entries WHERE id = ?", (existing["id"],))
    else:
        conn.execute(
            "UPDATE property_ledger_entries SET entry_type = 'hoa_assessment' WHERE id = ?",
            (existing["id"],),
        )
    return "hoa_assessment"


def parse_hoa_statement_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    portal_id: str | None = None,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse HOA Account Ledger CSV exports, deduplicating paired charge/payment lines cleanly."""
    loaded = _read_bounded_csv_lines(path)
    if loaded is None:
        return None
    raw_text, rows, _ = loaded
    hint = (parser_hint or "auto").strip().lower()

    portal_is_hoa = False
    if portal_id:
        p_row = conn.execute("SELECT portal_kind FROM property_portals WHERE id = ?", (portal_id,)).fetchone()
        portal_is_hoa = bool(p_row and str(p_row["portal_kind"]) == "hoa")

    def _is_hoa_header(norm: list[str], preamble_text: str) -> bool:
        has_date = _col_index(norm, ("date", "transaction date", "post date", "posted date", "payment date", "due date")) is not None
        has_money = (
            _col_index(norm, ("payment", "payments", "payment amount", "credit", "charge", "charges", "charge amount", "debit", "assessment", "dues", "amount"))
            is not None
        )
        if not (has_date and has_money):
            return False
        if hint == "hoa_statement" or portal_is_hoa:
            return True
        if _col_index(norm, ("assessment", "hoa dues", "dues", "association")) is not None:
            return True
        # Strictly check filename + preamble ABOVE the header row (never transaction data rows!)
        normalized_name = re.sub(r"[_-]+", " ", path.name)
        if HOA_MARKER_RE.search(normalized_name) or HOA_MARKER_RE.search(preamble_text):
            return True
        return False

    found = _find_header_row(rows, _is_hoa_header)
    if found is None:
        return None
    header_idx, headers, preamble = found

    used_cols: set[int] = set()

    def _claim(candidates: tuple[str, ...]) -> int | None:
        idx = _col_index(headers, candidates, exclude=used_cols)
        if idx is not None:
            used_cols.add(idx)
        return idx

    date_col = _claim(("date", "transaction date", "post date", "posted date", "payment date", "due date"))
    desc_col = _claim(("description", "memo", "charge type", "type", "item", "category"))
    bal_col = _claim(("balance", "running balance", "ending balance"))
    pay_col = _claim(("payment amount", "payment", "payments", "credit", "credits", "paid"))
    chg_col = _claim(("charge amount", "charge", "charges", "debit", "debits", "assessment", "dues"))
    amt_col = _claim(("amount", "total"))
    if date_col is None:
        return None

    # First pass: inspect whether ledger has explicit payment rows vs. charge-only rows to avoid double-counting!
    data_rows = rows[header_idx + 1 :]
    raw_records: list[dict[str, Any]] = []
    has_separate_pay_and_chg = pay_col is not None and chg_col is not None and pay_col != chg_col

    for row in data_rows:
        if len(row) <= date_col:
            continue
        dt = _safe_parse_csv_date(row[date_col])
        if not dt:
            continue
        raw_desc = row[desc_col].strip() if (desc_col is not None and desc_col < len(row)) else ""
        if raw_desc and re.search(r"^(?:beginning|opening|ending|closing|total)\s+balance\b", raw_desc, re.IGNORECASE):
            continue
        desc = _scrub_pii_text(raw_desc)

        def _num(col: int | None, row: list[str] = row) -> float:
            if col is None or col >= len(row):
                return 0.0
            parsed_num = _parse_optional_number(row[col])
            return parsed_num if parsed_num is not None else 0.0

        pay_s = _num(pay_col)
        chg_s = _num(chg_col)
        pay_v = abs(pay_s)
        chg_v = abs(chg_s)
        amt_v = _num(amt_col)
        bal_v: float | None = None
        if bal_col is not None and bal_col < len(row):
            parsed_bal = _parse_optional_number(row[bal_col])
            if parsed_bal is not None:
                bal_v = round(parsed_bal, 2)
        raw_records.append(
            {
                "entry_date": dt,
                "description": desc,
                "pay_v": pay_v,
                "chg_v": chg_v,
                "pay_s": pay_s,
                "chg_s": chg_s,
                "amt_v": amt_v,
                "ending_balance": bal_v,
                "reversal_desc": bool(raw_desc and REVERSAL_DESC_RE.search(raw_desc)),
            }
        )

    if not raw_records:
        return None

    # Collect special-assessment charge (date, amount) pairs so matching payments within 0..45 days inherit `hoa_assessment`
    # without mislabeling regular monthly/quarterly dues paid in the same calendar month.
    special_charges: list[tuple[date, float]] = []
    for r in raw_records:
        if SPECIAL_ASSESSMENT_RE.search(r["description"]):
            chg_amt = r["chg_v"] if r["chg_v"] > 0.01 else abs(r["amt_v"])
            if chg_amt > 0.01:
                try:
                    special_charges.append((date.fromisoformat(r["entry_date"]), round(chg_amt, 2)))
                except ValueError:
                    pass
    matched_special_indices: set[int] = set()

    def _matches_special_charge(entry_dt_str: str, pay_amt: float, description: str) -> bool:
        if SPECIAL_ASSESSMENT_RE.search(description):
            return True
        if re.search(r"\b(?:regular|monthly|quarterly|semi-?annual|annual)\s+(?:dues|assessment|hoa)\b", description, re.IGNORECASE):
            return False
        try:
            pay_dt = date.fromisoformat(entry_dt_str)
        except ValueError:
            return False
        for idx_sc, (chg_dt, chg_amt) in enumerate(special_charges):
            if idx_sc in matched_special_indices:
                continue
            delta_days = (pay_dt - chg_dt).days
            if 0 <= delta_days <= 45 and abs(pay_amt - chg_amt) <= 0.05:
                matched_special_indices.add(idx_sc)
                return True
        return False

    selected_entries: list[dict[str, Any]] = []
    if has_separate_pay_and_chg:
        # Payment reversals / NSF returns may be posted to the charge column: keep them so they cancel their payment
        pay_rows = [
            r
            for r in raw_records
            if r["pay_v"] > 0.01 or (r["reversal_desc"] and r["chg_v"] > 0.01 and HOA_PAYMENT_ROW_RE.search(r["description"]))
        ]
        use_rows = pay_rows if pay_rows else [r for r in raw_records if r["chg_v"] > 0.01]
        use_rows = _net_reversal_rows(
            [
                {
                    **r,
                    "_val": round((r["pay_v"] or r["chg_v"]) if pay_rows else r["chg_v"], 2),
                    "_signed": (r["pay_s"] or -r["chg_s"]) if pay_rows else r["chg_s"],
                    "_reversal_desc": r["reversal_desc"],
                }
                for r in use_rows
            ],
            amount_key="_val",
        )
        for r in use_rows:
            val = r["_val"]
            is_special = (
                _matches_special_charge(r["entry_date"], val, r["description"])
                if pay_rows
                else bool(SPECIAL_ASSESSMENT_RE.search(r["description"]))
            )
            selected_entries.append(
                {
                    "entry_date": r["entry_date"],
                    "entry_type": "hoa_assessment" if is_special else "hoa_dues",
                    "amount_total": val,
                    "ending_balance": r["ending_balance"],
                    "description": r["description"] or ("HOA Special Assessment" if is_special else "HOA Dues"),
                }
            )
    else:
        # Single amount column: distinguish payment-only vs. paired charge+payment ledgers cleanly
        payment_like = [r for r in raw_records if HOA_PAYMENT_ROW_RE.search(r["description"]) and abs(r["amt_v"] or r["pay_v"] or r["chg_v"]) > 0.01]
        charge_like = [r for r in raw_records if HOA_CHARGE_ROW_RE.search(r["description"]) and not HOA_PAYMENT_ROW_RE.search(r["description"]) and abs(r["amt_v"] or r["chg_v"]) > 0.01]
        if payment_like and charge_like:
            use_rows = payment_like
        elif payment_like:
            use_rows = payment_like
        else:
            use_rows = [r for r in raw_records if abs(r["amt_v"] or r["pay_v"] or r["chg_v"]) > 0.01]
        use_rows = _net_reversal_rows(
            [
                {
                    **r,
                    "_val": round(abs(r["pay_v"] or r["amt_v"] or r["chg_v"]), 2),
                    "_signed": r["pay_s"] or r["amt_v"] or r["chg_s"],
                    "_reversal_desc": r["reversal_desc"],
                }
                for r in use_rows
            ],
            amount_key="_val",
        )

        for r in use_rows:
            val = r["_val"]
            if val <= 0.01:
                continue
            is_special = (
                _matches_special_charge(r["entry_date"], val, r["description"])
                if bool(payment_like and charge_like)
                else bool(SPECIAL_ASSESSMENT_RE.search(r["description"]))
            )
            selected_entries.append(
                {
                    "entry_date": r["entry_date"],
                    "entry_type": "hoa_assessment" if is_special else "hoa_dues",
                    "amount_total": val,
                    "ending_balance": r["ending_balance"],
                    "description": r["description"] or ("HOA Special Assessment" if is_special else "HOA Dues"),
                }
            )

    if not selected_entries:
        return None

    hoa_name_m = re.search(
        r"(?:Association|HOA|Community)(?:[ \t]+Name)?[ \t]{0,16}[:\-][ \t]{0,16}([^\r\n]+)",
        preamble,
        re.IGNORECASE,
    )
    hoa_name = _sanitize_entity_name(hoa_name_m.group(1)) if hoa_name_m else None
    prop_id = _resolve_hoa_property_id(
        conn,
        default_property_id=default_property_id,
        portal_id=portal_id,
        hoa_name=hoa_name,
        raw_text=f"{path.name}\n{preamble}\n{raw_text[:4096]}",
    )

    eur_hits = len(re.findall(r"€|\bEUR\b", raw_text[:4096]))
    usd_hits = len(re.findall(r"\$|\bUSD\b", raw_text[:4096]))
    ccy = "EUR" if eur_hits > usd_hits else "USD"

    summary: dict[str, Any] = {
        "record_type": "hoa_ledger",
        "hoa_name": hoa_name,
        "rows_parsed": len(selected_entries),
        "total_amount": round(sum(e["amount_total"] for e in selected_entries), 2),
        "currency": ccy,
        "earliest_date": min(e["entry_date"] for e in selected_entries),
        "latest_date": max(e["entry_date"] for e in selected_entries),
        "warnings": [],
    }

    if prop_id is None:
        summary["property_id"] = None
        summary["persisted_entries"] = 0
        summary["requires_review"] = True
        summary["warnings"].append(
            f"Parsed {len(selected_entries)} HOA ledger row(s) from '{path.name}', "
            "but could not unambiguously match an active property."
        )
        return "hoa_csv", summary

    prop_row = conn.execute("SELECT hoa_name, currency FROM properties WHERE id = ?", (prop_id,)).fetchone()
    eff_ccy = str(prop_row["currency"] or ccy).upper() if prop_row else ccy
    eff_payee = hoa_name or (str(prop_row["hoa_name"]) if (prop_row and prop_row["hoa_name"]) else "HOA")
    summary["currency"] = eff_ccy

    for e in selected_entries:
        ext_ref = f"hoa:{prop_id}:{e['entry_date']}:{e['amount_total']:.2f}"
        repo.upsert_property_ledger_entry(
            {
                "property_id": prop_id,
                "entry_date": e["entry_date"],
                "period_month": e["entry_date"][:7],
                "entry_type": _reconcile_hoa_entry_type(
                    conn,
                    property_id=prop_id,
                    entry_date=e["entry_date"],
                    external_ref=ext_ref,
                    entry_type=e["entry_type"],
                ),
                "currency": eff_ccy,
                "amount_total": e["amount_total"],
                "ending_balance": e["ending_balance"],
                "payee": eff_payee,
                "description": e["description"],
                "external_ref": ext_ref,
                "source": "hoa_csv",
                "source_document_id": document_id,
            },
            conn=conn,
        )

    summary["property_id"] = prop_id
    summary["persisted_entries"] = len(selected_entries)
    summary["matched_property_ids"] = [prop_id]
    return "hoa_csv", summary


def parse_hoa_statement_text(
    text: str,
    filename: str = "",
    *,
    parser_hint: str = "auto",
) -> tuple[str, dict[str, Any]] | None:
    """Deterministically parse extracted HOA billing statement / payment receipt PDF text."""
    if not text or not text.strip():
        return None
    bounded = text[:MAX_TEXT_CHARS]
    hint = (parser_hint or "auto").strip().lower()
    normalized_fn = re.sub(r"[_-]+", " ", filename)
    combined = f"{normalized_fn}\n{bounded}"

    # Never hijack IRS tax forms, mortgage statements, or AppFolio/Propertyware owner statements
    if hint != "hoa_statement":
        if (
            FORM_1099_DIV_RE.search(combined)
            or FORM_1099_INT_RE.search(combined)
            or FORM_1099_B_RE.search(combined)
            or FORM_1098_RE.search(combined)
            or MORTGAGE_KEYWORDS_RE.search(combined)
            or APPFOLIO_MARKER_RE.search(combined)
            or PROPERTYWARE_MARKER_RE.search(combined)
            or OWNER_STATEMENT_RE.search(combined)
        ):
            return None
        if not HOA_MARKER_RE.search(combined):
            return None

    date_m = re.search(
        r"(?:Payment\s+Date|Statement\s+Date|Billing\s+Date|Due\s+Date|Date)\s*[:\-]\s*"
        r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4})",
        bounded,
        re.IGNORECASE,
    )
    entry_date = _parse_human_date(date_m.group(1)) if date_m else None
    if not entry_date:
        mo = _extract_statement_month(bounded, filename)
        if mo:
            entry_date = f"{mo}-01"
    if not entry_date:
        return None

    special_amt = _extract_first_amount(
        bounded,
        [
            rf"\b(?:Special\s+Assessment|Capital\s+Assessment|Roof\s+Assessment|Reserve\s+Assessment|One-?Time\s+Assessment)(?:\s+Due)?\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        ],
    )
    candidate_patterns = [
        rf"\b(?:Payment\s+Received|Amount\s+Paid|Total\s+Paid|Payment\s+Amount)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        rf"\b(?:HOA\s+Dues(?:\s+Due)?|Association\s+Dues(?:\s+Due)?|(?:Monthly|Quarterly|Semi-?Annual|Annual)\s+(?:Assessment|Dues)(?:\s+Due)?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        rf"\b(?:Special\s+Assessment(?:\s+Due)?|Capital\s+Assessment(?:\s+Due)?)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
        rf"\b(?:Total\s+Amount\s+Due|Amount\s+Due)\b{_OPT_PAREN_LABEL}{_VAL_SEP}{MONEY_TOKEN}",
    ]
    amount: float | None = None
    matched_idx = -1
    for pat_idx, pat in enumerate(candidate_patterns):
        val = _extract_first_amount(bounded, [pat])
        if val is not None and abs(val) > 0.01:
            amount = val
            matched_idx = pat_idx
            break
    if amount is None or abs(amount) <= 0.01:
        return None

    hoa_name_m = re.search(
        r"(?:Association|HOA|Payable[ \t]+To|Community)(?:[ \t]+Name)?[ \t]{0,16}[:\-][ \t]{0,16}([^\r\n]+)",
        bounded,
        re.IGNORECASE,
    )
    hoa_name = _sanitize_entity_name(hoa_name_m.group(1)) if hoa_name_m else None
    if special_amt is not None:
        is_special = abs(special_amt) > 0.01
    elif re.search(r"\bno\s+special\s+assessment\b", bounded, re.IGNORECASE):
        is_special = False
    else:
        is_special = bool(SPECIAL_ASSESSMENT_RE.search(bounded))

    eur_hits = len(re.findall(r"€|\bEUR\b", bounded))
    usd_hits = len(re.findall(r"\$|\bUSD\b", bounded))
    ccy = "EUR" if eur_hits > usd_hits else "USD"

    # A statement listing both regular dues and a special assessment yields two entries: dues (primary) + assessment.
    entry_type = "hoa_assessment" if is_special else "hoa_dues"
    primary_amount = round(abs(amount), 2)
    special_extra: float | None = None
    if special_amt is not None and abs(special_amt) > 0.01 and matched_idx != 2:
        sa = round(abs(special_amt), 2)
        # Dues line matched directly; otherwise a paid/due total includes the assessment, so the remainder is dues
        dues_part = primary_amount if matched_idx == 1 else round(primary_amount - sa, 2)
        if dues_part > 0.01:
            entry_type = "hoa_dues"
            primary_amount = dues_part
            special_extra = sa
        else:
            primary_amount = sa

    return (
        "hoa_pdf",
        {
            "record_type": "hoa_statement",
            "entry_type": entry_type,
            "entry_date": entry_date,
            "period_month": entry_date[:7],
            "amount_total": primary_amount,
            "special_assessment_amount": special_extra,
            "currency": ccy,
            "hoa_name": hoa_name,
            "warnings": [],
        },
    )


def parse_hoa_statement_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    portal_id: str | None = None,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Extract and parse an HOA statement PDF, upserting into `property_ledger_entries` on match."""
    full_text = extract_pdf_text_bounded(path)
    if not full_text:
        return None
    parsed = parse_hoa_statement_text(full_text, filename=path.name, parser_hint=parser_hint)
    if parsed is None:
        return None
    parser_name, summary = parsed

    prop_id = _resolve_hoa_property_id(
        conn,
        default_property_id=default_property_id,
        portal_id=portal_id,
        hoa_name=summary.get("hoa_name"),
        raw_text=f"{path.name}\n{full_text}",
    )
    summary["property_id"] = prop_id
    if prop_id is None:
        summary["persisted_entries"] = 0
        summary["requires_review"] = True
        summary.setdefault("warnings", []).append(
            f"Unmatched HOA statement '{summary.get('hoa_name') or path.name}': "
            "configure hoa_name/hoa_portal_id or confirm via record_parsed_statement."
        )
        return parser_name, summary

    prop_row = conn.execute("SELECT hoa_name, currency FROM properties WHERE id = ?", (prop_id,)).fetchone()
    eff_ccy = str(prop_row["currency"] or summary["currency"]).upper() if prop_row else summary["currency"]
    eff_payee = summary.get("hoa_name") or (str(prop_row["hoa_name"]) if (prop_row and prop_row["hoa_name"]) else "HOA")
    summary["currency"] = eff_ccy

    pdf_entries: list[tuple[str, float]] = [(str(summary["entry_type"]), float(summary["amount_total"]))]
    if summary.get("special_assessment_amount"):
        pdf_entries.append(("hoa_assessment", float(summary["special_assessment_amount"])))
    for e_type, e_amt in pdf_entries:
        ext_ref = f"hoa:{prop_id}:{summary['entry_date']}:{e_amt:.2f}"
        e_type = _reconcile_hoa_entry_type(
            conn,
            property_id=prop_id,
            entry_date=summary["entry_date"],
            external_ref=ext_ref,
            entry_type=e_type,
        )
        repo.upsert_property_ledger_entry(
            {
                "property_id": prop_id,
                "entry_date": summary["entry_date"],
                "period_month": summary["period_month"],
                "entry_type": e_type,
                "currency": eff_ccy,
                "amount_total": e_amt,
                "payee": eff_payee,
                "description": f"HOA {'Special Assessment' if e_type == 'hoa_assessment' else 'Dues'} ({summary['period_month']})",
                "external_ref": ext_ref,
                "source": "hoa_pdf",
                "source_document_id": document_id,
            },
            conn=conn,
        )
    summary["persisted_entries"] = len(pdf_entries)
    summary["matched_property_ids"] = [prop_id]
    return parser_name, summary


# ── 3. Property Manager Owner Statement CSV Parser ────────────────────────────


def parse_pm_owner_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    default_property_id: str | None = None,
    portal_id: str | None = None,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse AppFolio / Propertyware Owner Statement CSV exports (single or multi-property, multi-month)."""
    _ = repo
    loaded = _read_bounded_csv_lines(path)
    if loaded is None:
        return None
    raw_text, rows, _ = loaded
    hint = (parser_hint or "auto").strip().lower()

    def _is_pm_header(norm: list[str], _preamble_text: str) -> bool:
        has_period = _col_index(norm, ("month", "period", "statement month", "date")) is not None
        has_rent = _col_index(norm, ("gross rent", "rental income", "rent income", "rent collected")) is not None
        has_mgmt = _col_index(norm, ("management fee", "mgmt fee", "property management fee")) is not None
        if not has_period:
            return False
        if has_rent and has_mgmt:
            return True
        if hint in {"appfolio_pdf", "propertyware_pdf"} and (has_rent or has_mgmt):
            return True
        return False

    found = _find_header_row(rows, _is_pm_header)
    if found is None:
        return None
    header_idx, headers, preamble = found

    used_cols: set[int] = set()

    def _claim(candidates: tuple[str, ...], *, exact_only: bool = False) -> int | None:
        idx = _col_index(headers, candidates, exclude=used_cols, exact_only=exact_only)
        if idx is not None:
            used_cols.add(idx)
        return idx

    # Exact header match only: substring matching would claim e.g. 'Property Management Fee' as the property column
    prop_col = _claim(
        ("property", "property name", "property address", "portfolio", "building", "unit"),
        exact_only=True,
    )
    mo_col = _claim(("month", "period", "statement month", "date"))
    beg_col = _claim(("beginning reserve", "beginning cash", "opening reserve"))
    end_col = _claim(("ending reserve", "ending cash", "closing reserve"))
    rent_col = _claim(("gross rent", "rental income", "rent income", "rent collected"))
    contrib_col = _claim(("owner contribution", "owner contributions", "contribution from owner"))
    vac_col = _claim(("vacancy", "vacancy loss"))
    mgmt_col = _claim(("management fee", "mgmt fee", "property management fee"))
    rep_col = _claim(("repairs", "repairs & maintenance", "repairs and maintenance", "maintenance"))
    capex_col = _claim(("capex", "capital expenditure", "capital improvements"))
    tih_col = _claim(("taxes insurance hoa", "taxes/ins/hoa", "taxes & insurance", "hoa"))
    util_col = _claim(("utilities", "utilities & other", "other expenses"))
    debt_col = _claim(("debt service", "mortgage payment"))
    draw_col = _claim(("owner draw", "owner distribution", "owner disbursement"))
    if mo_col is None:
        return None

    eur_hits = len(re.findall(r"€|\bEUR\b", raw_text[:4096]))
    usd_hits = len(re.findall(r"\$|\bUSD\b", raw_text[:4096]))
    gbp_hits = len(re.findall(r"£|\bGBP\b", raw_text[:4096]))
    explicit_ccy: str | None = None
    if max(eur_hits, usd_hits, gbp_hits) > 0:
        if gbp_hits > eur_hits and gbp_hits > usd_hits:
            explicit_ccy = "GBP"
        elif eur_hits > usd_hits:
            explicit_ccy = "EUR"
        else:
            explicit_ccy = "USD"
    source_tag = "propertyware_csv" if (hint == "propertyware_pdf" or PROPERTYWARE_MARKER_RE.search(f"{path.name}\n{preamble}")) else "appfolio_csv"

    persisted = 0
    matched_ids: set[str] = set()
    unmatched: list[str] = []

    for row in rows[header_idx + 1 :]:
        if len(row) <= mo_col:
            continue
        raw_mo = row[mo_col].strip()
        if re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", raw_mo):
            mo: str | None = raw_mo
        else:
            dt = _safe_parse_csv_date(raw_mo)
            mo = dt[:7] if dt else _extract_statement_month(raw_mo, "")
        if not mo:
            continue

        def _f(col: int | None, row: list[str] = row) -> float:
            if col is None or col >= len(row):
                return 0.0
            parsed_num = _parse_optional_number(row[col])
            return abs(parsed_num) if parsed_num is not None else 0.0

        def _opt_f(col: int | None, row: list[str] = row) -> float | None:
            if col is None or col >= len(row):
                return None
            parsed_num = _parse_optional_number(row[col])
            return round(parsed_num, 2) if parsed_num is not None else None

        raw_prop_name = _sanitize_entity_name(row[prop_col]) if (prop_col is not None and prop_col < len(row)) else None
        if prop_col is not None and not raw_prop_name:
            unmatched.append(mo)
            continue
        prop_id = resolve_matching_property_id(
            conn,
            default_property_id=default_property_id if prop_col is None else None,
            property_name=raw_prop_name,
            raw_text=preamble if prop_col is None else None,
            portal_id=portal_id,
        )
        if prop_id is None:
            unmatched.append(raw_prop_name or mo)
            continue

        prop_ccy_row = conn.execute("SELECT currency FROM properties WHERE id = ?", (prop_id,)).fetchone()
        row_ccy = explicit_ccy or (str(prop_ccy_row["currency"]).upper() if (prop_ccy_row and prop_ccy_row["currency"]) else "USD")

        beg_res = _opt_f(beg_col)
        end_res = _opt_f(end_col)
        g_rent = _f(rent_col)
        contrib = _f(contrib_col)
        vac = _f(vac_col)
        mgmt = _f(mgmt_col)
        rep = _f(rep_col)
        cap = _f(capex_col)
        tih = _f(tih_col)
        util = _f(util_col)
        debt = _f(debt_col)
        draw = _f(draw_col)
        chk_ok = False
        if beg_res is not None and end_res is not None:
            exp_end = beg_res + contrib + g_rent - vac - mgmt - rep - cap - tih - util - debt - draw
            chk_ok = abs(exp_end - end_res) <= 0.05

        upsert_owner_statement_cashflow(
            conn,
            property_id=prop_id,
            summary={
                "month": mo,
                "currency": row_ccy,
                "gross_rent": round(g_rent, 2),
                "vacancy_loss": round(vac, 2),
                "management_fee": round(mgmt, 2),
                "repairs_maintenance": round(rep, 2),
                "capex": round(cap, 2),
                "taxes_insurance_hoa": round(tih, 2),
                "utilities_other": round(util, 2),
                "debt_service": round(debt, 2),
                "owner_draw": round(draw, 2),
                "beginning_reserve": beg_res,
                "ending_reserve": end_res,
                "checksum_verified": chk_ok,
            },
            source=source_tag,
            document_id=document_id,
        )
        persisted += 1
        matched_ids.add(prop_id)

    if persisted == 0 and not unmatched:
        return None

    summary: dict[str, Any] = {
        "record_type": "property_cashflow_csv",
        "source": source_tag,
        "persisted_rows": persisted,
        "matched_property_ids": sorted(matched_ids),
        "unmatched_rows": unmatched[:25],
        "warnings": [],
    }
    if unmatched:
        summary["requires_review"] = True
        summary["warnings"].append(
            f"{len(unmatched)} row(s) in '{path.name}' could not match an active rental property."
        )
    return source_tag, summary
