"""Deterministic Banking & Credit Card Spending, Categorization, Transfer Dedup & Recurring Engine.

Implements exact specifications from `design/04-financial-engines.md#5`:
- Priority-sorted regex categorization (`category_rules`) with invalid-regex protection + built-in fallbacks
  (strictly scoped to banking rows; never mutates brokerage buy/sell/dividend/interest or pending `tx_type`)
- Internal transfer & cross-currency FX conversion deduplication across owned accounts within ±3 days:
  - Same currency: `amount_a * amount_b < 0` and `abs(amount_a + amount_b) <= 0.01` (bank transfers & card payoffs)
  - Cross-currency FX: implied FX rate within ±3% of historical `fx_rates` on `booking_date`
  - Strictly 1-to-1 greedy matching (never pairs a transaction twice)
- Recurring charge detection (>= 3 occurrences, median spacing 27–33d monthly or 355–375d annual,
  max amount variance <= 15% from median), with full-history cadence resolution across short UI windows
- Multi-currency burn rate, savings rate, category/currency breakdowns, and monthly trends using
  historical nearest-date FX conversion (both USD and exact historical EUR summaries)
"""

from __future__ import annotations

import re
import statistics
from bisect import bisect_right
from datetime import date, timedelta
from typing import Any

from ..db.repository import LedgerRepository

VALID_CURRENCIES = {"USD", "EUR"}
BROKERAGE_PROTECTED_TX_TYPES = {"buy", "sell", "dividend", "interest"}
EXCLUDED_LIVING_TX_TYPES = {
    "buy",
    "sell",
    "transfer",
    "fx_conversion",
    "deposit",
    "withdrawal",
    "dividend",
    "interest",
}
TRANSFER_PAIR_ELIGIBLE_TYPES = {"spend", "income", "transfer", "fx_conversion", "deposit", "withdrawal"}
BANKING_ACCOUNT_TYPES = {"checking", "savings", "credit_card", "cash", "other"}
TRANSFER_WINDOW_DAYS = 3
FX_TOLERANCE_REL = 0.03
RECURRING_VARIANCE_MAX = 0.15

ADVISORY_DISCLAIMER = (
    "Spending, cash-flow, and savings-rate metrics are deterministic estimates derived from local synced "
    "banking/card transactions and cached FX rates. Review uncategorized rows and internal transfer pairs "
    "before making budgeting or tax decisions."
)

BUILTIN_FALLBACK_RULES: list[tuple[re.Pattern[str], str, str | None]] = [
    (
        re.compile(r"\b(supermarket|grocery|groceries|mercadona|carrefour|whole\s*foods|trader\s*joe|kroger|costco|lidl|aldi)\b", re.IGNORECASE),
        "Groceries",
        None,
    ),
    (
        re.compile(r"\b(restaurant|cafe|coffee|starbucks|uber\s*eats|doordash|glovo|bistro|bakery|dining)\b", re.IGNORECASE),
        "Dining",
        None,
    ),
    (
        re.compile(r"\b(cloud|hosting|netflix|spotify|icloud|apple\.com/bill|github|subscription|saas|aws|gcp)\b", re.IGNORECASE),
        "Subscriptions",
        None,
    ),
    (
        re.compile(r"\b(airline|iberia|delta|united|airbnb|hotel|uber|lyft|renfe|metro|train|flight|travel)\b", re.IGNORECASE),
        "Travel",
        None,
    ),
    (
        re.compile(r"\b(electric|water|gas|internet|fiber|telefonica|movistar|vodafone|comcast|verizon|utility|utilities)\b", re.IGNORECASE),
        "Utilities",
        None,
    ),
    (
        re.compile(r"\b(pharmacy|farmacia|clinic|hospital|dental|doctor|medical|health)\b", re.IGNORECASE),
        "Healthcare",
        None,
    ),
    (
        re.compile(r"\b(mortgage|hoa|rent|property\s*tax|landlord)\b", re.IGNORECASE),
        "Housing",
        None,
    ),
    (
        re.compile(r"\b(payroll|salary|direct\s*deposit|nomina|nómina)\b", re.IGNORECASE),
        "Salary",
        "income",
    ),
    (
        re.compile(r"\b(amazon|target|ikea|el\s*corte\s*ingles|zara|apple\s*store)\b", re.IGNORECASE),
        "Shopping",
        None,
    ),
]


