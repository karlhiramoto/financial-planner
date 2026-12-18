"""Dedicated Bank of America CSV statement parser (deposit & credit card exports).

Bank of America has retired Quicken (`.qfx`) file downloads and offers two CSV
("Microsoft Excel Format") layouts:

1. **Deposit accounts (checking & savings)** — e.g. renamed
   `boa_adv_plus_checking_1111_2026-12-18.csv`:
   - Summary block header: `Description,,Summary Amt.`
   - Summary rows: `Beginning balance as of MM/DD/YYYY`, `Total credits`,
     `Total debits`, `Ending balance as of MM/DD/YYYY`
   - Transaction table header: `Date,Description,Amount,Running Bal.`
   - Synthetic `Beginning balance as of ...` row inside the table is skipped.

2. **Credit cards** — e.g. `currentTransaction_2222.csv` or `December2026_3333.csv`:
   - Header: `Posted Date,Reference Number,Payee,Address,Amount`
   - No balance summary is included in credit card CSV exports.

Safety & deduplication invariants:
- Files lacking both a 4-digit account suffix and an explicit `account_id`
  (such as default `stmt.csv` or `stmt (1).csv`) route to `requires_review=True`
  without creating a shared account or merging transactions.
- Canonical IDs (`boa_checking_<last4>`, `boa_savings_<last4>`, `boa_cc_<last4>`)
  prevent duplicate accounts across filename renames, and reuse an existing active
  `ofx_{checking|savings|credit_card}_<last4>` account when migrating from QFX.
- Only enabled `browser_fallback` Bank of America institutions are attached
  (never aggregators like SimpleFIN/Plaid/Teller and never generic token matches).
- Positive credit card rows (payments/refunds) are booked as `tx_type="transfer"`
  so they never inflate Spending & Cash Flow income.
- Raw >4-digit account numbers and card reference numbers are never persisted.
"""

from __future__ import annotations

import csv
import hashlib
import io
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ...util.dates import parse_iso_date_lenient
from ._common import (
    normalize_date_str,
    parse_number,
    read_bounded_text,
)
from .broker_csv_ofx import _ensure_import_account

_MAX_BOA_CSV_ROWS = 100_000
_BOA_DEPOSIT_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {"date", "description", "amount", "running bal."}
)
_BOA_DEPOSIT_ALT_HEADERS: frozenset[str] = frozenset(
    {"date", "description", "amount", "running bal"}
)
_BOA_CC_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {"posted date", "reference number", "payee", "address", "amount"}
)
_BOA_INSTITUTION_SLUGS: frozenset[str] = frozenset(
    {"bankofamerica", "bofa", "bank_of_america", "boa_bank_of_america"}
)

_DUP_COPY_SUFFIX_RE = re.compile(r"(?:\s*\(\d+\)|\s*-\s*copy(?:\s*\(\d+\))?)+$", re.IGNORECASE)
_ISO_DATE_TOKEN_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-_](?:0[1-9]|1[0-2])[-_](?:0[1-9]|[12]\d|3[01])(?!\d)")
_US_DATE_TOKEN_RE = re.compile(r"(?<!\d)(?:0?[1-9]|1[0-2])[-_](?:0?[1-9]|[12]\d|3[01])[-_](?:19|20)\d{2}(?!\d)")
_COMPACT_EDGE_DATE_RE = re.compile(
    r"(?:^(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])[_-]+)"
    r"|(?:[_-]+(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])$)"
)
_MONTH_YEAR_RE = re.compile(
    r"(?<![a-z])(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"[-_\s]*(?:19|20)\d{2}(?!\d)",
    re.IGNORECASE,
)
_LEADING_BOA_PREFIX_RE = re.compile(
    r"^(?:bank[_-]?of[_-]?america|bankofamerica|bofa|boa)[_-]+",
    re.IGNORECASE,
)
_ENDING_BAL_RE = re.compile(
    r"^ending\s+balance\s+as\s+of\s+(\d{1,2}/\d{1,2}/\d{4})\b",
    re.IGNORECASE,
)
_BEGINNING_BAL_PREFIX = "beginning balance as of "
_TAIL4_RE = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_LONG_DIGITS_RE = re.compile(r"\d{5,}")
_STRICT_US_AMOUNT_RE = re.compile(
    r"^\s*(?:[+-]\s*)?(?:\$\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*$"
    r"|^\s*\(\s*(?:\$\s*)?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*\)\s*$"
)
_CC_PAYMENT_RE = re.compile(
    r"\b(?:payment|autopay|auto\s*pay|bill\s*pay|thank\s+you)\b",
    re.IGNORECASE,
)


