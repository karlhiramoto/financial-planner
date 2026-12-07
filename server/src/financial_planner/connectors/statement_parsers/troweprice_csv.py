"""Dedicated T. Rowe Price CSV parser helpers (PII-free, account-type filtered).

Supports T. Rowe Price Transaction History CSVs (`Account Type`, `Trade Date`,
`Transaction Type`, `Account Ticker`, `Net Dollar Amount`, ...) and Holdings CSVs.
`Owners` and raw `Account Number` values are never persisted or logged: accounts
are keyed by normalized `Account Type`, and `Owners` is only compared in memory as
a truncated SHA-256 digest to warn when one `Account Type` spans multiple owners.
"""

from __future__ import annotations

import hashlib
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
_WORD_RE = re.compile(r"[a-z0-9]+")
_WITHHOLDING_RE = re.compile(
    r"\bwithh(?:eld|olding)\b"
    r"|\btax(?:es)?\s+on\b"
    r"|\btax(?:es)?\s+(?:withheld|paid|payment)\b"
    r"|\b(?:federal|fed|state|foreign|nra)(?:\s+income)?\s+tax(?:es)?\b(?![\s-]*(?:exempt|free|deferred))"
)
_BARE_TAX_RE = re.compile(r"(?<![a-z0-9_-])tax(?:es)?\b")
_TAX_INCOME_EXCLUSIONS: tuple[str, ...] = (
    "exempt",
    "free",
    "non tax",
    "non_tax",
    "non-tax",
    "dividend",
    "interest",
    "income",
    "gain",
    "conv",
    "contrib",
    "deferral",
    "deferred",
)
_EXTERNAL_CASH_WORDS: frozenset[str] = frozenset(
    {"ach", "wire", "check", "eft", "systematic", "automatic", "payroll", "telephone"}
)
_REVERSAL_WORDS: frozenset[str] = frozenset(
    {"return", "returned", "refund", "reversal", "reversed", "excess", "cancel", "cancelled", "canceled"}
)

# (account_id, display_name, account_type, tax_bucket) keyed by normalized Account Type.
_KNOWN_ACCOUNT_TYPES: dict[str, tuple[str, str, str, str]] = {
    "rollover ira": ("troweprice_rollover_ira", "T. Rowe Price Rollover IRA", "traditional_ira", "tax_deferred"),
    "traditional ira": (
        "troweprice_traditional_ira",
        "T. Rowe Price Traditional IRA",
        "traditional_ira",
        "tax_deferred",
    ),
    "sep ira": ("troweprice_sep_ira", "T. Rowe Price SEP IRA", "traditional_ira", "tax_deferred"),
    "simple ira": ("troweprice_simple_ira", "T. Rowe Price SIMPLE IRA", "traditional_ira", "tax_deferred"),
    "roth ira": ("troweprice_roth_ira", "T. Rowe Price Roth IRA", "roth_ira", "tax_free"),
    "401k": ("troweprice_401k", "T. Rowe Price 401(k)", "401k", "tax_deferred"),
    "401 k": ("troweprice_401k", "T. Rowe Price 401(k)", "401k", "tax_deferred"),
    "401(k)": ("troweprice_401k", "T. Rowe Price 401(k)", "401k", "tax_deferred"),
    "ugma utma": ("troweprice_ugma_utma", "T. Rowe Price UGMA/UTMA", "taxable", "taxable"),
    "ugma": ("troweprice_ugma_utma", "T. Rowe Price UGMA/UTMA", "taxable", "taxable"),
    "utma": ("troweprice_ugma_utma", "T. Rowe Price UGMA/UTMA", "taxable", "taxable"),
    "trust": ("troweprice_trust", "T. Rowe Price Trust", "taxable", "taxable"),
    "individual": ("troweprice_individual", "T. Rowe Price Individual", "taxable", "taxable"),
    "joint": ("troweprice_joint", "T. Rowe Price Joint", "taxable", "taxable"),
}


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