def _parse_strict_iso_date(name: str, raw: str | None) -> date | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date (got {raw!r}).")
    try:
        return date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date (got {raw!r}).") from exc


def _parse_row_date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def _normalize_merchant_key(raw: str | None) -> str:
    """Normalize merchant string for recurring charge grouping (lowercase, strip store/ref digits)."""
    if not raw:
        return ""
    s = str(raw).lower()
    s = re.sub(r"#\s*\d+", " ", s)
    s = re.sub(r"\b\d{3,}\b", " ", s)
    s = re.sub(r"[^a-z\s]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _lookup_nearest_fx(
    fx_dates: list[str],
    fx_vals: list[float],
    target_date: str,
    fallback_fx: float,
) -> float:
    """Return EUR->USD rate on or most recently before `target_date` (same pattern as analyst.py)."""
    if not fx_dates:
        return fallback_fx
    idx = bisect_right(fx_dates, target_date)
    if idx > 0:
        return fx_vals[idx - 1]
    return fx_vals[0]


def _fx_rate_between(
    src_ccy: str,
    dst_ccy: str,
    booking_date: str,
    *,
    fx_dates: list[str],
    fx_vals: list[float],
    fallback_eur_usd: float,
    repo: LedgerRepository,
) -> float | None:
    """Return reference rate `src_ccy per 1 dst_ccy` on `booking_date`, or None if unavailable."""
    s, d = src_ccy.upper(), dst_ccy.upper()
    if s == d:
        return 1.0
    eur_usd = _lookup_nearest_fx(fx_dates, fx_vals, booking_date, fallback_eur_usd)
    if s == "USD" and d == "EUR":
        return eur_usd if eur_usd > 0 else None
    if s == "EUR" and d == "USD":
        return (1.0 / eur_usd) if eur_usd > 0 else None
    rate, as_of = repo.get_latest_fx_rate(d, s)
    if as_of == "missing" or rate <= 0.0:
        return None
    return rate