def _norm_cell(cell: str | None) -> str:
    return (cell or "").strip().lower()


def _parse_valid_us_date(raw: str | None) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    norm = normalize_date_str(text, day_first=False)
    return norm if parse_iso_date_lenient(norm) is not None else None


def _parse_strict_us_amount(raw: str | None) -> float | None:
    """Parse a finite US currency/decimal amount strictly; return `None` for placeholders/garbage."""
    text = (raw or "").strip()
    if not text or not _STRICT_US_AMOUNT_RE.match(text):
        return None
    val = parse_number(text, eu_locale=False)
    if not math.isfinite(val):
        return None
    rounded = round(val, 2)
    return 0.0 if rounded == 0.0 else rounded


def _is_boa_deposit_summary_header(row: list[str]) -> bool:
    non_empty = [_norm_cell(c) for c in row if _norm_cell(c)]
    if len(non_empty) < 2:
        return False
    return non_empty[0] == "description" and non_empty[-1] in {"summary amt.", "summary amt"}


def _is_boa_deposit_tx_header(row: list[str]) -> bool:
    cols = {_norm_cell(c) for c in row if _norm_cell(c)}
    return cols in (_BOA_DEPOSIT_REQUIRED_HEADERS, _BOA_DEPOSIT_ALT_HEADERS)


def _is_boa_cc_header(row: list[str]) -> bool:
    cols = {_norm_cell(c) for c in row if _norm_cell(c)}
    return cols == _BOA_CC_REQUIRED_HEADERS


def _strip_filename_dates_and_copies(stem: str) -> str:
    """Remove copy suffixes (`(1)`, `- Copy`) and common date/month-year tokens from a filename stem."""
    s = stem.strip()
    s = _DUP_COPY_SUFFIX_RE.sub("", s).strip()
    s = _ISO_DATE_TOKEN_RE.sub("", s)
    s = _US_DATE_TOKEN_RE.sub("", s)
    s = _COMPACT_EDGE_DATE_RE.sub("", s)
    s = _MONTH_YEAR_RE.sub("", s)
    return s.strip(" _-")


def _clean_stem_slug(stem: str) -> str:
    """Strip dates, copy suffixes, and leading BoA prefix; mask any >4-digit runs."""
    s = _strip_filename_dates_and_copies(stem)
    s = _LEADING_BOA_PREFIX_RE.sub("", s)
    s = _LONG_DIGITS_RE.sub(lambda m: m.group(0)[-4:], s)
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _extract_tail4(stem: str) -> str | None:
    cleaned = _strip_filename_dates_and_copies(stem)
    matches = _TAIL4_RE.findall(cleaned)
    if matches:
        return matches[-1]
    long_matches = _LONG_DIGITS_RE.findall(cleaned)
    if long_matches:
        return long_matches[-1][-4:]
    return None


def _sanitize_account_id(raw_id: str) -> str:
    """Lowercase/slugify an account ID and mask any contiguous >4-digit runs."""
    masked = _LONG_DIGITS_RE.sub(lambda m: m.group(0)[-4:], raw_id.strip())
    return re.sub(r"[^a-z0-9_-]+", "_", masked.lower()).strip("_")[:64]


def _normalize_explicit_account_id(
    default_account_id: str | None,
    *,
    inst_id: str,
) -> str | None:
    """Return a sanitized explicit account ID, ignoring bare institution IDs."""
    if not default_account_id:
        return None
    cleaned = _sanitize_account_id(default_account_id)
    if not cleaned:
        return None
    if cleaned in _BOA_INSTITUTION_SLUGS or cleaned == inst_id.lower():
        return None
    return cleaned


