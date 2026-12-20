"""Multi-currency Net Worth aggregation, deduplication, and FX attribution engine.

Implements exact formulas specified in `design/04-financial-engines.md#1`.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from datetime import UTC, datetime
from typing import Any

from ..db.enums import (
    BROKER_ACCOUNT_TYPES as BROKER_ACCOUNT_TYPES,
)
from ..db.enums import (
    CASH_ACCOUNT_TYPES,
    CREDIT_CARD_TYPES,
    DEFAULT_TAX_BUCKET_BY_TYPE,
    STANDALONE_DEBT_TYPES,
    AccountGroup,
    classify_account_group,
    parse_account_type,
    parse_tax_bucket,
)
from ..db.enums import (
    INVESTABLE_ACCOUNT_TYPES as INVESTABLE_ACCOUNT_TYPES,
)
from ..db.enums import (
    RETIREMENT_ACCOUNT_TYPES as RETIREMENT_ACCOUNT_TYPES,
)
from ..db.repository import LedgerRepository
from ..util.currency import (
    DEFAULT_FX_USD_PER_CCY,
    SUPPORTED_DISPLAY_CURRENCIES,
    format_fx_pair,
    resolve_display_currency,
)
from ..util.numbers import round2 as _round2

BROKER_CONNECTOR_TYPES: frozenset[str] = frozenset(
    {"ibkr_flex", "ibkr_mcp", "schwab_api", "schwab_mcp", "robinhood_mcp"}
)
BANK_CONNECTOR_TYPES: frozenset[str] = frozenset({"enable_banking", "simplefin", "plaid", "teller"})
EXCLUDED_EMPTY_CONNECTOR_TYPES: frozenset[str] = frozenset({"market_data", "gdrive_folder", "sheets_bootstrap"})
REAL_ESTATE_PARSER_HINTS: frozenset[str] = frozenset(
    {"appfolio_pdf", "propertyware_pdf", "mortgage_pdf", "hoa_statement"}
)
RETIREMENT_PARSER_HINTS: frozenset[str] = frozenset(
    {"troweprice_csv", "guideline", "santander_pension_pdf"}
)
VALID_CURRENCIES = SUPPORTED_DISPLAY_CURRENCIES  # kept for callers/tests importing the old name
_RETIREMENT_NAME_HINT_RE = re.compile(
    r"\b(?:401\s*\(?k\)?|403\s*\(?b\)?|457\s*\(?b\)?|(?:roth|traditional|rollover|sep|simple|inherited|spousal)[\s_-]+ira|(?-i:IRA)|pension(?:es)?|plan\s+de\s+pensiones|t\.?\s*rowe\s*price|guideline|empower|tiaa)\b",
    re.IGNORECASE,
)
_BANK_NAME_HINT_RE = re.compile(
    r"\b(?:bank|banco|credit\s+union|checking|savings|card|amex|chase|ally|citi|bofa|"
    r"wells\s*fargo|bbva|santander|kutxabank|openbank|revolut|n26|caixa|sabadell|unicaja)\b",
    re.IGNORECASE,
)


def infer_empty_institution_kind(inst: dict[str, Any]) -> str | None:
    """Classify a 0-account configured institution as `'broker'`, `'retirement'`, `'bank'`, or `None` (excluded)."""
    inst_id = str(inst.get("id") or "")
    connector_type = str(inst.get("connector_type") or "").strip().lower()
    if inst_id == "market_data_global" or connector_type in EXCLUDED_EMPTY_CONNECTOR_TYPES:
        return None
    if connector_type == "browser_fallback":
        cfg = inst.get("config") or {}
        if isinstance(cfg, dict):
            hint = str(cfg.get("parser_hint") or "").strip().lower()
            if hint in REAL_ESTATE_PARSER_HINTS:
                return None
            if hint in RETIREMENT_PARSER_HINTS:
                return "retirement"
    if connector_type in BROKER_CONNECTOR_TYPES:
        return "broker"
    if connector_type in BANK_CONNECTOR_TYPES:
        return "bank"
    label = f"{inst_id} {inst.get('name') or ''}"
    if _RETIREMENT_NAME_HINT_RE.search(label):
        return "retirement"
    if _BANK_NAME_HINT_RE.search(label):
        return "bank"
    return "broker"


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


def _split_recorded_investments(
    row: dict[str, Any],
    values_by_account: Any,
    group_by_account: dict[str, AccountGroup],
) -> tuple[float, float, bool]:
    """Return `(brokers_usd, retirement_usd, split_verified)` for a stored snapshot using today's classification.

    Rows recorded before schema v8 hold both groups in `brokers_usd`, and a later reclassification leaves recorded rows
    on the old side of the split. The stored amounts are returned unchanged when the per-account values are missing,
    name an account that no longer exists, or do not add up to the row; `split_verified` is `False` only when the
    fallback leaves `brokers_usd > 0` and `retirement_usd == 0` so the UI can still show the combined-snapshot note.
    """
    brokers = float(row.get("brokers_usd") or 0.0)
    retirement = float(row.get("retirement_usd") or 0.0)
    fallback_verified = not (brokers > 0.0 and retirement == 0.0)
    if not isinstance(values_by_account, dict) or not values_by_account:
        return brokers, retirement, fallback_verified
    if any(str(aid) not in group_by_account for aid in values_by_account):
        return brokers, retirement, fallback_verified
    try:
        values = {str(aid): float(val) for aid, val in values_by_account.items()}
    except (TypeError, ValueError):
        return brokers, retirement, fallback_verified
    combined = brokers + retirement
    # Each stored value is rounded to the cent on its own.
    if not abs(sum(values.values()) - combined) <= 0.005 * len(values) + 0.011:
        return brokers, retirement, fallback_verified
    split_retirement = _round2(
        sum(val for aid, val in values.items() if group_by_account[aid] == AccountGroup.RETIREMENT)
    )
    return _round2(combined - split_retirement), split_retirement, True


def compute_net_worth_summary(
    repo: LedgerRepository,
    *,
    currency: str = "USD",
    start_date: str | None = None,
    end_date: str | None = None,
    persist_snapshot: bool = False,
) -> dict[str, Any]:
    """Compute current deduplicated Net Worth + historical snapshots + FX attribution."""
    display_ccy = resolve_display_currency(currency)
    fx_rates_usd, fx_as_of_by_ccy = repo.get_display_fx_rates()
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    display_fx_rate = fx_rates_usd.get(display_ccy, 1.0)
    display_fx_as_of = fx_as_of_by_ccy.get(display_ccy, fx_as_of)
    accounts = repo.list_accounts(active_only=True)
    holdings = repo.list_latest_holdings(primary_only=True)
    properties = repo.list_properties_with_mortgages()

    fx_warnings: set[str] = set()
    if display_ccy != "USD" and display_fx_as_of == "fallback":
        fx_warnings.add(
            f"No cached {display_ccy}/USD FX rates found; using fallback rate "
            f"({format_fx_pair(display_ccy, display_fx_rate)}) until GLOBAL market sync runs."
        )

    debt_account_types = CREDIT_CARD_TYPES | STANDALONE_DEBT_TYPES
    holdings_by_account: dict[str, float] = {}
    holdings_count_by_account: dict[str, int] = {}
    for h in holdings:
        if str(h.get("account_type") or "").strip().lower() in debt_account_types:
            continue
        h_usd = _holding_value_usd(repo, h, fx_warnings)
        aid = str(h["account_id"])
        holdings_by_account[aid] = holdings_by_account.get(aid, 0.0) + h_usd
        holdings_count_by_account[aid] = holdings_count_by_account.get(aid, 0) + 1

    brokers_usd = 0.0
    retirement_usd = 0.0
    cash_usd = 0.0
    credit_card_debt_usd = 0.0
    standalone_loan_debt_usd = 0.0
    dedup_excluded_accounts: list[str] = []
    tax_bucket_breakdown: dict[str, float] = {}
    broker_values_by_acct: dict[str, float] = {}
    inst_stats: dict[str, dict[str, Any]] = {}

    for acc in accounts:
        if not acc["include_in_net_worth"]:
            continue
        if not acc["is_dedup_primary"]:
            dedup_excluded_accounts.append((acc.get("display_name") or "").strip() or acc["name"])
            continue

        acct_type = str(acc["account_type"] or "").strip().lower()
        parsed_type = parse_account_type(acct_type, strict=False)
        parsed_bucket = parse_tax_bucket(
            acc.get("tax_bucket"),
            strict=False,
            default=DEFAULT_TAX_BUCKET_BY_TYPE[parsed_type],
        )
        acct_group = classify_account_group(parsed_type, tax_bucket=parsed_bucket)
        cash_bal_usd, warn = repo.convert_to_usd(float(acc["balance_local"]), acc["currency"])
        if warn:
            fx_warnings.add(warn)
        pos_val_usd = holdings_by_account.get(acc["id"], 0.0)
        acct_h_cnt = holdings_count_by_account.get(str(acc["id"]), 0)

        inst_id = str(acc["institution_id"])
        st = inst_stats.setdefault(
            inst_id,
            {
                "brokers_usd": 0.0,
                "retirement_usd": 0.0,
                "cash_usd": 0.0,
                "debt_usd": 0.0,
                "standalone_debt_usd": 0.0,
                "accounts_count": 0,
                "holdings_count": 0,
                "broker_accounts_count": 0,
                "broker_holdings_count": 0,
                "retirement_accounts_count": 0,
                "retirement_holdings_count": 0,
                "bank_accounts_count": 0,
                "debt_accounts_count": 0,
                "has_broker": False,
                "has_retirement": False,
                "has_bank": False,
            },
        )
        st["accounts_count"] += 1
        if acct_type not in debt_account_types:
            st["holdings_count"] += acct_h_cnt

        if acct_group == AccountGroup.BROKER:
            acct_total = pos_val_usd + cash_bal_usd
            brokers_usd += acct_total
            broker_values_by_acct[str(acc["id"])] = _round2(acct_total)
            bucket = parsed_bucket.value
            tax_bucket_breakdown[bucket] = tax_bucket_breakdown.get(bucket, 0.0) + acct_total
            st["brokers_usd"] += acct_total
            st["broker_accounts_count"] += 1
            st["broker_holdings_count"] += acct_h_cnt
            st["has_broker"] = True
        elif acct_group == AccountGroup.RETIREMENT:
            acct_total = pos_val_usd + cash_bal_usd
            retirement_usd += acct_total
            broker_values_by_acct[str(acc["id"])] = _round2(acct_total)
            bucket = parsed_bucket.value
            tax_bucket_breakdown[bucket] = tax_bucket_breakdown.get(bucket, 0.0) + acct_total
            st["retirement_usd"] += acct_total
            st["retirement_accounts_count"] += 1
            st["retirement_holdings_count"] += acct_h_cnt
            st["has_retirement"] = True
        elif acct_type in CASH_ACCOUNT_TYPES:
            acct_cash = cash_bal_usd + pos_val_usd
            cash_usd += acct_cash
            st["cash_usd"] += acct_cash
            st["bank_accounts_count"] += 1
            st["has_bank"] = True
        elif acct_type in CREDIT_CARD_TYPES:
            # Credit cards net against liquid cash (per design/04-financial-engines.md#1)
            debt = abs(cash_bal_usd)
            credit_card_debt_usd += debt
            cash_usd -= debt
            st["debt_usd"] += debt
            st["cash_usd"] -= debt
            st["debt_accounts_count"] += 1
            st["has_bank"] = True
        elif acct_type in STANDALONE_DEBT_TYPES:
            # Standalone loans/mortgages reduce total_usd & add to total_debt_usd without distorting liquid cash
            debt = abs(cash_bal_usd)
            standalone_loan_debt_usd += debt
            st["debt_usd"] += debt
            st["standalone_debt_usd"] += debt
            st["debt_accounts_count"] += 1
            st["has_bank"] = True

    primary_residence_value_usd = 0.0
    primary_residence_debt_usd = 0.0
    rental_value_usd = 0.0
    rental_debt_usd = 0.0

    today_str = datetime.now(UTC).strftime("%Y-%m-%d")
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
        + retirement_usd
        + cash_usd
        + primary_residence_net_usd
        + rental_real_estate_net_usd
        - standalone_loan_debt_usd
    )
    total_eur = total_usd / fx_rate if fx_rate > 0 else total_usd

    primary_nw_accounts_count = sum(
        1 for a in accounts if a["include_in_net_worth"] and a["is_dedup_primary"]
    )
    live_coverage = {
        "covered_accounts": primary_nw_accounts_count,
        "total_accounts": primary_nw_accounts_count,
        "covered_properties": len(properties),
        "total_properties": len(properties),
        "coverage_pct": 100.0,
        "broker_coverage_pct": 100.0,
        "missing_sources_count": 0,
        "broker_values_by_account_usd": broker_values_by_acct,
    }
    current_snapshot = {
        "as_of_date": today_str,
        "fx_usd_per_eur": round(fx_rate, 6),
        "brokers_usd": _round2(brokers_usd),
        "retirement_usd": _round2(retirement_usd),
        "cash_usd": _round2(cash_usd),
        "primary_residence_net_usd": _round2(primary_residence_net_usd),
        "rental_real_estate_net_usd": _round2(rental_real_estate_net_usd),
        "total_debt_usd": _round2(total_debt_usd),
        "total_usd": _round2(total_usd),
        "total_eur": _round2(total_eur),
        "source": "computed",
        "coverage_json": json.dumps(live_coverage, separators=(",", ":")),
    }
    if persist_snapshot and (accounts or properties):
        repo.upsert_net_worth_snapshot(current_snapshot)

    raw_history = repo.list_net_worth_snapshots(start_date=start_date, end_date=end_date)
    in_date_window = (not start_date or today_str >= start_date) and (not end_date or today_str <= end_date)
    if (accounts or properties) and in_date_window and (not raw_history or raw_history[-1]["as_of_date"] < today_str):
        raw_history = [*raw_history, current_snapshot]

    # Project compact coverage metadata onto history rows (omitting per-account maps from UI/LLM payload)
    disp_fx_rows = repo.list_fx_rates_to_usd(display_ccy) if display_ccy not in {"USD", "EUR"} else []
    disp_fx_dates = [str(r["as_of_date"]) for r in disp_fx_rows]
    disp_fx_vals = [float(r["rate"]) for r in disp_fx_rows]

    def _hist_display_fx(snap_row: dict[str, Any]) -> float:
        if display_ccy == "USD":
            return 1.0
        if display_ccy == "EUR":
            s_fx = float(snap_row.get("fx_usd_per_eur") or 0.0)
            return s_fx if s_fx > 0.0 else (fx_rate if fx_rate > 0.0 else DEFAULT_FX_USD_PER_CCY["EUR"])
        if disp_fx_dates:
            idx = bisect_right(disp_fx_dates, str(snap_row.get("as_of_date") or "")[:10]) - 1
            if idx >= 0 and disp_fx_vals[idx] > 0.0:
                return disp_fx_vals[idx]
            if disp_fx_vals[0] > 0.0:
                return disp_fx_vals[0]
        return display_fx_rate if display_fx_rate > 0.0 else DEFAULT_FX_USD_PER_CCY.get(display_ccy, 1.0)

    history: list[dict[str, Any]] = []
    group_by_account = {
        str(acc["id"]): classify_account_group(acc.get("account_type"), tax_bucket=acc.get("tax_bucket"))
        for acc in repo.list_accounts(active_only=False)
    }
    reconstructed_count = 0
    for row in raw_history:
        item = {k: v for k, v in row.items() if k != "coverage_json"}
        raw_cov = row.get("coverage_json")
        if isinstance(raw_cov, str) and raw_cov.strip():
            try:
                parsed_cov = json.loads(raw_cov)
                if isinstance(parsed_cov, dict):
                    cov_out = {k: v for k, v in parsed_cov.items() if k != "broker_values_by_account_usd"}
                    brokers_split, retirement_split, split_verified = _split_recorded_investments(
                        row, parsed_cov.get("broker_values_by_account_usd"), group_by_account
                    )
                    if not split_verified:
                        cov_out["investments_split_unverified"] = True
                    item["coverage"] = cov_out
                    item["brokers_usd"] = brokers_split
                    item["retirement_usd"] = retirement_split
            except json.JSONDecodeError:
                pass
        item["fx_usd_per_display"] = round(_hist_display_fx(row), 8)
        if str(item.get("source") or "") == "reconstructed":
            reconstructed_count += 1
        history.append(item)

    earliest_cov_pct: float | None = None
    if history and isinstance(history[0].get("coverage"), dict):
        earliest_cov_pct = float(history[0]["coverage"].get("coverage_pct", 100.0))
    history_coverage = {
        "has_reconstructed": reconstructed_count > 0,
        "reconstructed_count": reconstructed_count,
        "earliest_date": history[0]["as_of_date"] if history else None,
        "latest_date": history[-1]["as_of_date"] if history else None,
        "earliest_coverage_pct": earliest_cov_pct,
    }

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

    all_institutions = repo.list_institutions(enabled_only=False)
    inst_by_id = {str(inst["id"]): inst for inst in all_institutions}
    enabled_institutions = [inst for inst in all_institutions if inst["enabled"]]
    stale_sources = [inst["name"] for inst in enabled_institutions if not repo.is_institution_fresh(inst)]

    institution_summary: list[dict[str, Any]] = []
    for inst_id, st in inst_stats.items():
        inst = inst_by_id.get(inst_id)
        active_groups = int(bool(st["has_broker"])) + int(bool(st["has_retirement"])) + int(bool(st["has_bank"]))
        if active_groups > 1:
            kind = "mixed"
        elif st["has_broker"]:
            kind = "broker"
        elif st["has_retirement"]:
            kind = "retirement"
        else:
            kind = "bank"
        inst_total_usd = st["brokers_usd"] + st["retirement_usd"] + st["cash_usd"] - st["standalone_debt_usd"]
        institution_summary.append(
            {
                "institution_id": inst_id,
                "name": str(inst["name"]) if inst else inst_id,
                "country_group": str(inst.get("country_group") or "GLOBAL") if inst else "GLOBAL",
                "kind": kind,
                "has_broker": bool(st["has_broker"]),
                "has_retirement": bool(st["has_retirement"]),
                "has_bank": bool(st["has_bank"]),
                "brokers_usd": _round2(st["brokers_usd"]),
                "retirement_usd": _round2(st["retirement_usd"]),
                "cash_usd": _round2(st["cash_usd"]),
                "debt_usd": _round2(st["debt_usd"]),
                "total_usd": _round2(inst_total_usd),
                "accounts_count": int(st["accounts_count"]),
                "holdings_count": int(st["holdings_count"]),
                "broker_accounts_count": int(st["broker_accounts_count"]),
                "broker_holdings_count": int(st["broker_holdings_count"]),
                "retirement_accounts_count": int(st["retirement_accounts_count"]),
                "retirement_holdings_count": int(st["retirement_holdings_count"]),
                "bank_accounts_count": int(st["bank_accounts_count"]),
                "debt_accounts_count": int(st["debt_accounts_count"]),
                "is_fresh_24h": repo.is_institution_fresh(inst) if inst else False,
                "last_synced_at": inst.get("last_synced_at") if inst else None,
            }
        )

    for inst in enabled_institutions:
        inst_id = str(inst["id"])
        if inst_id in inst_stats:
            continue
        empty_kind = infer_empty_institution_kind(inst)
        if empty_kind is None:
            continue
        institution_summary.append(
            {
                "institution_id": inst_id,
                "name": str(inst["name"]),
                "country_group": str(inst.get("country_group") or "GLOBAL"),
                "kind": empty_kind,
                "has_broker": empty_kind == "broker",
                "has_retirement": empty_kind == "retirement",
                "has_bank": empty_kind == "bank",
                "brokers_usd": 0.0,
                "retirement_usd": 0.0,
                "cash_usd": 0.0,
                "debt_usd": 0.0,
                "total_usd": 0.0,
                "accounts_count": 0,
                "holdings_count": 0,
                "broker_accounts_count": 0,
                "broker_holdings_count": 0,
                "retirement_accounts_count": 0,
                "retirement_holdings_count": 0,
                "bank_accounts_count": 0,
                "debt_accounts_count": 0,
                "is_fresh_24h": repo.is_institution_fresh(inst),
                "last_synced_at": inst.get("last_synced_at"),
            }
        )

    institution_summary.sort(
        key=lambda row: (0 if row["accounts_count"] > 0 else 1, -float(row["total_usd"]), str(row["name"]).lower())
    )

    scale = 1.0 if display_ccy == "USD" else (1.0 / display_fx_rate if display_fx_rate > 0 else 1.0)

    fx_attribution_display = None
    if len(history) >= 2 and display_ccy != "USD":
        prev_h = history[-2]
        curr_h = history[-1]
        prev_d_fx = float(prev_h.get("fx_usd_per_display") or 0.0)
        curr_d_fx = float(curr_h.get("fx_usd_per_display") or 0.0)
        if prev_d_fx > 0 and curr_d_fx > 0:
            raw_attr = compute_fx_attribution(
                start_usd=float(prev_h["total_usd"]),
                start_fx=prev_d_fx,
                end_usd=float(curr_h["total_usd"]),
                end_fx=curr_d_fx,
            )
            fx_attribution_display = {
                "currency": display_ccy,
                "from_date": prev_h["as_of_date"],
                "to_date": curr_h["as_of_date"],
                "start_value": raw_attr["start_eur"],
                "end_value": raw_attr["end_eur"],
                "delta_total_usd": raw_attr["delta_total_usd"],
                "delta_total": raw_attr["delta_total_eur"],
                "delta_organic": raw_attr["delta_organic_eur"],
                "delta_fx": raw_attr["delta_fx_eur"],
            }

    return {
        "as_of_date": today_str,
        "display_currency": display_ccy,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": fx_as_of if display_ccy == "USD" else fx_as_of_by_ccy.get(display_ccy, fx_as_of),
        "totals": {
            "total_usd": _round2(total_usd),
            "total_eur": _round2(total_eur),
            "display_total": _round2(total_usd * scale),
            "brokers_usd": _round2(brokers_usd),
            "retirement_usd": _round2(retirement_usd),
            "investable_usd": _round2(brokers_usd + retirement_usd),
            "cash_usd": _round2(cash_usd),
            "primary_residence_net_usd": _round2(primary_residence_net_usd),
            "rental_real_estate_net_usd": _round2(rental_real_estate_net_usd),
            "total_debt_usd": _round2(total_debt_usd),
        },
        "tax_buckets_usd": {k: _round2(v) for k, v in sorted(tax_bucket_breakdown.items())},
        "dedup_excluded_accounts": dedup_excluded_accounts,
        "stale_sources": stale_sources,
        "fx_warnings": sorted(fx_warnings),
        "fx_attribution_latest_period": fx_attribution,
        "fx_attribution_display": fx_attribution_display,
        "institution_summary": institution_summary,
        "history_coverage": history_coverage,
        "history": history,
    }