def _filter_set(cfg: dict[str, Any], key: str) -> set[str]:
    raw = cfg.get(key)
    if not isinstance(raw, list):
        return set()
    return {normalize_troweprice_account_type_token(str(x)) for x in raw if str(x).strip()}


def has_account_type_filters(inst_config: dict[str, Any] | None) -> bool:
    """Return True when `include_account_types` or `exclude_account_types` is configured."""
    cfg = inst_config or {}
    return bool(_filter_set(cfg, "include_account_types") or _filter_set(cfg, "exclude_account_types"))


def should_include_troweprice_account_type(
    raw_account_type: str | None,
    inst_config: dict[str, Any] | None,
) -> bool:
    """Apply optional `include_account_types` / `exclude_account_types` institution filters."""
    cfg = inst_config or {}
    norm = normalize_troweprice_account_type_token(raw_account_type)
    inc_set = _filter_set(cfg, "include_account_types")
    if inc_set and norm not in inc_set:
        return False
    exc_set = _filter_set(cfg, "exclude_account_types")
    return norm not in exc_set


def is_known_troweprice_account_type(raw_account_type: str | None) -> bool:
    """Return True when `Account Type` maps to an explicit account type / tax bucket."""
    return normalize_troweprice_account_type_token(raw_account_type) in _KNOWN_ACCOUNT_TYPES


def resolve_troweprice_account_meta(
    raw_account_type: str | None,
    *,
    default_account_id: str | None = None,
) -> tuple[str, str | None, str, str]:
    """Map T. Rowe Price `Account Type` to `(account_id, display_name, account_type, tax_bucket)` without PII."""
    norm = normalize_troweprice_account_type_token(raw_account_type)
    if not norm:
        return default_account_id or "troweprice_imported", None, "taxable", "taxable"
    known = _KNOWN_ACCOUNT_TYPES.get(norm)
    if known is not None:
        return known
    slug = _NON_ALNUM_RE.sub("_", norm).strip("_") or "imported"
    label = " ".join((raw_account_type or "").replace("_", " ").split())
    return f"troweprice_{slug}", f"T. Rowe Price {label}", "taxable", "taxable"


class TrowePriceImportState:
    """Per-file filter, owner-collision, and unknown-type bookkeeping (never stores PII)."""

    def __init__(self, inst_config: dict[str, Any] | None, *, has_account_type_col: bool) -> None:
        self.inst_config = inst_config or {}
        self.has_account_type_col = has_account_type_col
        self.filters_configured = has_account_type_filters(self.inst_config)
        self.skipped_filtered_rows = 0
        self._owner_digests: dict[str, set[str]] = {}
        self._unknown_types: set[str] = set()

    @property
    def requires_review(self) -> bool:
        """Filters are configured but the CSV cannot be filtered (no `Account Type` column)."""
        return self.filters_configured and not self.has_account_type_col

    def include_row(self, raw_account_type: str) -> bool:
        """Return False (and count the skip) for rows excluded by configured filters."""
        if self.requires_review:
            self.skipped_filtered_rows += 1
            return False
        if not self.has_account_type_col:
            return True
        if should_include_troweprice_account_type(raw_account_type, self.inst_config):
            return True
        if raw_account_type:
            self.skipped_filtered_rows += 1
        return False

    def note_account(self, account_id: str, raw_account_type: str, raw_owners: str | None) -> None:
        """Record unknown account types and an in-memory owner digest for collision warnings."""
        if raw_account_type and not is_known_troweprice_account_type(raw_account_type):
            self._unknown_types.add(account_id)
        owners = " ".join((raw_owners or "").lower().split())
        if owners:
            digest = hashlib.sha256(owners.encode("utf-8")).hexdigest()[:16]
            self._owner_digests.setdefault(account_id, set()).add(digest)

    def warnings(self) -> list[str]:
        """Return PII-free warnings for the ingestion summary."""
        out: list[str] = []
        if self.requires_review:
            out.append(
                "include_account_types/exclude_account_types are configured but this CSV has no "
                "'Account Type' column; no rows were imported. Re-export with 'Account Type' or "
                "review the file manually."
            )
        elif not self.has_account_type_col:
            out.append(
                "T. Rowe Price CSV has no 'Account Type' column; accounts were resolved from masked "
                "account numbers and default to taxable. Verify account type and tax bucket."
            )
        for acc_id in sorted(self._unknown_types):
            out.append(
                f"Unrecognized T. Rowe Price account type for '{acc_id}'; defaulted to taxable/taxable. "
                "Verify account type and tax bucket in Accounts."
            )
        for acc_id, digests in sorted(self._owner_digests.items()):
            if len(digests) > 1:
                out.append(
                    f"'{acc_id}' combines {len(digests)} different owner registrations of the same "
                    "account type; positions and transactions were merged. Use exclude_account_types "
                    "or separate exports if these belong to different people."
                )
        return out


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