def _resolve_boa_institution_id(
    repo: LedgerRepository,
    *,
    conn: sqlite3.Connection,
) -> str:
    """Attach BoA CSV imports strictly to an enabled `browser_fallback` BoA institution.

    Never attaches to aggregator connectors (SimpleFIN, Plaid, Teller) and never
    token-matches on generic words like `'america'`. Falls back to `'statement_imports'`.
    """
    del repo
    rows = conn.execute(
        """
        SELECT id, name
        FROM institutions
        WHERE enabled = 1
          AND connector_type = 'browser_fallback'
        """
    ).fetchall()
    matches: list[str] = []
    for row in rows:
        inst_id = str(row["id"])
        inst_id_l = inst_id.strip().lower()
        name_l = str(row["name"] or "").strip().lower()
        name_slug = re.sub(r"[^a-z0-9]+", "_", name_l).strip("_")
        if (
            inst_id_l in _BOA_INSTITUTION_SLUGS
            or name_slug in _BOA_INSTITUTION_SLUGS
            or "bank of america" in name_l
        ):
            matches.append(inst_id)
    if len(matches) == 1:
        return matches[0]
    return "statement_imports"


def _resolve_existing_ofx_account_id(
    conn: sqlite3.Connection,
    *,
    candidate_id: str,
    legacy_ofx_id: str,
    inst_id: str,
) -> str:
    """Reuse an active legacy `ofx_{type}_{tail4}` account when migrating from QFX to CSV."""
    existing_candidate = conn.execute(
        "SELECT id FROM accounts WHERE id = ?",
        (candidate_id,),
    ).fetchone()
    if existing_candidate is not None:
        return candidate_id
    legacy_row = conn.execute(
        "SELECT id, institution_id, active FROM accounts WHERE id = ?",
        (legacy_ofx_id,),
    ).fetchone()
    if (
        legacy_row is not None
        and bool(legacy_row["active"])
        and str(legacy_row["institution_id"] or "") in {"statement_imports", inst_id}
    ):
        return legacy_ofx_id
    return candidate_id


def _infer_deposit_account_meta(
    path: Path,
    *,
    explicit_account_id: str | None,
    inst_id: str,
    conn: sqlite3.Connection,
) -> tuple[str | None, str, str]:
    """Return `(account_id_or_None, display_name, account_type)` for a BoA deposit CSV."""
    slug = _clean_stem_slug(path.stem)
    tokens = set(slug.split("_")) if slug else set()
    is_savings = bool(tokens & {"saving", "savings", "sav"})
    account_type = "savings" if is_savings else "checking"

    if explicit_account_id:
        label = explicit_account_id.replace("_", " ").title()
        return explicit_account_id, label, account_type

    tail4 = _extract_tail4(path.stem)
    if not tail4:
        return None, f"Bank of America {account_type.title()}", account_type

    candidate_id = f"boa_{account_type}_{tail4}"
    legacy_ofx_id = f"ofx_{account_type}_{tail4}"
    acc_id = _resolve_existing_ofx_account_id(
        conn,
        candidate_id=candidate_id,
        legacy_ofx_id=legacy_ofx_id,
        inst_id=inst_id,
    )

    label_parts = [
        p
        for p in slug.split("_")
        if p and p not in {"boa", "stmt", "statement", "transactions", "export", "download", tail4}
    ]
    label = " ".join(p.title() for p in label_parts) if label_parts else account_type.title()
    return acc_id, f"Bank of America {label} (...{tail4})", account_type


def _infer_cc_account_meta(
    path: Path,
    *,
    explicit_account_id: str | None,
    inst_id: str,
    conn: sqlite3.Connection,
) -> tuple[str | None, str]:
    """Return `(account_id_or_None, display_name)` for a BoA credit card CSV."""
    if explicit_account_id:
        return explicit_account_id, explicit_account_id.replace("_", " ").title()

    tail4 = _extract_tail4(path.stem)
    if not tail4:
        return None, "Bank of America Credit Card"

    candidate_id = f"boa_cc_{tail4}"
    legacy_ofx_id = f"ofx_credit_card_{tail4}"
    acc_id = _resolve_existing_ofx_account_id(
        conn,
        candidate_id=candidate_id,
        legacy_ofx_id=legacy_ofx_id,
        inst_id=inst_id,
    )
    return acc_id, f"Bank of America Credit Card (...{tail4})"


