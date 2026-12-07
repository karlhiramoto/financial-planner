"""Dedicated T. Rowe Price CSV parser helpers (PII-free, account-type filtered).

Supports T. Rowe Price Transaction History CSVs (`Account Type`, `Trade Date`,
`Transaction Type`, `Account Ticker`, `Net Dollar Amount`, ...) and Holdings CSVs
without ever reading, storing, or logging `Owners` or raw `Account Number` PII.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from ...db.repository import LedgerRepository

_TROWEPRICE_TX_REQUIRED_HEADERS: frozenset[str] = frozenset(
    {
        "account type",
        "trade date",
        "transaction type",
        "account ticker",
        "net dollar amount",
    }
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_troweprice_account_type_token(raw: str | None) -> str:
    """Normalize a T. Rowe Price `Account Type` label for config matching."""
    cleaned = (raw or "").strip().lower().replace("_", " ").replace("/", " ").replace("-", " ")
    return " ".join(cleaned.split())


def is_troweprice_tx_headers(headers_lower: set[str]) -> bool:
    """Return True when CSV headers match T. Rowe Price Transaction History exports."""
    return _TROWEPRICE_TX_REQUIRED_HEADERS.issubset(headers_lower)


def is_troweprice_holdings_headers(headers_lower: set[str], filename: str) -> bool:
    """Return True when CSV headers or filename indicate a T. Rowe Price Holdings export."""
    if is_troweprice_tx_headers(headers_lower):
        return False
    fn = filename.lower()
    if "fund name" in headers_lower and "share price" in headers_lower:
        return True
    if "account type" in headers_lower and "account ticker" in headers_lower:
        return True
    return "trowe" in fn or "t_rowe" in fn


def load_institution_config(
    repo: LedgerRepository,
    institution_id: str,
    *,
    conn: sqlite3.Connection,
) -> dict[str, Any]:
    """Load parsed `institutions.config_json` dict for `institution_id`, or `{}`."""
    inst = repo.get_institution(institution_id, conn=conn)
    if not inst:
        return {}
    raw_cfg = inst.get("config_json")
    if not raw_cfg:
        return {}
    try:
        parsed = json.loads(raw_cfg)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def should_include_troweprice_account_type(
    raw_account_type: str | None,
    inst_config: dict[str, Any] | None,
) -> bool:
    """Apply optional `include_account_types` / `exclude_account_types` institution filters."""
    cfg = inst_config or {}
    raw_inc = cfg.get("include_account_types")
    raw_exc = cfg.get("exclude_account_types")
    norm = normalize_troweprice_account_type_token(raw_account_type)

    if isinstance(raw_inc, list) and raw_inc:
        inc_set = {normalize_troweprice_account_type_token(str(x)) for x in raw_inc if str(x).strip()}
        if inc_set and norm not in inc_set:
            return False

    if isinstance(raw_exc, list) and raw_exc:
        exc_set = {normalize_troweprice_account_type_token(str(x)) for x in raw_exc if str(x).strip()}
        if norm in exc_set:
            return False

    return True


def resolve_troweprice_account_meta(
    raw_account_type: str | None,
    *,
    default_account_id: str | None = None,
) -> tuple[str, str | None, str, str]:
    """Map T. Rowe Price `Account Type` to `(account_id, display_name, account_type, tax_bucket)` without PII."""
    norm = normalize_troweprice_account_type_token(raw_account_type)
    if not norm:
        return (
            default_account_id or "troweprice_imported",
            None,
            "taxable",
            "taxable",
        )
    if norm == "rollover ira":
        return "troweprice_rollover_ira", "T. Rowe Price Rollover IRA", "traditional_ira", "tax_deferred"
    if norm == "traditional ira":
        return "troweprice_traditional_ira", "T. Rowe Price Traditional IRA", "traditional_ira", "tax_deferred"
    if norm == "sep ira":
        return "troweprice_sep_ira", "T. Rowe Price SEP IRA", "traditional_ira", "tax_deferred"
    if norm == "simple ira":
        return "troweprice_simple_ira", "T. Rowe Price SIMPLE IRA", "traditional_ira", "tax_deferred"
    if norm == "roth ira":
        return "troweprice_roth_ira", "T. Rowe Price Roth IRA", "roth_ira", "tax_free"
    if norm in {"401k", "401 k", "401(k)"}:
        return "troweprice_401k", "T. Rowe Price 401(k)", "401k", "tax_deferred"
    if norm in {"ugma utma", "ugma", "utma"}:
        return "troweprice_ugma_utma", "T. Rowe Price UGMA/UTMA", "taxable", "taxable"
    if norm == "trust":
        return "troweprice_trust", "T. Rowe Price Trust", "taxable", "taxable"

    slug = _NON_ALNUM_RE.sub("_", norm).strip("_") or "imported"
    label = " ".join((raw_account_type or "").replace("_", " ").split())
    return f"troweprice_{slug}", f"T. Rowe Price {label}", "taxable", "taxable"


def sanitize_account_type_filter_list(raw: Any, *, field: str) -> list[str]:
    """Validate and normalize an `include_account_types` / `exclude_account_types` config list."""
    if not isinstance(raw, list):
        raise ValueError(f"{field} must be a list of non-empty strings.")
    if len(raw) > 50:
        raise ValueError(f"{field} may contain at most 50 entries.")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(f"{field} entries must be strings.")
        cleaned = " ".join(item.strip().split())
        if not cleaned or len(cleaned) > 64:
            raise ValueError(f"{field} entries must be 1..64 characters.")
        key = normalize_troweprice_account_type_token(cleaned)
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def normalize_troweprice_tx_action_and_amount(
    action_raw: str,
    amount: float,
    *,
    has_symbol: bool,
) -> tuple[str, str, float]:
    """Map T. Rowe Price Transaction Type strings into `(tx_type, category, signed_amount)`."""
    act = (action_raw or "").strip().lower()
    mag = abs(amount)
    neg_mag = -mag if mag else 0.0
    clean_amt = 0.0 if amount == 0.0 else amount

    if "tax" in act or "withholding" in act:
        return "tax", "Taxes", neg_mag
    if any(k in act for k in ("dividend", "reinvest", "cap gn", "capital gain")):
        return "dividend", "Dividends", mag
    if "interest" in act:
        return "interest", "Interest", mag
    if "fee" in act or "commission" in act:
        return "fee", "Investment", neg_mag
    if "contribution" in act:
        return "deposit", "Transfer", mag
    if any(k in act for k in ("exchange out", "exchange to", "transfer to", "transfer out", "transfer from")):
        return "transfer", "Transfer", neg_mag
    if any(k in act for k in ("exchange in", "exchange from", "transfer in", "conversion")):
        return "transfer", "Transfer", mag
    if "withdrawal" in act or "distribution" in act:
        return "withdrawal", "Transfer", neg_mag
    if "sell" in act or "redeem" in act or "cash in lieu" in act:
        return "sell", "Investment", neg_mag
    if "buy" in act or "purchase" in act or "spin-off" in act or "security received" in act:
        return "buy", "Investment", mag
    if has_symbol and clean_amt >= 0:
        return "buy", "Investment", clean_amt
    return ("spend" if clean_amt < 0 else "deposit"), "Uncategorized", clean_amt