def apply_categorization_and_dedup(
    repo: LedgerRepository,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, int]:
    """Run categorization rules, ±3d same-currency/FX internal transfer pairing, and recurring detection."""
    start_dt = _parse_strict_iso_date("start_date", start_date)
    end_dt = _parse_strict_iso_date("end_date", end_date)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date}).")

    # Include active primary accounts PLUS inactive primary accounts not superseded by an active
    # primary in the same dedup_group so closing a standalone pocket never erases historical spending.
    all_accounts = repo.list_accounts(active_only=False)
    active_dedup_groups = {
        str(a["dedup_group"])
        for a in all_accounts
        if a["active"] and a["is_dedup_primary"] and a.get("dedup_group")
    }
    primary_accounts = {
        a["id"]: a
        for a in all_accounts
        if a["is_dedup_primary"]
        and (a["active"] or not a.get("dedup_group") or str(a["dedup_group"]) not in active_dedup_groups)
    }
    fx_rows = repo.list_fx_rates("EUR", "USD")
    fx_dates = [str(r["as_of_date"]) for r in fx_rows]
    fx_vals = [float(r["rate"]) for r in fx_rows]
    latest_fx, _ = repo.get_latest_fx_rate("EUR", "USD")

    # Pad query window by ±3d for cross-boundary transfer pairing
    query_start = (start_dt - timedelta(days=TRANSFER_WINDOW_DAYS)).isoformat() if start_dt else None
    query_end = (end_dt + timedelta(days=TRANSFER_WINDOW_DAYS)).isoformat() if end_dt else None

    categorized_count = 0
    transfers_paired_count = 0
    recurring_detected_count = 0

    with repo.connect() as conn:
        rule_rows = conn.execute(
            """
            SELECT id, pattern, category, tx_type, property_id, priority
            FROM category_rules
            WHERE enabled = 1
            ORDER BY priority ASC, id ASC
            """
        ).fetchall()

        compiled_rules: list[tuple[re.Pattern[str], str, str | None, str | None]] = []
        for r in rule_rows:
            try:
                compiled_rules.append(
                    (
                        re.compile(str(r["pattern"]), re.IGNORECASE),
                        str(r["category"]),
                        str(r["tx_type"]).strip().lower() if r["tx_type"] else None,
                        str(r["property_id"]) if r["property_id"] else None,
                    )
                )
            except re.error:
                continue

        clauses: list[str] = []
        params: list[Any] = []
        if query_start:
            clauses.append("booking_date >= ?")
            params.append(query_start)
        if query_end:
            clauses.append("booking_date <= ?")
            params.append(query_end)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        all_rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM transactions {where} ORDER BY booking_date ASC, id ASC",  # noqa: S608
                params,
            ).fetchall()
        ]
        txs = [t for t in all_rows if t["account_id"] in primary_accounts]

        # ── Pass 1: Banking-Safe Categorization ───────────────────────────
        for tx in txs:
            tx_dt = _parse_row_date(tx.get("booking_date"))
            if start_dt and tx_dt and tx_dt < start_dt:
                continue
            if end_dt and tx_dt and tx_dt > end_dt:
                continue

            acc = primary_accounts[tx["account_id"]]
            acc_type = str(acc.get("account_type") or "").lower()
            cur_type = str(tx.get("tx_type") or "spend").strip().lower()

            # Strictly protect brokerage accounts and investment tx types (preserves wash-sale ledger!)
            if acc_type not in BANKING_ACCOUNT_TYPES or cur_type in BROKERAGE_PROTECTED_TX_TYPES:
                continue

            haystack = f"{tx.get('merchant') or ''} {tx.get('description') or ''}".strip()
            if not haystack:
                continue

            cur_cat = str(tx.get("category") or "Uncategorized")
            cur_prop = tx.get("property_id")
            new_cat = cur_cat
            new_type = cur_type
            new_prop = cur_prop

            matched_custom = False
            for pat, cat, rule_tx_type, rule_prop_id in compiled_rules:
                if pat.search(haystack):
                    new_cat = cat
                    # Never overwrite `pending` tx_type so `include_pending=False` always stays accurate
                    if rule_tx_type and cur_type != "pending" and rule_tx_type not in BROKERAGE_PROTECTED_TX_TYPES:
                        new_type = rule_tx_type
                    if rule_prop_id:
                        new_prop = rule_prop_id
                    matched_custom = True
                    break

            if not matched_custom and cur_cat in {"", "Uncategorized"}:
                for pat, cat, fb_tx_type in BUILTIN_FALLBACK_RULES:
                    if pat.search(haystack):
                        if fb_tx_type == "income" and float(tx.get("amount_local") or 0.0) <= 0.0:
                            continue
                        new_cat = cat
                        if fb_tx_type and cur_type != "pending":
                            new_type = fb_tx_type
                        break

            if new_cat != cur_cat or new_type != cur_type or new_prop != cur_prop:
                conn.execute(
                    "UPDATE transactions SET category = ?, tx_type = ?, property_id = ? WHERE id = ?",
                    (new_cat, new_type, new_prop, tx["id"]),
                )
                tx["category"] = new_cat
                tx["tx_type"] = new_type
                tx["property_id"] = new_prop
                categorized_count += 1

        # ── Pass 2: 1-to-1 Internal Transfer & Cross-Currency FX Pairing ──
        used_ids: set[int] = set()
        for tx in txs:
            if tx.get("transfer_pair_tx_id") is not None:
                used_ids.add(int(tx["id"]))
                used_ids.add(int(tx["transfer_pair_tx_id"]))

        outflows: list[tuple[date, dict[str, Any]]] = []
        inflows: list[tuple[date, dict[str, Any]]] = []
        for tx in txs:
            tid = int(tx["id"])
            if tid in used_ids:
                continue
            if str(tx.get("tx_type") or "").lower() not in TRANSFER_PAIR_ELIGIBLE_TYPES:
                continue
            tx_dt = _parse_row_date(tx.get("booking_date"))
            if tx_dt is None:
                continue
            amt = float(tx.get("amount_local") or 0.0)
            if amt < -1e-6:
                outflows.append((tx_dt, tx))
            elif amt > 1e-6:
                inflows.append((tx_dt, tx))

        candidate_pairs: list[tuple[int, float, int, int, int, dict[str, Any], dict[str, Any]]] = []
        for out_dt, out_tx in outflows:
            out_id = int(out_tx["id"])
            out_amt = float(out_tx["amount_local"])
            out_ccy = str(out_tx.get("currency") or "USD").upper()
            for in_dt, in_tx in inflows:
                if out_tx["account_id"] == in_tx["account_id"]:
                    continue
                day_diff = abs((in_dt - out_dt).days)
                if day_diff > TRANSFER_WINDOW_DAYS:
                    continue
                in_id = int(in_tx["id"])
                in_amt = float(in_tx["amount_local"])
                in_ccy = str(in_tx.get("currency") or "USD").upper()

                if out_ccy == in_ccy:
                    diff_abs = abs(out_amt + in_amt)
                    if diff_abs <= 0.01:
                        candidate_pairs.append((0, diff_abs, day_diff, out_id, in_id, out_tx, in_tx))
                else:
                    ref_rate = _fx_rate_between(
                        out_ccy,
                        in_ccy,
                        out_dt.isoformat(),
                        fx_dates=fx_dates,
                        fx_vals=fx_vals,
                        fallback_eur_usd=latest_fx,
                        repo=repo,
                    )
                    if ref_rate is None or ref_rate <= 0.0:
                        continue
                    implied_rate = abs(out_amt) / abs(in_amt)
                    rel_err = abs(implied_rate - ref_rate) / ref_rate
                    if rel_err <= FX_TOLERANCE_REL:
                        candidate_pairs.append((1, rel_err, day_diff, out_id, in_id, out_tx, in_tx))

        candidate_pairs.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))
        for _, _, _, out_id, in_id, out_tx, in_tx in candidate_pairs:
            if out_id in used_ids or in_id in used_ids:
                continue
            used_ids.add(out_id)
            used_ids.add(in_id)
            conn.execute(
                "UPDATE transactions SET is_internal_transfer = 1, transfer_pair_tx_id = ? WHERE id = ?",
                (in_id, out_id),
            )
            conn.execute(
                "UPDATE transactions SET is_internal_transfer = 1, transfer_pair_tx_id = ? WHERE id = ?",
                (out_id, in_id),
            )
            out_tx["is_internal_transfer"] = 1
            out_tx["transfer_pair_tx_id"] = in_id
            in_tx["is_internal_transfer"] = 1
            in_tx["transfer_pair_tx_id"] = out_id
            transfers_paired_count += 1

        # ── Pass 3: Recurring Outflow Detection (Full Primary History) ────
        hist_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, account_id, booking_date, amount_local, currency, merchant, description,
                       tx_type, is_internal_transfer, is_recurring
                FROM transactions
                WHERE is_internal_transfer = 0
                  AND amount_local < 0
                  AND tx_type = 'spend'
                ORDER BY booking_date ASC, id ASC
                """
            ).fetchall()
            if r["account_id"] in primary_accounts
        ]
        groups: dict[tuple[str, str], list[tuple[date, dict[str, Any]]]] = {}
        for row in hist_rows:
            mkey = _normalize_merchant_key(row.get("merchant") or row.get("description"))
            tx_dt = _parse_row_date(row.get("booking_date"))
            if not mkey or tx_dt is None:
                continue
            ccy = str(row.get("currency") or "USD").upper()
            groups.setdefault((mkey, ccy), []).append((tx_dt, row))

        for _, items in groups.items():
            if len(items) < 3:
                continue
            items.sort(key=lambda x: (x[0], int(x[1]["id"])))
            gaps = [(items[i + 1][0] - items[i][0]).days for i in range(len(items) - 1)]
            if not gaps:
                continue
            med_gap = statistics.median(gaps)
            is_monthly = 27.0 <= med_gap <= 33.0
            is_annual = 355.0 <= med_gap <= 375.0
            if not (is_monthly or is_annual):
                continue

            amounts = [abs(float(it[1]["amount_local"])) for it in items]
            med_amt = statistics.median(amounts)
            if med_amt <= 0.0:
                continue
            if not all(abs(a - med_amt) / med_amt <= RECURRING_VARIANCE_MAX for a in amounts):
                continue

            for _, tx_row in items:
                if not int(tx_row.get("is_recurring") or 0):
                    conn.execute("UPDATE transactions SET is_recurring = 1 WHERE id = ?", (tx_row["id"],))
                recurring_detected_count += 1

    return {
        "categorized": categorized_count,
        "transfers_paired": transfers_paired_count,
        "recurring_detected": recurring_detected_count,
    }


def _resolve_full_history_recurring_cadence(
    repo: LedgerRepository,
    primary_accounts: dict[str, dict[str, Any]],
) -> dict[tuple[str, str], str]:
    """Compute exact `monthly` vs `annual` cadence per `(merchant_key, currency)` from full primary history.

    Prevents 1-occurrence annual charges inside short `30D`/`90D` windows from misclassifying as monthly.
    """
    with repo.connect() as conn:
        rows = conn.execute(
            """
            SELECT account_id, booking_date, currency, merchant, description
            FROM transactions
            WHERE is_internal_transfer = 0
              AND is_recurring = 1
              AND amount_local < 0
              AND tx_type = 'spend'
            ORDER BY booking_date ASC, id ASC
            """
        ).fetchall()

    dates_by_key: dict[tuple[str, str], list[date]] = {}
    for row in rows:
        acc = primary_accounts.get(row["account_id"])
        if acc is None:
            continue
        mkey = _normalize_merchant_key(row["merchant"] or row["description"])
        tx_dt = _parse_row_date(row["booking_date"])
        if not mkey or tx_dt is None:
            continue
        ccy = str(row["currency"] or acc.get("currency") or "USD").upper()
        dates_by_key.setdefault((mkey, ccy), []).append(tx_dt)

    cadence_map: dict[tuple[str, str], str] = {}
    for key, dlist in dates_by_key.items():
        if len(dlist) >= 2:
            dlist.sort()
            gaps = [(dlist[i + 1] - dlist[i]).days for i in range(len(dlist) - 1)]
            if gaps and statistics.median(gaps) >= 300.0:
                cadence_map[key] = "annual"
                continue
        cadence_map[key] = "monthly"
    return cadence_map


def _convert_tx_amounts(
    tx: dict[str, Any],
    *,
    fx_dates: list[str],
    fx_vals: list[float],
    latest_fx: float,
    repo: LedgerRepository,
    warnings: list[str],
    seen_warnings: set[str],
) -> tuple[float, float]:
    """Return `(amount_usd, amount_eur)` using nearest historical FX rate on `booking_date`."""
    ccy = str(tx.get("currency") or "USD").upper()
    amt_local = float(tx.get("amount_local") or 0.0)
    booking_date = str(tx.get("booking_date") or "")[:10]
    hist_fx = _lookup_nearest_fx(fx_dates, fx_vals, booking_date, latest_fx)
    safe_fx = hist_fx if hist_fx > 0.0 else (latest_fx if latest_fx > 0.0 else 1.10)

    if ccy == "USD":
        return amt_local, amt_local / safe_fx
    if ccy == "EUR":
        return amt_local * safe_fx, amt_local

    amt_usd, warn = repo.convert_to_usd(amt_local, ccy)
    if warn and warn not in seen_warnings:
        seen_warnings.add(warn)
        warnings.append(warn)
    return amt_usd, amt_usd / safe_fx


def analyze_spending(
    repo: LedgerRepository,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    currency: str = "USD",
    include_pending: bool = False,
    run_pipeline: bool = True,
    transaction_limit: int = 25,
) -> dict[str, Any]:
    """Analyze multi-currency banking & credit card spending, burn rate, savings rate, and recurring charges."""
    display_currency = str(currency or "USD").strip().upper()
    if display_currency not in VALID_CURRENCIES:
        raise ValueError(f"Unsupported currency '{display_currency}'. Expected one of {sorted(VALID_CURRENCIES)}.")

    start_dt = _parse_strict_iso_date("start_date", start_date)
    end_dt = _parse_strict_iso_date("end_date", end_date)
    if start_dt and end_dt and start_dt > end_dt:
        raise ValueError(f"start_date ({start_date}) cannot be after end_date ({end_date}).")

    if isinstance(transaction_limit, bool) or not isinstance(transaction_limit, int) or transaction_limit < 1:
        raise ValueError("transaction_limit must be an integer >= 1.")

    if run_pipeline:
        apply_categorization_and_dedup(repo, start_date=start_date, end_date=end_date)

    fx_rows = repo.list_fx_rates("EUR", "USD")
    fx_dates = [str(r["as_of_date"]) for r in fx_rows]
    fx_vals = [float(r["rate"]) for r in fx_rows]
    latest_fx, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")

    # Include active primary accounts PLUS inactive primary accounts not superseded by an active
    # primary in the same dedup_group so closing a standalone pocket never erases historical spending.
    all_accounts = repo.list_accounts(active_only=False)
    active_dedup_groups = {
        str(a["dedup_group"])
        for a in all_accounts
        if a["active"] and a["is_dedup_primary"] and a.get("dedup_group")
    }
    primary_accounts = {
        a["id"]: a
        for a in all_accounts
        if a["is_dedup_primary"]
        and (a["active"] or not a.get("dedup_group") or str(a["dedup_group"]) not in active_dedup_groups)
    }
    full_cadence_map = _resolve_full_history_recurring_cadence(repo, primary_accounts)

    raw_txs = repo.list_transactions(start_date=start_date, end_date=end_date)
    scoped_txs = [tx for tx in raw_txs if tx["account_id"] in primary_accounts]

    warnings: list[str] = []
    seen_warnings: set[str] = set()
    if fx_as_of == "fallback":
        msg = "No cached EUR/USD FX rates found; using fallback rate (1.10) until GLOBAL market sync runs."
        warnings.append(msg)
        seen_warnings.add(msg)

    total_spend_usd = 0.0
    total_spend_eur = 0.0
    total_income_usd = 0.0
    total_income_eur = 0.0
    internal_transfers_excluded_count = 0
    internal_transfers_excluded_usd = 0.0
    counted_transfer_ids: set[int] = set()

    by_category_agg: dict[str, dict[str, Any]] = {}
    by_currency_agg: dict[str, dict[str, float]] = {}
    monthly_agg: dict[str, dict[str, float]] = {}
    recurring_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    display_transactions: list[dict[str, Any]] = []
    effective_dates: list[date] = []

    for tx in scoped_txs:
        acc = primary_accounts[tx["account_id"]]
        acc_type = str(acc.get("account_type") or "").lower()
        tx_type = str(tx.get("tx_type") or "spend").lower()
        is_internal = bool(tx.get("is_internal_transfer"))
        is_recurring = bool(tx.get("is_recurring"))

        if tx_type in BROKERAGE_PROTECTED_TX_TYPES:
            continue
        if tx_type == "pending" and not include_pending:
            continue

        amt_local = float(tx.get("amount_local") or 0.0)
        ccy = str(tx.get("currency") or acc.get("currency") or "USD").upper()
        amt_usd, amt_eur = _convert_tx_amounts(
            tx,
            fx_dates=fx_dates,
            fx_vals=fx_vals,
            latest_fx=latest_fx,
            repo=repo,
            warnings=warnings,
            seen_warnings=seen_warnings,
        )
        booking_date = str(tx.get("booking_date") or "")[:10]
        b_dt = _parse_row_date(booking_date)

        is_banking_acct = acc_type in BANKING_ACCOUNT_TYPES
        if not is_banking_acct and not is_internal:
            continue

        display_transactions.append(
            {
                "id": int(tx["id"]),
                "account_id": str(tx["account_id"]),
                "account_name": str(acc["name"]),
                "booking_date": booking_date,
                "merchant": str(tx.get("merchant") or ""),
                "description": str(tx.get("description") or ""),
                "category": str(tx.get("category") or "Uncategorized"),
                "tx_type": tx_type,
                "amount_local": round(amt_local, 2),
                "currency": ccy,
                "amount_usd": round(amt_usd, 2),
                "amount_eur": round(amt_eur, 2),
                "is_internal_transfer": is_internal,
                "is_recurring": is_recurring,
            }
        )

        if is_internal:
            internal_transfers_excluded_count += 1
            pair_id = tx.get("transfer_pair_tx_id")
            tx_id = int(tx["id"])
            if pair_id is not None:
                if tx_id not in counted_transfer_ids and int(pair_id) not in counted_transfer_ids:
                    internal_transfers_excluded_usd += abs(amt_usd)
                    counted_transfer_ids.add(tx_id)
                    counted_transfer_ids.add(int(pair_id))
            elif amt_local < 0.0:
                internal_transfers_excluded_usd += abs(amt_usd)
            continue

        if tx_type in EXCLUDED_LIVING_TX_TYPES:
            continue

        if b_dt is not None:
            effective_dates.append(b_dt)

        month_key = booking_date[:7]
        m_entry = monthly_agg.setdefault(
            month_key,
            {"spend_usd": 0.0, "income_usd": 0.0, "spend_eur": 0.0, "income_eur": 0.0},
        )

        is_spend = (tx_type in {"spend", "fee", "tax", "property_expense"} and amt_local < 0.0) or (
            tx_type == "pending" and include_pending and amt_local < 0.0
        )
        is_income = (tx_type in {"income", "rent"} and amt_local > 0.0) or (
            tx_type == "pending" and include_pending and amt_local > 0.0
        )

        if is_spend:
            spend_usd = abs(amt_usd)
            spend_eur = abs(amt_eur)
            total_spend_usd += spend_usd
            total_spend_eur += spend_eur
            m_entry["spend_usd"] += spend_usd
            m_entry["spend_eur"] += spend_eur

            cat = str(tx.get("category") or "Uncategorized")
            c_entry = by_category_agg.setdefault(cat, {"usd": 0.0, "eur": 0.0, "count": 0})
            c_entry["usd"] += spend_usd
            c_entry["eur"] += spend_eur
            c_entry["count"] += 1

            ccy_entry = by_currency_agg.setdefault(ccy, {"local": 0.0, "usd": 0.0})
            ccy_entry["local"] += abs(amt_local)
            ccy_entry["usd"] += spend_usd

            if is_recurring:
                mkey = _normalize_merchant_key(tx.get("merchant") or tx.get("description")) or f"tx_{tx['id']}"
                recurring_groups.setdefault((mkey, ccy), []).append(
                    {
                        "merchant": str(tx.get("merchant") or tx.get("description") or "Recurring Charge"),
                        "category": cat,
                        "booking_date": booking_date,
                        "date_obj": b_dt,
                        "amount_usd": spend_usd,
                    }
                )
        elif is_income:
            total_income_usd += amt_usd
            total_income_eur += amt_eur
            m_entry["income_usd"] += amt_usd
            m_entry["income_eur"] += amt_eur

    # Resolve effective window guaranteeing start_date <= end_date even on empty one-sided ranges
    eff_start_dt = start_dt or (min(effective_dates) if effective_dates else (end_dt or date.today()))
    eff_end_dt = end_dt or (max(effective_dates) if effective_dates else eff_start_dt)
    days_spanned = max(1, (eff_end_dt - eff_start_dt).days + 1)
    months_by_days = max(1.0, days_spanned / 30.4375)
    if start_dt is None and end_dt is None and monthly_agg:
        months_covered = round(max(float(len(monthly_agg)), months_by_days, 1.0), 2)
    else:
        months_covered = round(months_by_days, 2)

    monthly_burn_usd = total_spend_usd / months_covered
    monthly_burn_eur = total_spend_eur / months_covered
    monthly_income_usd = total_income_usd / months_covered
    monthly_income_eur = total_income_eur / months_covered
    net_savings_usd = total_income_usd - total_spend_usd
    net_savings_eur = total_income_eur - total_spend_eur
    savings_rate_pct = (
        ((total_income_usd - total_spend_usd) / total_income_usd * 100.0)
        if total_income_usd > 0.0
        else None
    )

    by_category = [
        {
            "category": cat,
            "total_usd": round(vals["usd"], 2),
            "total_eur": round(vals["eur"], 2),
            "monthly_avg_usd": round(vals["usd"] / months_covered, 2),
            "monthly_avg_eur": round(vals["eur"] / months_covered, 2),
            "share_pct": round((vals["usd"] / total_spend_usd * 100.0) if total_spend_usd > 0.0 else 0.0, 2),
            "tx_count": int(vals["count"]),
        }
        for cat, vals in sorted(by_category_agg.items(), key=lambda kv: (-kv[1]["usd"], kv[0]))
    ]

    by_currency = [
        {
            "currency": ccy,
            "spend_local": round(vals["local"], 2),
            "spend_usd": round(vals["usd"], 2),
            "share_pct": round((vals["usd"] / total_spend_usd * 100.0) if total_spend_usd > 0.0 else 0.0, 2),
        }
        for ccy, vals in sorted(by_currency_agg.items(), key=lambda kv: (-kv[1]["usd"], kv[0]))
    ]

    monthly_trend = [
        {
            "month": month_str,
            "spend_usd": round(vals["spend_usd"], 2),
            "income_usd": round(vals["income_usd"], 2),
            "net_usd": round(vals["income_usd"] - vals["spend_usd"], 2),
            "spend_eur": round(vals["spend_eur"], 2),
            "income_eur": round(vals["income_eur"], 2),
        }
        for month_str, vals in sorted(monthly_agg.items())
    ]

    recurring_charges: list[dict[str, Any]] = []
    for key, items in recurring_groups.items():
        items.sort(key=lambda x: x["booking_date"])
        cadence = full_cadence_map.get(key)
        if cadence is None:
            dates_list = [it["date_obj"] for it in items if it["date_obj"] is not None]
            cadence = "monthly"
            if len(dates_list) >= 2:
                gaps = [(dates_list[i + 1] - dates_list[i]).days for i in range(len(dates_list) - 1)]
                if gaps and statistics.median(gaps) >= 300.0:
                    cadence = "annual"
        avg_usd = sum(it["amount_usd"] for it in items) / len(items)
        annualized_usd = avg_usd * (12.0 if cadence == "monthly" else 1.0)
        latest = items[-1]
        recurring_charges.append(
            {
                "merchant": latest["merchant"],
                "category": latest["category"],
                "cadence": cadence,
                "avg_amount_usd": round(avg_usd, 2),
                "annualized_usd": round(annualized_usd, 2),
                "occurrences": len(items),
                "last_date": latest["booking_date"],
            }
        )
    recurring_charges.sort(key=lambda r: (-r["annualized_usd"], r["merchant"]))
    recurring_monthly_usd = sum(r["annualized_usd"] / 12.0 for r in recurring_charges)

    display_transactions.sort(key=lambda t: (t["booking_date"], t["id"]), reverse=True)
    transactions_total_count = len(display_transactions)
    capped_transactions = display_transactions[:transaction_limit]

    with repo.connect() as conn:
        rule_rows = conn.execute(
            """
            SELECT id, pattern, category, tx_type, priority
            FROM category_rules
            WHERE enabled = 1
            ORDER BY priority ASC, id ASC
            """
        ).fetchall()
    category_rules = [
        {
            "id": int(r["id"]),
            "pattern": str(r["pattern"]),
            "category": str(r["category"]),
            "tx_type": r["tx_type"],
            "priority": int(r["priority"]),
        }
        for r in rule_rows
    ]

    return {
        "start_date": eff_start_dt.isoformat(),
        "end_date": eff_end_dt.isoformat(),
        "months_covered": months_covered,
        "display_currency": display_currency,
        "fx_usd_per_eur": round(latest_fx, 6),
        "fx_as_of": fx_as_of,
        "include_pending": bool(include_pending),
        "summary": {
            "total_spend_usd": round(total_spend_usd, 2),
            "total_spend_eur": round(total_spend_eur, 2),
            "total_income_usd": round(total_income_usd, 2),
            "total_income_eur": round(total_income_eur, 2),
            "net_savings_usd": round(net_savings_usd, 2),
            "net_savings_eur": round(net_savings_eur, 2),
            "monthly_burn_usd": round(monthly_burn_usd, 2),
            "monthly_burn_eur": round(monthly_burn_eur, 2),
            "monthly_income_usd": round(monthly_income_usd, 2),
            "monthly_income_eur": round(monthly_income_eur, 2),
            "savings_rate_pct": round(savings_rate_pct, 2) if savings_rate_pct is not None else None,
            "internal_transfers_excluded_count": internal_transfers_excluded_count,
            "internal_transfers_excluded_usd": round(internal_transfers_excluded_usd, 2),
            "recurring_monthly_usd": round(recurring_monthly_usd, 2),
        },
        "by_category": by_category,
        "by_currency": by_currency,
        "monthly_trend": monthly_trend,
        "recurring_charges": recurring_charges,
        "transactions": capped_transactions,
        "transactions_total_count": transactions_total_count,
        "category_rules": category_rules,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