def _is_tax_withholding(act: str) -> bool:
    # Unambiguous withholding / tax-payment phrases win even when income words are present
    # ("FOREIGN TAX PAID ON DIVIDEND", "FEDERAL INCOME TAX"); exclusions only guard a bare "tax".
    if _WITHHOLDING_RE.search(act):
        return True
    if any(k in act for k in _TAX_INCOME_EXCLUSIONS):
        return False
    return bool(_BARE_TAX_RE.search(act))


def troweprice_external_cash_leg(action_raw: str) -> tuple[str, int] | None:
    """Return `(tx_type, sign)` for the external cash leg of a funded purchase / paid-out redemption.

    T. Rowe Price mutual-fund rows such as `XXXX CONTRIBUTION`, `SHARES PURCHASED ACH`, or
    `SHARES REDEEMED ACH` move money across the institution boundary *and* buy/sell fund shares.
    The parser books them as two legs: the `buy`/`sell` position leg (for wash-sale detection)
    plus this `deposit`/`withdrawal` leg (an external cashflow for TWR / Modified Dietz).
    Fee, income, tax, and Roth-conversion rows never get a cash leg.
    """
    act = " ".join((action_raw or "").strip().lower().split())
    if _is_tax_withholding(act):
        return None
    words = set(_WORD_RE.findall(act))
    if words & {"fee", "fees", "commission"} or any(k in act for k in ("interest", "dividend", "reinvest")):
        return None
    if "roth" in words or "conv" in words or "conversion" in words or "exchange" in words:
        return None
    is_reversal = bool(words & _REVERSAL_WORDS)
    if "contribution" in act or "contrib" in words:
        return ("withdrawal", -1) if is_reversal else ("deposit", 1)
    if words & _EXTERNAL_CASH_WORDS and "purchase" in act:
        return ("withdrawal", -1) if is_reversal else ("deposit", 1)
    if "withdrawal" in act or (words & _EXTERNAL_CASH_WORDS and ("redeem" in act or "redemption" in act)):
        return "withdrawal", -1
    return None