def _should_update_account_balance(
    repo: LedgerRepository,
    account_id: str,
    as_of_date: str,
    *,
    conn: sqlite3.Connection,
) -> bool:
    """Return True if no account row exists or `as_of_date` is >= existing `balance_as_of`."""
    row = conn.execute(
        "SELECT balance_as_of FROM accounts WHERE id = ?",
        (account_id,),
    ).fetchone()
    del repo
    if row is None or not row["balance_as_of"]:
        return True
    existing = str(row["balance_as_of"])[:10]
    if parse_iso_date_lenient(existing) is None:
        return True
    return as_of_date >= existing


def _parse_deposit_csv(
    rows: list[list[str]],
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    tx_header_idx: int | None = None
    has_summary_header = False
    for idx, row in enumerate(rows[:20]):
        if _is_boa_deposit_summary_header(row):
            has_summary_header = True
        elif _is_boa_deposit_tx_header(row):
            tx_header_idx = idx
            break
    if not has_summary_header or tx_header_idx is None:
        return None

    # Extract summary ending balance & as-of date strictly (rejecting N/A, --, NaN, garbage)
    ending_balance: float | None = None
    ending_as_of: str | None = None
    for row in rows[:tx_header_idx]:
        if len(row) < 2:
            continue
        label = (row[0] or "").strip()
        m_end = _ENDING_BAL_RE.match(label)
        if m_end:
            parsed_date = _parse_valid_us_date(m_end.group(1))
            raw_amt = next((c for c in reversed(row[1:]) if (c or "").strip()), "")
            parsed_bal = _parse_strict_us_amount(raw_amt)
            if parsed_date is not None and parsed_bal is not None:
                ending_balance = parsed_bal
                ending_as_of = parsed_date
            break

    tx_headers = [_norm_cell(c) for c in rows[tx_header_idx]]
    date_i = tx_headers.index("date")
    desc_i = tx_headers.index("description")
    amt_i = tx_headers.index("amount")

    # Parse & validate transaction rows in memory before touching DB accounts
    parsed_txs: list[tuple[str, float, str]] = []
    for row in rows[tx_header_idx + 1 :]:
        if len(row) <= max(date_i, desc_i, amt_i):
            continue
        desc = (row[desc_i] or "").strip()
        if desc.lower().startswith(_BEGINNING_BAL_PREFIX):
            continue
        dt = _parse_valid_us_date(row[date_i])
        amt_rounded = _parse_strict_us_amount(row[amt_i])
        if dt is None or amt_rounded is None:
            continue
        parsed_txs.append((dt, amt_rounded, desc))

    if not parsed_txs and ending_balance is None:
        return None

    inst_id = _resolve_boa_institution_id(repo, conn=conn)
    explicit_id = _normalize_explicit_account_id(default_account_id, inst_id=inst_id)
    acc_id, acc_name, account_type = _infer_deposit_account_meta(
        path,
        explicit_account_id=explicit_id,
        inst_id=inst_id,
        conn=conn,
    )
    if acc_id is None:
        review_summary: dict[str, Any] = {
            "record_type": "transactions",
            "profile": "bankofamerica_deposit_csv",
            "institution_id": inst_id,
            "requires_review": True,
            "reason": (
                "Bank of America deposit CSV filename lacks a 4-digit account suffix; "
                "rename with account type and last-4 digits (e.g. boa_checking_1111_YYYY-MM-DD.csv "
                "or boa_savings_1111_YYYY-MM-DD.csv) or pass an explicit account_id."
            ),
            "transactions_detected": len(parsed_txs),
        }
        if ending_balance is not None and ending_as_of is not None:
            review_summary["ending_balance"] = ending_balance
            review_summary["as_of_date"] = ending_as_of
        return "bankofamerica_csv", review_summary

    balance_updated = False
    can_update_balance = (
        ending_balance is not None
        and ending_as_of is not None
        and _should_update_account_balance(repo, acc_id, ending_as_of, conn=conn)
    )
    warnings: list[str] = []
    warn = _ensure_import_account(
        repo,
        acc_id,
        name=acc_name,
        account_type=account_type,
        tax_bucket="cash",
        currency="USD",
        balance_local=ending_balance if can_update_balance else None,
        balance_as_of=ending_as_of if can_update_balance else None,
        preserve_existing_currency=True,
        target_institution_id=inst_id,
        conn=conn,
    )
    if warn:
        warnings.append(warn)
    if can_update_balance:
        balance_updated = True

    if ending_balance is not None and ending_as_of is not None:
        repo.upsert_account_balance_history(
            {
                "account_id": acc_id,
                "as_of_date": ending_as_of,
                "currency": "USD",
                "cash_balance_local": ending_balance,
                "holdings_value_local": 0.0,
                "total_value_local": ending_balance,
                "source": "csv_statement",
                "source_document_id": document_id,
            },
            conn=conn,
        )

    day_seen: dict[tuple[str, str, str], int] = {}
    for dt, amt_rounded, desc in parsed_txs:
        amt_usd, _ = repo.convert_to_usd(amt_rounded, "USD")
        amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
        sig = (dt, f"{amt_rounded:.2f}", desc.lower())
        occ = day_seen.get(sig, 0) + 1
        day_seen[sig] = occ
        ext_hash = hashlib.sha256(
            f"boa:{acc_id}:{sig[0]}:{sig[1]}:{sig[2]}:{occ}".encode("utf-8")
        ).hexdigest()[:24]
        repo.upsert_transaction(
            {
                "account_id": acc_id,
                "external_tx_id": f"boa_{ext_hash}",
                "booking_date": dt,
                "amount_local": amt_rounded,
                "currency": "USD",
                "amount_usd": round(amt_usd, 2),
                "amount_eur": round(amt_eur, 2),
                "merchant": desc,
                "description": desc,
                "category": "Uncategorized",
                "tx_type": "income" if amt_rounded > 0 else "spend",
                "source": "csv_statement",
                "source_document_id": document_id,
            },
            conn=conn,
        )

    summary: dict[str, Any] = {
        "record_type": "transactions",
        "profile": "bankofamerica_deposit_csv",
        "institution_id": inst_id,
        "accounts": [acc_id],
        "transactions_ingested": len(parsed_txs),
        "balance_updated": balance_updated,
    }
    if ending_balance is not None and ending_as_of is not None:
        summary["ending_balance"] = ending_balance
        summary["as_of_date"] = ending_as_of
    if warnings:
        summary["warnings"] = warnings
    return "bankofamerica_csv", summary


def _parse_credit_card_csv(
    rows: list[list[str]],
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None,
    fx_usd_per_eur: float,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    header_idx: int | None = None
    for idx, row in enumerate(rows[:5]):
        if _is_boa_cc_header(row):
            header_idx = idx
            break
    if header_idx is None:
        return None

    headers = [_norm_cell(c) for c in rows[header_idx]]
    date_i = headers.index("posted date")
    ref_i = headers.index("reference number")
    payee_i = headers.index("payee")
    addr_i = headers.index("address")
    amt_i = headers.index("amount")

    parsed_rows: list[tuple[str, float, str, str, str]] = []
    for row in rows[header_idx + 1 :]:
        if len(row) <= max(date_i, ref_i, payee_i, addr_i, amt_i):
            continue
        dt = _parse_valid_us_date(row[date_i])
        amt_rounded = _parse_strict_us_amount(row[amt_i])
        if dt is None or amt_rounded is None:
            continue
        payee = (row[payee_i] or "").strip()
        address = " ".join((row[addr_i] or "").split())
        ref_num = (row[ref_i] or "").strip()
        parsed_rows.append((dt, amt_rounded, payee, address, ref_num))

    if not parsed_rows:
        return None

    inst_id = _resolve_boa_institution_id(repo, conn=conn)
    explicit_id = _normalize_explicit_account_id(default_account_id, inst_id=inst_id)
    acc_id, acc_name = _infer_cc_account_meta(
        path,
        explicit_account_id=explicit_id,
        inst_id=inst_id,
        conn=conn,
    )
    if acc_id is None:
        return "bankofamerica_csv", {
            "record_type": "transactions",
            "profile": "bankofamerica_credit_card_csv",
            "institution_id": inst_id,
            "requires_review": True,
            "reason": (
                "Bank of America credit card CSV filename lacks a 4-digit card suffix; "
                "rename with the last-4 digits (e.g. currentTransaction_2222.csv) "
                "or pass an explicit account_id."
            ),
            "transactions_detected": len(parsed_rows),
        }

    warnings: list[str] = []
    warn = _ensure_import_account(
        repo,
        acc_id,
        name=acc_name,
        account_type="credit_card",
        tax_bucket="debt",
        currency="USD",
        preserve_existing_currency=True,
        target_institution_id=inst_id,
        conn=conn,
    )
    if warn:
        warnings.append(warn)

    day_seen: dict[tuple[str, str, str], int] = {}
    for dt, amt_rounded, payee, address, ref_num in parsed_rows:
        amt_usd, _ = repo.convert_to_usd(amt_rounded, "USD")
        amt_eur = amt_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else amt_usd
        description = f"{payee} ({address})" if (address and address.lower() not in payee.lower()) else payee

        if ref_num:
            ext_hash = hashlib.sha256(f"boa_cc:{acc_id}:{ref_num}".encode("utf-8")).hexdigest()[:24]
        else:
            sig = (dt, f"{amt_rounded:.2f}", payee.lower())
            occ = day_seen.get(sig, 0) + 1
            day_seen[sig] = occ
            ext_hash = hashlib.sha256(
                f"boa_cc:{acc_id}:{sig[0]}:{sig[1]}:{sig[2]}:{occ}".encode("utf-8")
            ).hexdigest()[:24]

        # Positive rows on a credit card CSV are payments or refunds — never living income.
        if amt_rounded >= 0.0:
            tx_type = "transfer"
            category = "Transfer" if _CC_PAYMENT_RE.search(payee) else "Uncategorized"
        else:
            tx_type = "spend"
            category = "Uncategorized"

        repo.upsert_transaction(
            {
                "account_id": acc_id,
                "external_tx_id": f"boa_cc_{ext_hash}",
                "booking_date": dt,
                "amount_local": amt_rounded,
                "currency": "USD",
                "amount_usd": round(amt_usd, 2),
                "amount_eur": round(amt_eur, 2),
                "merchant": payee,
                "description": description,
                "category": category,
                "tx_type": tx_type,
                "source": "csv_statement",
                "source_document_id": document_id,
            },
            conn=conn,
        )

    summary: dict[str, Any] = {
        "record_type": "transactions",
        "profile": "bankofamerica_credit_card_csv",
        "institution_id": inst_id,
        "accounts": [acc_id],
        "transactions_ingested": len(parsed_rows),
    }
    if warnings:
        summary["warnings"] = warnings
    return "bankofamerica_csv", summary


def parse_bankofamerica_csv(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    default_account_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a Bank of America deposit or credit-card CSV export, else return `None`."""
    text = read_bounded_text(path)
    if not text or "\x00" in text:
        return None
    rows: list[list[str]] = []
    try:
        reader = csv.reader(io.StringIO(text))
        for idx, row in enumerate(reader):
            if idx >= _MAX_BOA_CSV_ROWS:
                return None
            rows.append(row)
            # Fail fast once past the header probe window if neither BoA signature is possible
            if idx == 19:
                has_dep_hdr = any(_is_boa_deposit_summary_header(r) for r in rows)
                has_cc_hdr = any(_is_boa_cc_header(r) for r in rows[:5])
                if not has_dep_hdr and not has_cc_hdr:
                    return None
    except csv.Error:
        return None
    if not rows:
        return None

    deposit_res = _parse_deposit_csv(
        rows,
        path,
        repo,
        document_id=document_id,
        default_account_id=default_account_id,
        fx_usd_per_eur=fx_usd_per_eur,
        conn=conn,
    )
    if deposit_res is not None:
        return deposit_res

    return _parse_credit_card_csv(
        rows,
        path,
        repo,
        document_id=document_id,
        default_account_id=default_account_id,
        fx_usd_per_eur=fx_usd_per_eur,
        conn=conn,
    )
