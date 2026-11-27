"""Multi-currency Net Worth aggregation, deduplication, and FX attribution engine.

Implements exact formulas specified in `design/04-financial-engines.md#1`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..db.repository import LedgerRepository

BROKER_ACCOUNT_TYPES = {"taxable", "traditional_ira", "roth_ira", "401k", "eu_pension", "bond"}
CASH_ACCOUNT_TYPES = {"checking", "savings", "private_note"}
CREDIT_CARD_TYPES = {"credit_card"}
STANDALONE_DEBT_TYPES = {"loan", "mortgage"}


def compute_fx_attribution(
    *,
    start_usd: float,
    start_fx: float,
    end_usd: float,
    end_fx: float,
) -> dict[str, float]:
    """Decompose EUR net-worth change into organic return vs. FX rate movement.

    Guarantees exact rounded identity: `delta_total_eur == round(delta_organic_eur + delta_fx_eur, 2)`.
    """
    if start_fx <= 0 or end_fx <= 0:
        raise ValueError("FX rates must be strictly positive")
    start_eur = round(start_usd / start_fx, 2)
    end_eur = round(end_usd / end_fx, 2)
    delta_total_eur = round(end_eur - start_eur, 2)
    delta_organic_eur = round((end_usd - start_usd) / end_fx, 2)
    delta_fx_eur = round(delta_total_eur - delta_organic_eur, 2)
    return {
        "start_eur": start_eur,
        "end_eur": end_eur,
        "delta_total_usd": round(end_usd - start_usd, 2),
        "delta_total_eur": delta_total_eur,
        "delta_organic_eur": delta_organic_eur,
        "delta_fx_eur": delta_fx_eur,
    }


def _holding_value_usd(repo: LedgerRepository, holding: dict[str, Any], warnings: set[str]) -> float:
    """Convert holding local value dynamically at the latest cached FX rate."""
    mv_local = float(holding.get("market_value_local") or 0.0)
    ccy = str(holding.get("currency") or "USD").upper()
    if mv_local != 0.0:
        val, warn = repo.convert_to_usd(mv_local, ccy)
        if warn:
            warnings.add(warn)
        return val
    return float(holding.get("market_value_usd") or 0.0)


def compute_net_worth_summary(
    repo: LedgerRepository,
    *,
    currency: str = "USD",
    start_date: str | None = None,
    end_date: str | None = None,
    persist_snapshot: bool = False,
) -> dict[str, Any]:
    """Compute current deduplicated Net Worth + historical snapshots + FX attribution."""
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    accounts = repo.list_accounts(active_only=True)
    holdings = repo.list_latest_holdings(primary_only=True)
    properties = repo.list_properties_with_mortgages()

    fx_warnings: set[str] = set()

    holdings_by_account: dict[str, float] = {}
    for h in holdings:
        h_usd = _holding_value_usd(repo, h, fx_warnings)
        holdings_by_account[h["account_id"]] = holdings_by_account.get(h["account_id"], 0.0) + h_usd

    brokers_usd = 0.0
    cash_usd = 0.0
    credit_card_debt_usd = 0.0
    standalone_loan_debt_usd = 0.0
    dedup_excluded_accounts: list[str] = []
    tax_bucket_breakdown: dict[str, float] = {}

    for acc in accounts:
        if not acc["include_in_net_worth"]:
            continue
        if not acc["is_dedup_primary"]:
            dedup_excluded_accounts.append(acc["name"])
            continue

        acct_type = acc["account_type"]
        cash_bal_usd, warn = repo.convert_to_usd(float(acc["balance_local"]), acc["currency"])
        if warn:
            fx_warnings.add(warn)
        pos_val_usd = holdings_by_account.get(acc["id"], 0.0)

        if acct_type in BROKER_ACCOUNT_TYPES:
            acct_total = pos_val_usd + cash_bal_usd
            brokers_usd += acct_total
            bucket = acc["tax_bucket"]
            tax_bucket_breakdown[bucket] = tax_bucket_breakdown.get(bucket, 0.0) + acct_total
        elif acct_type in CASH_ACCOUNT_TYPES:
            cash_usd += cash_bal_usd + pos_val_usd
        elif acct_type in CREDIT_CARD_TYPES:
            # Credit cards net against liquid cash (per design/04-financial-engines.md#1)
            debt = abs(cash_bal_usd)
            credit_card_debt_usd += debt
            cash_usd -= debt
        elif acct_type in STANDALONE_DEBT_TYPES:
            # Standalone loans/mortgages reduce total_usd & add to total_debt_usd without distorting liquid cash
            standalone_loan_debt_usd += abs(cash_bal_usd)
        else:
            brokers_usd += pos_val_usd + cash_bal_usd

    primary_residence_value_usd = 0.0
    primary_residence_debt_usd = 0.0
    rental_value_usd = 0.0
    rental_debt_usd = 0.0

    for prop in properties:
        val_usd, warn = repo.convert_to_usd(float(prop["estimated_value"]), prop["currency"])
        if warn:
            fx_warnings.add(warn)
        prop_debt_usd = 0.0
        for m in prop.get("mortgages", []):
            m_usd, m_warn = repo.convert_to_usd(float(m["principal_balance"]), m["currency"])
            if m_warn:
                fx_warnings.add(m_warn)
            prop_debt_usd += m_usd

        if prop["property_role"] == "primary_residence":
            primary_residence_value_usd += val_usd
            primary_residence_debt_usd += prop_debt_usd
        else:
            rental_value_usd += val_usd
            rental_debt_usd += prop_debt_usd

    primary_residence_net_usd = primary_residence_value_usd - primary_residence_debt_usd
    rental_real_estate_net_usd = rental_value_usd - rental_debt_usd
    total_debt_usd = primary_residence_debt_usd + rental_debt_usd + credit_card_debt_usd + standalone_loan_debt_usd
    total_usd = (
        brokers_usd
        + cash_usd
        + primary_residence_net_usd
        + rental_real_estate_net_usd
        - standalone_loan_debt_usd
    )
    total_eur = total_usd / fx_rate if fx_rate > 0 else total_usd

    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    current_snapshot = {
        "as_of_date": today_str,
        "fx_usd_per_eur": round(fx_rate, 6),
        "brokers_usd": round(brokers_usd, 2),
        "cash_usd": round(cash_usd, 2),
        "primary_residence_net_usd": round(primary_residence_net_usd, 2),
        "rental_real_estate_net_usd": round(rental_real_estate_net_usd, 2),
        "total_debt_usd": round(total_debt_usd, 2),
        "total_usd": round(total_usd, 2),
        "total_eur": round(total_eur, 2),
        "source": "computed",
    }
    if persist_snapshot and (accounts or properties):
        repo.upsert_net_worth_snapshot(current_snapshot)

    history = repo.list_net_worth_snapshots(start_date=start_date, end_date=end_date)
    in_date_window = (not start_date or today_str >= start_date) and (not end_date or today_str <= end_date)
    if (accounts or properties) and in_date_window and (not history or history[-1]["as_of_date"] < today_str):
        history = [*history, current_snapshot]

    fx_attribution = None
    if len(history) >= 2:
        prev = history[-2]
        curr = history[-1]
        if prev["fx_usd_per_eur"] > 0 and curr["fx_usd_per_eur"] > 0:
            fx_attribution = compute_fx_attribution(
                start_usd=float(prev["total_usd"]),
                start_fx=float(prev["fx_usd_per_eur"]),
                end_usd=float(curr["total_usd"]),
                end_fx=float(curr["fx_usd_per_eur"]),
            )
            fx_attribution["from_date"] = prev["as_of_date"]
            fx_attribution["to_date"] = curr["as_of_date"]

    institutions = repo.list_institutions(enabled_only=True)
    stale_sources = [inst["name"] for inst in institutions if not repo.is_institution_fresh(inst)]

    display_ccy = currency.upper() if currency.upper() in {"USD", "EUR"} else "USD"
    scale = 1.0 if display_ccy == "USD" else (1.0 / fx_rate if fx_rate > 0 else 1.0)

    return {
        "as_of_date": today_str,
        "display_currency": display_ccy,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_as_of": fx_as_of,
        "totals": {
            "total_usd": round(total_usd, 2),
            "total_eur": round(total_eur, 2),
            "display_total": round(total_usd * scale, 2),
            "brokers_usd": round(brokers_usd, 2),
            "cash_usd": round(cash_usd, 2),
            "primary_residence_net_usd": round(primary_residence_net_usd, 2),
            "rental_real_estate_net_usd": round(rental_real_estate_net_usd, 2),
            "total_debt_usd": round(total_debt_usd, 2),
        },
        "tax_buckets_usd": {k: round(v, 2) for k, v in sorted(tax_bucket_breakdown.items())},
        "dedup_excluded_accounts": dedup_excluded_accounts,
        "stale_sources": stale_sources,
        "fx_warnings": sorted(fx_warnings),
        "fx_attribution_latest_period": fx_attribution,
        "history": history,
    }
