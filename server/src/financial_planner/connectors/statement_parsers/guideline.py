"""Deterministic parsers for Guideline / Gusto 401(k) CSV exports and Quarterly/Annual PDF statements.

Supports:
- Transaction Report CSV (`dc_participant_transaction_list.csv`)
- Annual Summary CSV (`dc_participant_annual_summary.csv`)
- Quarterly / Annual Statement PDFs (`Gusto-statement-*.pdf` / Guideline RK, LLC)

Splits balances, holdings, and transactions cleanly into separate Pre-Tax (`tax_deferred`) and
Roth (`tax_free`) 401(k) ledger accounts under the `guideline` institution.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, utc_now_iso
from ..asset_classification import infer_asset_category
from ..market_data import normalize_ticker_for_yahoo
from .broker_csv_ofx import (
    _ensure_import_account,
    _resolve_import_institution_id,
    normalize_date_str,
    parse_number,
)

MAX_GUIDELINE_CSV_BYTES = 25 * 1024 * 1024
MAX_GUIDELINE_CSV_ROWS = 100_000
MAX_GUIDELINE_CSV_COLS = 64
MAX_GUIDELINE_PDF_BYTES = 25 * 1024 * 1024
MAX_GUIDELINE_PDF_PAGES = 40
MAX_GUIDELINE_TEXT_CHARS = 500_000

_GUIDELINE_TX_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {
        "requested date",
        "fulfilled date",
        "transaction type",
        "pre-tax",
        "roth",
        "employer",
        "total",
        "transaction id",
    }
)

_GUIDELINE_ANNUAL_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {
        "category",
        "pre-tax",
        "pre-tax basis",
        "roth",
        "roth basis",
        "employer",
        "employer basis",
        "basis",
        "total",
    }
)

_PRETAX_ACCOUNT_ID = "guideline_401k_pretax"
_ROTH_ACCOUNT_ID = "guideline_401k_roth"

_DATE_RANGE_RE = re.compile(
    r"([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4})\s*[-–].{0,160}?([A-Za-z]+\s+\d{1,2}(?:st|nd|rd|th)?,\s+\d{4})",
    re.IGNORECASE | re.DOTALL,
)
_ROTH_BASIS_RE = re.compile(r"Roth\s+Basis:\s*(\$[\d,]+\.\d{2})", re.IGNORECASE)
_TOTAL_RETIREMENT_BAL_RE = re.compile(r"TOTAL\s+RETIREMENT\s+BALANCE\s*\n\s*(\$[\d,]+\.\d{2})", re.IGNORECASE)
_SUMMARY_TOTAL_BAL_RE = re.compile(r"^Total\s+Balance\s+(\$[\d,]+\.\d{2})", re.MULTILINE | re.IGNORECASE)
_SUMMARY_PRETAX_RE = re.compile(r"^Pre-tax\s+(\$[\d,]+\.\d{2})", re.MULTILINE | re.IGNORECASE)
_SUMMARY_ROTH_RE = re.compile(r"^Roth\s+(\$[\d,]+\.\d{2})", re.MULTILINE | re.IGNORECASE)
_SUMMARY_EMPLOYER_PRETAX_RE = re.compile(r"^Employer\s+Pre-tax\s+(\$[\d,]+\.\d{2})", re.MULTILINE | re.IGNORECASE)
_PLAN_HEADER_RE = re.compile(
    r"(?:Quarterly|Annual)\s+Statement(?:\s+Q[1-4]\s+\d{4}|\s+\d{4})?\s+([^\r\n]+?401\(k\)(?:\s+Plan)?)",
    re.IGNORECASE,
)
_FUND_HEADER_RE = re.compile(r"FUND\s+START\s+BOUGHT\s+SOLD\s+INCOME\s+ACTIVITY\s+END", re.IGNORECASE)
_FUND_TICKER_START_RE = re.compile(r"^([A-Z]{2,6})(?:\s+(-?\$[\d,]+\.\d{2}.*))?$")
_DOLLAR_TOKEN_RE = re.compile(r"-?\$[\d,]+\.\d{2}")
_START_END_DOLLAR_OR_DASH_RE = re.compile(r"-?\$[\d,]+\.\d{2}|(?<!\S)-(?!\S)")
_SHARES_TOKEN_RE = re.compile(r"([\d,]+\.\d+)\s+shares\b", re.IGNORECASE)
_SHARES_OR_DASH_RE = re.compile(r"(?:[\d,]+\.\d+\s+shares\b|(?<!\S)-(?:\s+shares)?(?!\S))", re.IGNORECASE)


def _clamp_zero(val: float) -> float:
    """Clamp negative zero `-0.0` to `+0.0`."""
    return 0.0 if abs(val) < 1e-9 else val


def _clean_guideline_number(raw: str | None) -> float:
    """Parse a Guideline CSV/PDF number, stripping any leading Excel apostrophe escape."""
    if raw is None:
        return 0.0
    s = str(raw).strip()
    if s.startswith("'"):
        s = s[1:].strip()
    return _clamp_zero(parse_number(s, eu_locale=False))


def _parse_guideline_date(raw: str | None) -> str | None:
    """Parse Guideline human-readable (`Dec 1, 2026`, `September 30, 2026`) or ISO/slash dates."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s_no_ord = re.sub(r"(\d{1,2})(?:st|nd|rd|th)\b", r"\1", s, flags=re.IGNORECASE)
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s_no_ord, fmt).date().isoformat()
        except ValueError:
            continue
    if re.match(r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}|\d{8})$", s):
        norm = normalize_date_str(s, day_first=False)
        try:
            return datetime.strptime(norm, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return None
    return None


def _map_guideline_tx_type(raw_type: str, amount: float) -> tuple[str, str, float, int]:
    """Map a Guideline transaction type to `(tx_type, category, signed_amount, is_internal_transfer)`."""
    t = raw_type.strip().lower()
    if "dividend" in t:
        return "dividend", "Dividend", _clamp_zero(amount), 0
    if "interest" in t:
        return "interest", "Interest", _clamp_zero(amount), 0
    # Check outflows before contribution/rollover inflows so "Rollover distribution" / "Rollover out"
    # is never misclassified as a positive deposit.
    if "distribution" in t or "withdrawal" in t or "rollover out" in t:
        signed = amount if amount < 0 else -amount
        return "withdrawal", "Withdrawal", _clamp_zero(signed), 0
    if "contribution" in t or "deferral" in t or "safe harbor" in t or "rollover" in t:
        return "deposit", "Contribution", _clamp_zero(amount), 0
    if "fee" in t:
        if "refund" in t or "rebate" in t or "credit" in t:
            return "fee", "Fee", _clamp_zero(abs(amount)), 0
        # Guideline transaction exports report fees as positive numbers; negate positive fees to outflow.
        return "fee", "Fee", _clamp_zero(-abs(amount)), 0
    if "rebalance" in t or "transfer" in t or "exchange" in t:
        return "transfer", "Rebalance", _clamp_zero(amount), 1
    return "other", raw_type.strip() or "Uncategorized", _clamp_zero(amount), 0


def _split_holding_by_bucket(
    *,
    total_qty: float,
    total_mv: float,
    pretax_ratio: float,
    need_pretax: bool,
    need_roth: bool,
    pretax_acc_id: str,
    roth_acc_id: str,
) -> list[tuple[str, float, float]]:
    """Allocate a holding's shares and market value across Pre-Tax and Roth buckets with exact cent reconciliation."""
    allocations: list[tuple[str, float, float]] = []
    if need_pretax and need_roth:
        pt_mv = _clamp_zero(round(total_mv * pretax_ratio, 2))
        rt_mv = _clamp_zero(round(total_mv - pt_mv, 2))
        pt_qty = _clamp_zero(round(total_qty * pretax_ratio, 6))
        rt_qty = _clamp_zero(round(total_qty - pt_qty, 6))
        allocations.append((pretax_acc_id, pt_qty, pt_mv))
        allocations.append((roth_acc_id, rt_qty, rt_mv))
    elif need_pretax:
        allocations.append((pretax_acc_id, _clamp_zero(round(total_qty, 6)), _clamp_zero(round(total_mv, 2))))
    elif need_roth:
        allocations.append((roth_acc_id, _clamp_zero(round(total_qty, 6)), _clamp_zero(round(total_mv, 2))))
    return allocations


def _read_bounded_csv_text(path: Path) -> str | None:
    """Read UTF-8-SIG text up to `MAX_GUIDELINE_CSV_BYTES`, returning None if oversized or unreadable."""
    try:
        if path.stat().st_size > MAX_GUIDELINE_CSV_BYTES:
            return None
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None


def _ensure_guideline_bucket_accounts(
    repo: LedgerRepository,
    *,
    need_pretax: bool,
    need_roth: bool,
    plan_name: str = "Guideline 401(k)",
    pretax_balance_as_of: str | None = None,
    roth_balance_as_of: str | None = None,
    ensure_reactivate: bool = False,
    conn: sqlite3.Connection,
) -> tuple[str, str, list[str]]:
    """Ensure the canonical Pre-Tax and Roth Guideline 401(k) accounts exist and return their IDs."""
    target_inst_id = _resolve_import_institution_id(repo, conn=conn, hints=["guideline"])
    existing = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    warnings: list[str] = []
    specs = [
        (need_pretax, _PRETAX_ACCOUNT_ID, f"{plan_name} (Pre-Tax)", "tax_deferred", pretax_balance_as_of),
        (need_roth, _ROTH_ACCOUNT_ID, f"{plan_name} (Roth)", "tax_free", roth_balance_as_of),
    ]
    for needed, acc_id, acc_name, tax_bucket, bal_as_of in specs:
        if not needed:
            continue
        prev = existing.get(acc_id)
        is_inactive = prev is not None and not prev.get("active")
        # Preserve existing balance_local & balance_as_of when reactivating from CSV (bal_as_of is None);
        # pass balance_local=0.0 when advancing balance_as_of from PDF so `_ensure_import_account`
        # does not short-circuit on `balance_local is None`.
        if bal_as_of is not None:
            bal_arg: float | None = 0.0
            resolved_as_of: str | None = bal_as_of
        elif is_inactive and prev is not None:
            bal_arg = float(prev.get("balance_local") or 0.0)
            resolved_as_of = str(prev.get("balance_as_of") or "") or None
        elif ensure_reactivate:
            bal_arg = 0.0
            resolved_as_of = None
        else:
            bal_arg = None
            resolved_as_of = None
        w = _ensure_import_account(
            repo,
            acc_id,
            name=acc_name,
            account_type="401k",
            tax_bucket=tax_bucket,
            currency="USD",
            balance_local=bal_arg,
            balance_as_of=resolved_as_of,
            preserve_existing_currency=True,
            target_institution_id=target_inst_id,
            conn=conn,
        )
        if w:
            warnings.append(w)
    return _PRETAX_ACCOUNT_ID, _ROTH_ACCOUNT_ID, warnings


def parse_guideline_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse Guideline Transaction Report or Annual Summary CSV exports into Pre-Tax / Roth accounts."""
    raw_text = _read_bounded_csv_text(path)
    if not raw_text:
        return None

    try:
        reader = csv.DictReader(io.StringIO(raw_text))
        if not reader.fieldnames or len(reader.fieldnames) > MAX_GUIDELINE_CSV_COLS:
            return None
        headers = {h.strip().lower(): h for h in reader.fieldnames if h and h.strip()}
        headers_lower = set(headers.keys())

        # 1. Transaction Report CSV (`dc_participant_transaction_list.csv`)
        if _GUIDELINE_TX_REQUIRED_HEADERS.issubset(headers_lower):
            rows: list[dict[str, str | None]] = []
            for idx, row in enumerate(reader):
                if idx >= MAX_GUIDELINE_CSV_ROWS:
                    return None
                rows.append(row)
    except csv.Error:
        return None

    if _GUIDELINE_TX_REQUIRED_HEADERS.issubset(headers_lower):

        req_col = headers["requested date"]
        ful_col = headers["fulfilled date"]
        type_col = headers["transaction type"]
        pretax_col = headers["pre-tax"]
        roth_col = headers["roth"]
        emp_col = headers["employer"]
        total_col = headers["total"]
        txid_col = headers["transaction id"]

        after_tax_col = headers.get("after-tax") or headers.get("after_tax")
        parsed_rows: list[tuple[str, str, float, float, str]] = []
        seen_fallback_counts: dict[tuple[str, str, str, str], int] = {}
        need_pretax = False
        need_roth = False
        for row in rows:
            booking_date = _parse_guideline_date(row.get(ful_col)) or _parse_guideline_date(row.get(req_col))
            if booking_date is None:
                continue
            raw_type = (row.get(type_col) or "").strip()
            pretax_val = _clean_guideline_number(row.get(pretax_col))
            emp_val = _clean_guideline_number(row.get(emp_col))
            roth_val = _clean_guideline_number(row.get(roth_col))
            after_tax_val = _clean_guideline_number(row.get(after_tax_col)) if after_tax_col else 0.0
            total_val = _clean_guideline_number(row.get(total_col))
            pretax_leg = round(pretax_val + emp_val, 2)
            roth_leg = round(roth_val, 2)
            # Route rows with non-zero After-tax or unattributed Total to needs_review instead of dropping/mis-bucketing.
            if abs(after_tax_val) >= 1e-9 or (
                abs(pretax_leg) < 1e-9 and abs(roth_leg) < 1e-9 and abs(total_val) >= 1e-9
            ):
                return None
            # If Pre-tax/Employer/Roth/Total columns are all zero, do not fabricate a bucket split.
            if abs(pretax_leg) < 1e-9 and abs(roth_leg) < 1e-9:
                continue
            txn_id = (row.get(txid_col) or "").strip()
            if not txn_id:
                content_key = (booking_date, raw_type.lower(), f"{pretax_leg:.2f}", f"{roth_leg:.2f}")
                occ = seen_fallback_counts.get(content_key, 0)
                seen_fallback_counts[content_key] = occ + 1
                digest = hashlib.sha256("|".join(content_key).encode("utf-8")).hexdigest()[:12]
                txn_id = f"row_{digest}_{occ}"
            if abs(pretax_leg) >= 1e-9:
                need_pretax = True
            if abs(roth_leg) >= 1e-9:
                need_roth = True
            parsed_rows.append((booking_date, raw_type, pretax_leg, roth_leg, txn_id))

        pretax_acc_id, roth_acc_id, warnings = _ensure_guideline_bucket_accounts(
            repo,
            need_pretax=need_pretax,
            need_roth=need_roth,
            conn=conn,
        )

        ingested = 0
        accounts_touched: list[str] = []
        for booking_date, raw_type, pretax_leg, roth_leg, txn_id in parsed_rows:
            legs: list[tuple[str, str, float]] = []
            if abs(pretax_leg) >= 1e-9:
                legs.append((pretax_acc_id, "pretax", pretax_leg))
            if abs(roth_leg) >= 1e-9:
                legs.append((roth_acc_id, "roth", roth_leg))
            for acc_id, leg_tag, leg_amt in legs:
                tx_type, category, signed_amt, is_internal = _map_guideline_tx_type(raw_type, leg_amt)
                amt_eur = round(signed_amt / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else round(signed_amt, 2)
                repo.upsert_transaction(
                    {
                        "account_id": acc_id,
                        "external_tx_id": f"guideline:{txn_id}:{leg_tag}",
                        "booking_date": booking_date,
                        "amount_local": round(signed_amt, 2),
                        "currency": "USD",
                        "amount_usd": round(signed_amt, 2),
                        "amount_eur": amt_eur,
                        "merchant": "Guideline 401(k)",
                        "description": f"{raw_type} ({leg_tag})" if raw_type else f"Guideline {leg_tag}",
                        "category": category,
                        "tx_type": tx_type,
                        "is_internal_transfer": is_internal,
                        "source": "guideline_csv",
                        "source_document_id": document_id,
                    },
                    conn=conn,
                )
                ingested += 1
                if acc_id not in accounts_touched:
                    accounts_touched.append(acc_id)

        summary: dict[str, Any] = {
            "record_type": "brokerage_transactions",
            "profile": "guideline_transaction_csv",
            "accounts": accounts_touched,
            "transactions_ingested": ingested,
        }
        if warnings:
            summary["warnings"] = warnings
        return "guideline_csv", summary

    # 2. Annual Summary CSV (`dc_participant_annual_summary.csv`)
    if _GUIDELINE_ANNUAL_REQUIRED_HEADERS.issubset(headers_lower):
        cat_col = headers["category"]
        pretax_col = headers["pre-tax"]
        roth_col = headers["roth"]
        emp_col = headers["employer"]
        total_col = headers["total"]
        categories: dict[str, dict[str, float]] = {}
        try:
            for idx, row in enumerate(reader):
                if idx >= MAX_GUIDELINE_CSV_ROWS:
                    return None
                cat = (row.get(cat_col) or "").strip()
                if not cat:
                    continue
                categories[cat] = {
                    "pre_tax": _clean_guideline_number(row.get(pretax_col)),
                    "roth": _clean_guideline_number(row.get(roth_col)),
                    "employer": _clean_guideline_number(row.get(emp_col)),
                    "total": _clean_guideline_number(row.get(total_col)),
                }
        except csv.Error:
            return None
        if not categories:
            return None
        return "guideline_csv", {
            "record_type": "annual_summary",
            "profile": "guideline_annual_summary_csv",
            "categories": categories,
        }

    return None


def parse_guideline_statement_text(text: str) -> dict[str, Any] | None:
    """Extract structured Guideline / Gusto 401(k) balances and holdings from PDF text.

    Returns `None` when the text does not match a Guideline / Gusto 401(k) statement.
    """
    if not text or len(text) > MAX_GUIDELINE_TEXT_CHARS:
        return None
    text_l = text.lower()
    has_brand = (
        "guideline rk" in text_l
        or "administrator: guideline" in text_l
        or "gusto retirement" in text_l
        or "support@retirement.gusto.com" in text_l
        or "guideline.com" in text_l
    )
    if not (has_brand and "401(k)" in text_l and ("total balance" in text_l or "total retirement balance" in text_l)):
        return None

    date_match = _DATE_RANGE_RE.search(text)
    as_of_date = _parse_guideline_date(date_match.group(2)) if date_match else None
    if as_of_date is None:
        return None

    plan_match = _PLAN_HEADER_RE.search(text)
    plan_name = " ".join(plan_match.group(1).split()) if plan_match else "Guideline 401(k)"

    total_m = _SUMMARY_TOTAL_BAL_RE.search(text) or _TOTAL_RETIREMENT_BAL_RE.search(text)
    total_balance = _clean_guideline_number(total_m.group(1)) if total_m else 0.0
    pretax_emp = _clean_guideline_number(m.group(1)) if (m := _SUMMARY_PRETAX_RE.search(text)) else 0.0
    roth_bal = _clean_guideline_number(m.group(1)) if (m := _SUMMARY_ROTH_RE.search(text)) else 0.0
    employer_pretax = _clean_guideline_number(m.group(1)) if (m := _SUMMARY_EMPLOYER_PRETAX_RE.search(text)) else 0.0
    roth_basis = _clean_guideline_number(m.group(1)) if (m := _ROTH_BASIS_RE.search(text)) else None

    pretax_total = round(pretax_emp + employer_pretax, 2)
    roth_total = round(roth_bal, 2)
    if total_balance <= 0.0 and (pretax_total > 0.0 or roth_total > 0.0):
        total_balance = round(pretax_total + roth_total, 2)
    # If After-tax or other unparsed sub-balances cause pretax + roth to diverge from total_balance,
    # return None so the statement routes to needs_review rather than mis-prorating buckets.
    if total_balance > 0.0 and abs((pretax_total + roth_total) - total_balance) > 0.01:
        return None

    holdings = _extract_portfolio_holdings(text)
    if not holdings:
        return None

    return {
        "as_of_date": as_of_date,
        "plan_name": plan_name,
        "total_balance": total_balance,
        "pretax_total": pretax_total,
        "roth_total": roth_total,
        "roth_basis": roth_basis,
        "holdings": holdings,
    }


def _extract_portfolio_holdings(text: str) -> list[dict[str, Any]]:
    """Parse Guideline's `FUND START BOUGHT SOLD INCOME ACTIVITY END` portfolio table."""
    m = _FUND_HEADER_RE.search(text)
    if not m:
        return []
    section = text[m.end() :]
    lines = [ln.strip() for ln in section.splitlines() if ln.strip()]

    holdings: list[dict[str, Any]] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if ln.lower().startswith("total ") or ln.startswith("(888)"):
            break
        t_match = _FUND_TICKER_START_RE.match(ln)
        if not t_match or t_match.group(1) in {"FUND", "START", "BOUGHT", "SOLD", "INCOME", "ACTIVITY", "END"}:
            i += 1
            continue

        ticker = t_match.group(1)
        block_lines = [ln]
        j = i + 1
        while j < len(lines):
            nxt = lines[j]
            if nxt.lower().startswith("total ") or nxt.startswith("(888)"):
                break
            nxt_t = _FUND_TICKER_START_RE.match(nxt)
            if nxt_t and nxt_t.group(1) not in {"FUND", "START", "BOUGHT", "SOLD", "INCOME", "ACTIVITY", "END"}:
                if any(_SHARES_TOKEN_RE.search(bl) for bl in block_lines):
                    break
            block_lines.append(nxt)
            j += 1

        block_text = " ".join(block_lines)
        start_end_tokens: list[str] = []
        for bl in block_lines:
            if _DOLLAR_TOKEN_RE.search(bl):
                start_end_tokens = _START_END_DOLLAR_OR_DASH_RE.findall(bl)
                break
        shares_tokens = _SHARES_OR_DASH_RE.findall(block_text)
        if start_end_tokens and shares_tokens:
            end_mv_tok = start_end_tokens[-1].strip()
            end_qty_tok = shares_tokens[-1].strip()
            # Fully sold funds print `-` or `$0.00` in the END column; skip them instead of recording START.
            if end_mv_tok == "-" or end_qty_tok.startswith("-"):
                i = j
                continue
            end_mv = _clean_guideline_number(end_mv_tok)
            end_qty = _clean_guideline_number(re.sub(r"\s+shares\b", "", end_qty_tok, flags=re.IGNORECASE))
            if end_mv <= 0.0 or end_qty <= 0.0:
                i = j
                continue
            # Extract clean fund name by stripping ticker, dollar tokens, and shares tokens
            name_part = block_text[len(ticker) :].strip()
            name_part = _DOLLAR_TOKEN_RE.sub("", name_part)
            name_part = _SHARES_TOKEN_RE.sub("", name_part)
            fund_name = " ".join(name_part.split()).strip(" -–") or ticker
            holdings.append(
                {
                    "ticker": ticker,
                    "name": fund_name[:120],
                    "quantity": end_qty,
                    "market_value_local": round(end_mv, 2),
                }
            )
        i = j

    return holdings


def parse_guideline_statement_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    fx_usd_per_eur: float = 1.10,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a Guideline / Gusto 401(k) statement PDF and split holdings into Pre-Tax & Roth accounts."""
    _ = parser_hint
    try:
        if path.stat().st_size > MAX_GUIDELINE_PDF_BYTES:
            return None
    except OSError:
        return None

    try:
        import pdfplumber

        pages_text: list[str] = []
        with pdfplumber.open(path) as pdf:
            for idx, page in enumerate(pdf.pages):
                if idx >= MAX_GUIDELINE_PDF_PAGES:
                    break
                pages_text.append(page.extract_text() or "")
        full_text = "\n".join(pages_text)
    except Exception:
        return None

    parsed = parse_guideline_statement_text(full_text)
    if parsed is None:
        return None

    as_of_date: str = parsed["as_of_date"]
    plan_name: str = parsed["plan_name"]
    pretax_total: float = parsed["pretax_total"]
    roth_total: float = parsed["roth_total"]
    holdings: list[dict[str, Any]] = parsed["holdings"]

    existing = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    pretax_exists = _PRETAX_ACCOUNT_ID in existing
    roth_exists = _ROTH_ACCOUNT_ID in existing

    need_pretax = pretax_total > 0.0 or roth_total <= 0.0
    need_roth = roth_total > 0.0
    ensure_pretax_row = need_pretax or pretax_exists
    ensure_roth_row = need_roth or roth_exists

    def _effective_as_of(acc_id: str) -> str:
        prev = existing.get(acc_id)
        prev_as_of = str(prev.get("balance_as_of") or "") if prev else ""
        return as_of_date if as_of_date >= prev_as_of else prev_as_of

    pretax_acc_id, roth_acc_id, warnings = _ensure_guideline_bucket_accounts(
        repo,
        need_pretax=ensure_pretax_row,
        need_roth=ensure_roth_row,
        plan_name=plan_name,
        pretax_balance_as_of=_effective_as_of(_PRETAX_ACCOUNT_ID) if ensure_pretax_row else None,
        roth_balance_as_of=_effective_as_of(_ROTH_ACCOUNT_ID) if ensure_roth_row else None,
        ensure_reactivate=True,
        conn=conn,
    )

    bucket_total = round(pretax_total + roth_total, 2)
    if bucket_total > 0.0:
        pretax_ratio = pretax_total / bucket_total
    elif need_pretax and not need_roth:
        pretax_ratio = 1.0
    else:
        pretax_ratio = 0.0

    holdings_ingested = 0
    accounts_updated: list[str] = []
    for h in holdings:
        ticker = h["ticker"]
        norm_ticker = normalize_ticker_for_yahoo(ticker)
        fund_name = h["name"]
        total_qty = float(h["quantity"])
        total_mv = float(h["market_value_local"])
        unit_price = round(total_mv / total_qty, 4) if total_qty > 1e-9 else 0.0
        cat = infer_asset_category(ticker, description=fund_name)

        allocations = _split_holding_by_bucket(
            total_qty=total_qty,
            total_mv=total_mv,
            pretax_ratio=pretax_ratio,
            need_pretax=need_pretax,
            need_roth=need_roth,
            pretax_acc_id=pretax_acc_id,
            roth_acc_id=roth_acc_id,
        )

        for acc_id, qty, mv_local in allocations:
            if qty <= 0.0 and mv_local <= 0.0:
                continue
            mv_eur = round(mv_local / fx_usd_per_eur, 2) if fx_usd_per_eur > 0 else round(mv_local, 2)
            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": as_of_date,
                    "ticker": ticker,
                    "normalized_ticker": norm_ticker,
                    "name": fund_name,
                    "asset_category": cat,
                    "currency": "USD",
                    "quantity": qty,
                    "market_price_local": unit_price,
                    "market_value_local": mv_local,
                    "market_value_usd": mv_local,
                    "market_value_eur": mv_eur,
                    "cost_basis_local": 0.0,
                    "source": "guideline_pdf",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            holdings_ingested += 1
            if acc_id not in accounts_updated:
                accounts_updated.append(acc_id)

    # If an existing bucket account dropped to $0 on this statement, record a $0.00 CASH snapshot
    # for `as_of_date` so `list_latest_holdings` does not keep returning stale prior-quarter holdings.
    for zeroed_needed, active_bucket, acc_id in (
        (pretax_exists, need_pretax, pretax_acc_id),
        (roth_exists, need_roth, roth_acc_id),
    ):
        if zeroed_needed and not active_bucket:
            repo.upsert_holding(
                {
                    "account_id": acc_id,
                    "as_of_date": as_of_date,
                    "ticker": "CASH",
                    "normalized_ticker": "CASH",
                    "name": "Zero Balance Cash Placeholder",
                    "asset_category": "Cash",
                    "currency": "USD",
                    "quantity": 0.0,
                    "market_price_local": 0.0,
                    "market_value_local": 0.0,
                    "market_value_usd": 0.0,
                    "market_value_eur": 0.0,
                    "cost_basis_local": 0.0,
                    "source": "guideline_pdf",
                    "source_document_id": document_id,
                },
                conn=conn,
            )
            if acc_id not in accounts_updated:
                accounts_updated.append(acc_id)

    summary: dict[str, Any] = {
        "record_type": "holdings",
        "profile": "guideline_pdf",
        "as_of_date": as_of_date,
        "accounts": accounts_updated,
        "pretax_total_usd": pretax_total,
        "roth_total_usd": roth_total,
        "roth_basis_usd": parsed["roth_basis"],
        "holdings_ingested": holdings_ingested,
        "synced_at": utc_now_iso(),
    }
    if warnings:
        summary["warnings"] = warnings
    return "guideline_pdf", summary