def normalize_troweprice_tx_action_and_amount(
    action_raw: str,
    amount: float,
    *,
    has_symbol: bool,
    account_type: str | None = None,
) -> tuple[str, str, float]:
    """Map T. Rowe Price Transaction Type strings into `(tx_type, category, signed_amount)`.

    T. Rowe Price exports `Net Dollar Amount` as a positive magnitude, so the sign is derived
    from the action using the ledger-wide cash convention: buys/fees/taxes/withdrawals are
    negative; sells/income/deposits are positive. External transfers and rollovers are
    `deposit`/`withdrawal` so TWR/Modified Dietz treats them as external cashflows. Externally
    funded purchases / paid-out redemptions return the `buy`/`sell` position leg here; callers add
    the matching cash leg from `troweprice_external_cash_leg`.

    Internal sweeps and Roth conversions are `transfer`, signed from the receiving position's view
    (`IN`/`FROM` = +, `OUT`/`TO` = -); `transfer` is ignored by TWR and spending and paired legs net
    to zero. Fund exchanges and share-class conversions inside one account are `sell` (+) of the
    old fund and `buy` (-) of the new fund so wash-sale detection sees the acquisition.
    """
    act = " ".join((action_raw or "").strip().lower().split())
    words = set(_WORD_RE.findall(act))
    mag = abs(amount)
    neg_mag = -mag if mag else 0.0
    clean_amt = 0.0 if amount == 0.0 else amount

    if _is_tax_withholding(act):
        if words & {"refund", "refunded"}:
            return "tax", "Taxes", mag
        return "tax", "Taxes", neg_mag
    if "partnership distribution" in act or any(
        k in act for k in ("dividend", "reinvest", "cap gn", "cap gain", "capital gain")
    ):
        return "dividend", "Dividends", mag
    if "interest" in act:
        return "interest", "Interest", mag
    if "income" in words:
        return "dividend", "Dividends", mag
    if "fee" in words or "fees" in words or "commission" in act:
        if words & {"refund", "refunded", "rebate"}:
            return "fee", "Investment", mag
        return "fee", "Investment", neg_mag

    # Externally funded purchases / paid-out redemptions: position leg (cash leg added by caller)
    cash_leg = troweprice_external_cash_leg(action_raw)
    if cash_leg is not None:
        return ("buy", "Investment", neg_mag) if cash_leg[1] > 0 else ("sell", "Investment", mag)

    # Internal sweeps between the brokerage account and its money-market sweep fund
    if "sweep to" in act:
        return "transfer", "Transfer", neg_mag
    if "sweep from" in act or "from brkge" in act or "from brokerage" in act:
        return "transfer", "Transfer", mag

    # Roth conversions (cross-account, same institution) stay `transfer`; fund exchanges and
    # share-class conversions inside one account are a sell of one fund and a buy of another.
    if "exchange" in words or "conv" in words or "conversion" in words:
        is_out = bool(words & {"out", "to", "redemption"}) or "ama" in words
        is_in = not is_out and (bool(words & {"in", "from", "purchase"}) or "non" in words)
        if "roth" in words or "contribution" in act or "contrib" in words:
            if is_out:
                return "transfer", "Transfer", neg_mag
            if is_in:
                return "transfer", "Transfer", mag
            return ("transfer", "Transfer", mag) if (account_type or "") == "roth_ira" else (
                "transfer",
                "Transfer",
                neg_mag,
            )
        if is_out:
            return "sell", "Investment", mag
        if is_in:
            return "buy", "Investment", neg_mag
        return "transfer", "Transfer", clean_amt

    # External account transfers and rollovers
    if "rollover" in words:
        return ("withdrawal", "Transfer", neg_mag) if words & {"out", "to"} else ("deposit", "Transfer", mag)
    if "transfer" in words:
        if words & {"out", "to"}:
            return "withdrawal", "Transfer", neg_mag
        if words & {"in", "from"}:
            return "deposit", "Transfer", mag
        return ("deposit" if clean_amt >= 0 else "withdrawal"), "Transfer", clean_amt

    if "distribution" in act:
        return "withdrawal", "Transfer", neg_mag
    if "sell" in act or "redeem" in act or "redemption" in act or "cash in lieu" in act:
        return "sell", "Investment", mag
    # Splits and spin-offs change share counts without cash; never a wash-sale acquisition
    if "split" in words or "spin" in act:
        return "corporate_action", "Investment", 0.0
    # In-kind securities received from outside the account are an external contribution of value
    if "security received" in act or "securities received" in act:
        return "deposit", "Transfer", mag
    if "securities delivered" in act or "security delivered" in act:
        return "withdrawal", "Transfer", neg_mag
    if "buy" in words or "purchase" in act or "purchased" in act:
        if words & _REVERSAL_WORDS:
            return "sell", "Investment", mag
        return "buy", "Investment", neg_mag
    if has_symbol:
        return "corporate_action", "Investment", clean_amt
    return ("spend" if clean_amt < 0 else "deposit"), "Uncategorized", clean_amt
