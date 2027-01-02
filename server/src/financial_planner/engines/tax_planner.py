"""Deterministic Tax Planning & Tax-Loss Harvesting (TLH) engine.

Implements exact rules specified in `design/04-financial-engines.md#4`:
- Open taxable lot TLH scanner with dynamic multi-currency pricing
- US IRS §1091 cross-account wash-sale check (±30 days across ALL active primary accounts,
  including IRA/Roth permanent disallowance risk under Rev. Rul. 2008-5)
- Spain 2-month anti-application rule (Regla antiaplicación, Art. 33.5.f LIRPF: exact ±2 calendar
  months for `ES`/`US_ES`, safe clearance `add_months(tx_date, 2) + 1 day`)
- Non-substantially-identical swap-pair ETF recommendations from `profile.swap_pairs`
- YTD realized ST/LT gains, dividend/interest/tax summary & ingested 1099/1098 forms
- Tax-gain harvesting candidate ranking (lowest gain ratio first)
- Multi-year Traditional-to-Roth conversion ladder prior to RMD start age
- Asset location efficiency audit
- Cross-border tax watchpoints (US FBAR $10k, US PFIC Form 8621, Spain Modelo 720 €50k)

Strictly read-only: never places, drafts, or executes trades or conversions.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from ..connectors.market_data import (
    PRESERVE_PREFIXES,
    PRESERVED_YAHOO_EXCHANGE_SUFFIXES,
    normalize_ticker_for_yahoo,
)
from ..db.repository import LedgerRepository
from ..profile import UserProfile
from ..util.currency import DEFAULT_FX_USD_PER_EUR
from ..util.dates import add_months as _add_months
from ..util.dates import parse_iso_date_lenient as _parse_iso_date
from ..util.numbers import validate_finite as _validate_finite_number
from ._valuation import holding_value_usd as _holding_value_usd
from ..util.numbers import validate_int_range as _validate_int_range

VALID_TAX_RESIDENCY_PACKS = {"US", "ES", "US_ES", "EU_GENERIC"}
IRA_PERMANENT_DISALLOWANCE_BUCKETS = {"tax_deferred", "tax_free"}
TAXABLE_INCOME_BUCKETS = {"taxable", "cash"}
FOREIGN_FUND_SUFFIXES = (".MC", ".DE", ".AS", ".PA", ".L", ".MI", ".SW", ".TO", ".IR")
_WASH_SALE_EXCHANGE_SUFFIXES = PRESERVED_YAHOO_EXCHANGE_SUFFIXES
_US_EXCHANGE_PREFIXES: frozenset[str] = frozenset({"NYSE", "NASDAQ", "AMEX", "ARCA", "BATS", "NYSEARCA", "OTC", "OPRA"})

TAX_INEFFICIENT_TICKERS = {
    "VNQ", "VNQI", "SCHH", "IYR", "XLRE", "RWR",
    "BND", "AGG", "SCHZ", "VBTLX", "AGGH", "TLT", "IEF", "SHY", "LQD", "HYG", "VCIT", "VCSH", "TIP",
}
HIGH_GROWTH_TICKERS = {"SCHG", "QQQ", "QQQM", "VUG", "VONG", "MGK", "SPYG", "IWF"}
BROAD_EQUITY_TICKERS = {
    "VOO", "VTI", "SPY", "IVV", "ITOT", "SCHB", "VT", "VFIAX",
    "VEA", "VXUS", "IXUS", "IEFA", "VGK", "IEUR", "EZU", "VWO", "SPEM", "VTMGX",
}

READ_ONLY_NOTICE = (
    "Read-only tax-loss harvesting analysis. No trades, swaps, or conversions have been placed or drafted."
)
ADVISORY_DISCLAIMER = (
    "Informational planning estimate only — not licensed tax, legal, or investment advice. "
    "Consult a qualified CPA or cross-border tax advisor before executing tax-loss harvests, "
    "Roth conversions, or international filings (FBAR, Form 8621/PFIC, Modelo 720)."
)


def _normalize_tax_pack(tax_residency_pack: str | None, profile: UserProfile) -> str:
    pack = (tax_residency_pack or profile.tax_residency_pack).strip().upper()
    if pack not in VALID_TAX_RESIDENCY_PACKS:
        raise ValueError(
            f"Unsupported tax_residency_pack '{pack}'. Expected one of {sorted(VALID_TAX_RESIDENCY_PACKS)}."
        )
    return pack


def _build_latest_ticker_prices_usd(
    fx_conv: Any,
    holdings: list[dict[str, Any]],
) -> tuple[dict[str, float], list[str]]:
    """Derive latest USD unit price per normalized ticker from deduplicated holdings."""
    prices_with_date: dict[str, tuple[str, float]] = {}
    warnings: list[str] = []
    seen_warnings: set[str] = set()

    for h in holdings:
        norm = str(h.get("normalized_ticker") or "").strip().upper()
        if not norm:
            continue
        as_of = str(h.get("as_of_date") or "")
        ccy = str(h.get("currency") or "USD").upper()
        price_local = float(h.get("market_price_local") or 0.0)
        qty = float(h.get("quantity") or 0.0)
        mv_local = float(h.get("market_value_local") or 0.0)
        mv_usd_cached = float(h.get("market_value_usd") or 0.0)

        price_usd = 0.0
        warn: str | None = None
        if price_local > 0.0:
            price_usd, warn = fx_conv.convert_to_usd(price_local, ccy)
        elif qty > 0.0 and mv_local > 0.0:
            mv_usd, warn = fx_conv.convert_to_usd(mv_local, ccy)
            price_usd = mv_usd / qty
        elif qty > 0.0 and mv_usd_cached > 0.0:
            price_usd = mv_usd_cached / qty

        if warn and warn not in seen_warnings:
            seen_warnings.add(warn)
            warnings.append(warn)

        if price_usd <= 0.0:
            continue

        prev = prices_with_date.get(norm)
        if prev is None or as_of > prev[0]:
            prices_with_date[norm] = (as_of, price_usd)

    return {k: v[1] for k, v in prices_with_date.items()}, warnings


def _wash_sale_bare_bases(raw: str) -> list[str]:
    """Return bare base ticker candidates for wash-sale matching (excluding synthetic PRESERVE_PREFIXES).

    Handles colon-prefixed symbols that also carry a Yahoo dot suffix (e.g. `LON:VUSA.L`, `AMS:VUSA.AS`,
    `LSE:VUSA.L`) by stripping the colon prefix first and then any `_WASH_SALE_EXCHANGE_SUFFIXES` suffix
    from the post-colon symbol rather than emitting bogus `LON:VUSA` or `VUSA-L` variants.
    """
    if not raw or raw.startswith(PRESERVE_PREFIXES):
        return []
    bases: list[str] = []
    symbol = raw
    if ":" in raw:
        prefix, post = raw.split(":", 1)
        post_clean = post.strip()
        if not post_clean:
            return []
        if any(post_clean.endswith(suf) for suf in _WASH_SALE_EXCHANGE_SUFFIXES):
            stripped = post_clean.rsplit(".", 1)[0].strip()
            if len(stripped) >= 3:
                bases.append(stripped)
            elif prefix.strip() in _US_EXCHANGE_PREFIXES and stripped:
                bases.append(stripped)
            return bases
        if prefix.strip() in _US_EXCHANGE_PREFIXES or len(post_clean) >= 3:
            bases.append(post_clean)
        return bases
    if any(symbol.endswith(suf) for suf in _WASH_SALE_EXCHANGE_SUFFIXES):
        stripped = symbol.rsplit(".", 1)[0].strip()
        if len(stripped) >= 3:
            bases.append(stripped)
    return bases


def _ticker_patterns(ticker: str) -> list[re.Pattern[str]]:
    """Build boundary regexes matching `ticker` (and its bare base symbol for exchange-qualified tickers).

    For short 1–2 char tickers (e.g. `A`, `ON`, `IT`, `V`), matching is case-sensitive uppercase so
    lowercase English words in transaction descriptions do not cause false positives.
    """
    raw = ticker.strip().upper()
    candidates: list[str] = [raw]
    for base in _wash_sale_bare_bases(raw):
        if base not in candidates:
            candidates.append(base)

    patterns: list[re.Pattern[str]] = []
    for sym in candidates:
        flags = 0 if len(sym) <= 2 else re.IGNORECASE
        patterns.append(re.compile(rf"(?<![A-Za-z0-9_]){re.escape(sym)}(?![A-Za-z0-9_])", flags))
    return patterns


def _canonical_ticker_set(ticker: str) -> frozenset[str]:
    """Return canonical uppercase ticker variants including bare base symbols for wash-sale checks.

    Uses `normalize_ticker_for_yahoo` so exchange aliases (e.g. `ETR:DBK` and `DBK.DE`) match,
    and also adds the bare base symbol when `len(base) >= 3` for exchange-qualified tickers
    (`_WASH_SALE_EXCHANGE_SUFFIXES` or colon-prefixed exchanges, excluding `PRESERVE_PREFIXES`)
    so cross-exchange buys like `VUSA.L` vs `VUSA`, `VUSA.AS`, `LON:VUSA.L`, or `AMS:VUSA.AS`
    are caught while short tickers like `BP.L` vs `BP` stay separate.
    """
    raw = ticker.strip().upper()
    variants: set[str] = set()
    if raw:
        variants.add(raw)
        y = normalize_ticker_for_yahoo(raw).strip().upper()
        if y:
            variants.add(y)
        variants.update(_wash_sale_bare_bases(raw))
        if ":" not in raw and ":" not in y:
            variants.update(_wash_sale_bare_bases(y))
    return frozenset(variants)


def _is_wash_sale_acquisition_tx(
    tx: dict[str, Any],
    patterns: list[re.Pattern[str]],
    *,
    target_tickers: frozenset[str] | None = None,
) -> bool:
    """Return True if a transaction is a buy or DRIP dividend matching the target lot ticker.

    When `transactions.normalized_ticker` is populated, match strictly against canonical ticker
    variants so descriptions mentioning another symbol (e.g. "Swap from VOO" on a VTI buy) never
    false-positive and generic descriptions lacking the ticker never false-negative. Plain cash
    dividends (`tx_type == 'dividend'`, positive amount, no DRIP/reinvest keyword) do NOT acquire
    replacement shares and therefore do NOT trigger wash sales.
    """
    tx_type = str(tx.get("tx_type") or "").strip().lower()
    if tx_type not in {"buy", "dividend"}:
        return False

    merchant = str(tx.get("merchant") or "")
    description = str(tx.get("description") or "")
    haystack = f"{merchant} {description}".strip()

    raw_norm = str(tx.get("normalized_ticker") or "").strip().upper()
    if raw_norm and target_tickers:
        tx_variants = _canonical_ticker_set(raw_norm)
        if not (tx_variants & target_tickers):
            return False
    else:
        if not haystack or not any(p.search(haystack) for p in patterns):
            return False

    if tx_type == "buy":
        return True

    # tx_type == "dividend": only treat as DRIP acquisition when explicitly reinvested or cash outflow
    haystack_lower = haystack.lower()
    amount_local = float(tx.get("amount_local") or 0.0)
    return ("drip" in haystack_lower) or ("reinvest" in haystack_lower) or (amount_local < 0.0)


def _format_tx_description(tx: dict[str, Any]) -> str:
    merchant = str(tx.get("merchant") or "").strip()
    description = str(tx.get("description") or "").strip()
    if merchant and description:
        if merchant.lower() in description.lower():
            return description
        if description.lower() in merchant.lower():
            return merchant
        return f"{merchant}: {description}"
    return description or merchant or str(tx.get("tx_type") or "transaction")


def _lookup_swap_candidates(profile: UserProfile, ticker: str) -> list[str]:
    swap_map = {k.strip().upper(): list(v) for k, v in profile.swap_pairs.items()}
    upper = ticker.strip().upper()
    if upper in swap_map:
        return swap_map[upper]
    if ":" in upper:
        short = upper.split(":", 1)[1]
        if short in swap_map:
            return swap_map[short]
    return []


def analyze_tax_loss_harvesting(
    repo: LedgerRepository,
    profile: UserProfile,
    *,
    min_loss_usd: float = 500.0,
    min_loss_pct: float = 5.0,
    tax_residency_pack: str | None = None,
    as_of_date: str | None = None,
    marginal_tax_rate_pct: float | None = None,
    ltcg_tax_rate_pct: float | None = None,
) -> dict[str, Any]:
    """Scan open taxable tax lots for tax-loss harvesting opportunities with cross-account wash-sale checks."""
    pack = _normalize_tax_pack(tax_residency_pack, profile)
    min_loss_usd_val = _validate_finite_number("min_loss_usd", min_loss_usd, min_val=0.0)
    min_loss_pct_val = _validate_finite_number("min_loss_pct", min_loss_pct, min_val=0.0, max_val=100.0)
    eff_marginal = 24.0 if marginal_tax_rate_pct is None else marginal_tax_rate_pct
    eff_ltcg = (
        round(profile.planning_assumptions.capital_gains_tax_rate * 100.0, 4)
        if ltcg_tax_rate_pct is None
        else ltcg_tax_rate_pct
    )
    marginal_rate_pct = _validate_finite_number("marginal_tax_rate_pct", eff_marginal, min_val=0.0, max_val=100.0)
    ltcg_rate_pct = _validate_finite_number("ltcg_tax_rate_pct", eff_ltcg, min_val=0.0, max_val=100.0)

    as_of = _parse_iso_date(as_of_date) if as_of_date is not None else date.today()
    if as_of is None:
        raise ValueError(f"Invalid as_of_date '{as_of_date}'. Expected YYYY-MM-DD.")
    as_of_str = as_of.isoformat()

    apply_us_wash_sale = pack in {"US", "US_ES"}
    apply_es_antiaplicacion = pack in {"ES", "US_ES"}
    es_window_start = _add_months(as_of, -2)
    es_window_end = _add_months(as_of, 2)

    fx_conv = repo.make_fx_converter()
    fx_rates_usd, _ = fx_conv.get_display_fx_rates()
    fx_rate, _ = fx_conv.get_latest_fx_rate("EUR", "USD")
    holdings = repo.list_latest_holdings(primary_only=True)
    ticker_prices_usd, warnings = _build_latest_ticker_prices_usd(fx_conv, holdings)

    open_lots = repo.list_open_tax_lots(primary_only=True)
    taxable_lots = [
        lot for lot in open_lots
        if str(lot.get("tax_bucket") or "").lower() == "taxable" and float(lot.get("quantity") or 0.0) > 0.0
    ]

    # Pre-fetch candidate acquisition transactions across ALL active primary accounts
    # (includes taxable, traditional_ira, roth_ira, 401k, eu_pension; excludes is_dedup_primary=0 shadows)
    active_accounts = {a["id"]: a for a in repo.list_accounts(active_only=True) if a["is_dedup_primary"]}
    prefetch_days = 63 if apply_es_antiaplicacion else (30 if apply_us_wash_sale else 0)
    candidate_txs: list[dict[str, Any]] = []
    if prefetch_days > 0:
        raw_txs = repo.list_transactions(
            start_date=(as_of - timedelta(days=prefetch_days)).isoformat(),
            end_date=(as_of + timedelta(days=prefetch_days)).isoformat(),
            tx_types=["buy", "dividend"],
        )
        candidate_txs = [tx for tx in raw_txs if tx.get("account_id") in active_accounts]

    ticker_pattern_cache: dict[str, list[re.Pattern[str]]] = {}
    ticker_variant_cache: dict[str, frozenset[str]] = {}
    opportunities: list[dict[str, Any]] = []

    for lot in taxable_lots:
        lot_id = int(lot["id"])
        ticker = str(lot["normalized_ticker"]).strip()
        ticker_upper = ticker.upper()

        price_usd = ticker_prices_usd.get(ticker_upper)
        if price_usd is None or price_usd <= 0.0:
            warnings.append(f"Skipped tax lot #{lot_id} ({ticker}): no latest holding price available.")
            continue

        acq_date = _parse_iso_date(lot.get("acquired_date"))
        if acq_date is None:
            warnings.append(f"Skipped tax lot #{lot_id} ({ticker}): invalid acquired_date '{lot.get('acquired_date')}'.")
            continue

        qty = float(lot["quantity"])
        cost_basis_usd = float(lot["cost_basis_usd"])
        market_value_usd = qty * price_usd
        unrealized_gain_usd = market_value_usd - cost_basis_usd
        unrealized_gain_pct = (unrealized_gain_usd / cost_basis_usd * 100.0) if cost_basis_usd > 0.0 else 0.0

        # Only consider true unrealized losses crossing either USD or % threshold
        if unrealized_gain_usd >= 0.0:
            continue
        if not (unrealized_gain_usd <= -min_loss_usd_val or unrealized_gain_pct <= -min_loss_pct_val):
            continue

        holding_days = max(0, (as_of - acq_date).days)
        holding_period = "long_term" if holding_days > 365 else "short_term"

        patterns = ticker_pattern_cache.setdefault(ticker_upper, _ticker_patterns(ticker))
        target_variants = ticker_variant_cache.setdefault(ticker_upper, _canonical_ticker_set(ticker))

        wash_sale_risk = False
        regla_antiaplicacion_risk = False
        ira_permanent_risk = False
        latest_us_conflict_date: date | None = None
        latest_es_conflict_date: date | None = None
        conflicting_transactions: list[dict[str, Any]] = []

        for tx in candidate_txs:
            if not _is_wash_sale_acquisition_tx(tx, patterns, target_tickers=target_variants):
                continue
            tx_date = _parse_iso_date(tx.get("booking_date"))
            if tx_date is None:
                continue
            delta_days = abs((as_of - tx_date).days)

            hits_us = apply_us_wash_sale and delta_days <= 30
            hits_es = apply_es_antiaplicacion and (es_window_start <= tx_date <= es_window_end)
            if not (hits_us or hits_es):
                continue

            acc = active_accounts[tx["account_id"]]
            acc_bucket = str(acc.get("tax_bucket") or "taxable")

            if hits_us:
                wash_sale_risk = True
                if latest_us_conflict_date is None or tx_date > latest_us_conflict_date:
                    latest_us_conflict_date = tx_date
                if acc_bucket in IRA_PERMANENT_DISALLOWANCE_BUCKETS:
                    ira_permanent_risk = True

            if hits_es:
                regla_antiaplicacion_risk = True
                if latest_es_conflict_date is None or tx_date > latest_es_conflict_date:
                    latest_es_conflict_date = tx_date

            us_tx_safe = tx_date + timedelta(days=31)
            es_tx_safe = _add_months(tx_date, 2) + timedelta(days=1)

            if hits_us and hits_es:
                rule_code = "US_IRS_1091_30D+ES_ANTI_APLICACION_60D"
                tx_safe_after = max(us_tx_safe, es_tx_safe).isoformat()
            elif hits_us:
                rule_code = "US_IRS_1091_30D"
                tx_safe_after = us_tx_safe.isoformat()
            else:
                rule_code = "ES_ANTI_APLICACION_60D"
                tx_safe_after = es_tx_safe.isoformat()

            conflicting_transactions.append(
                {
                    "tx_id": int(tx["id"]),
                    "account_id": str(tx["account_id"]),
                    "account_name": (str(acc.get("display_name") or "").strip() or str(acc["name"])),
                    "account_bucket": acc_bucket,
                    "booking_date": tx_date.isoformat(),
                    "tx_type": str(tx.get("tx_type") or ""),
                    "description": _format_tx_description(tx),
                    "rule": rule_code,
                    "safe_after_date": tx_safe_after,
                }
            )

        safe_after_dt: date | None = None
        if latest_us_conflict_date is not None:
            safe_after_dt = latest_us_conflict_date + timedelta(days=31)
        if latest_es_conflict_date is not None:
            es_safe = _add_months(latest_es_conflict_date, 2) + timedelta(days=1)
            safe_after_dt = es_safe if safe_after_dt is None else max(safe_after_dt, es_safe)
        safe_after_date = safe_after_dt.isoformat() if safe_after_dt is not None else None

        # Determine primary conflicting account bucket (prioritizing US IRA/Roth permanent disallowance risk)
        primary_conflict_bucket: str | None = None
        if conflicting_transactions:
            ira_conflicts = [
                c for c in conflicting_transactions
                if c["account_bucket"] in IRA_PERMANENT_DISALLOWANCE_BUCKETS and "US_IRS_1091" in c["rule"]
            ]
            if ira_conflicts:
                ira_conflicts.sort(key=lambda c: c["booking_date"], reverse=True)
                primary_conflict_bucket = ira_conflicts[0]["account_bucket"]
            else:
                sorted_conflicts = sorted(conflicting_transactions, key=lambda c: c["booking_date"], reverse=True)
                primary_conflict_bucket = sorted_conflicts[0]["account_bucket"]

        if wash_sale_risk:
            status = "wash_sale_blocked"
        elif regla_antiaplicacion_risk:
            status = "es_antiaplicacion_blocked"
        else:
            status = "ready"

        swap_candidates = _lookup_swap_candidates(profile, ticker)
        tax_rate_pct = ltcg_rate_pct if holding_period == "long_term" else marginal_rate_pct
        estimated_tax_savings_usd = round(abs(unrealized_gain_usd) * (tax_rate_pct / 100.0), 2)

        note_parts: list[str] = []
        if wash_sale_risk:
            if ira_permanent_risk:
                note_parts.append(
                    "US IRS §1091 wash-sale conflict in IRA/Roth account (Rev. Rul. 2008-5: permanent loss disallowance risk "
                    "with no cost-basis adjustment). Disable DRIP and wait until clearance date."
                )
            else:
                note_parts.append(
                    "US IRS §1091 30-day wash-sale conflict detected across active accounts. Wait until clearance date."
                )
        if regla_antiaplicacion_risk:
            note_parts.append(
                "Spain 2-month anti-application rule (Regla antiaplicación, Art. 33.5.f LIRPF) conflict within ±2 calendar months."
            )
        if not note_parts:
            if swap_candidates:
                note_parts.append(
                    f"Ready for manual tax-loss harvest (no recent buys/DRIPs found). "
                    f"Non-substantially-identical swap candidates: {', '.join(swap_candidates)}."
                )
            else:
                note_parts.append(
                    "Ready for manual tax-loss harvest (no recent buys/DRIPs found). "
                    "Verify a non-substantially-identical replacement before trading manually."
                )

        opportunities.append(
            {
                "lot_id": lot_id,
                "account_id": str(lot["account_id"]),
                "account_name": str(lot["account_name"]),
                "ticker": ticker,
                "acquired_date": acq_date.isoformat(),
                "holding_period": holding_period,
                "holding_days": holding_days,
                "quantity": round(qty, 6),
                "cost_basis_usd": round(cost_basis_usd, 2),
                "market_value_usd": round(market_value_usd, 2),
                "unrealized_gain_usd": round(unrealized_gain_usd, 2),
                "unrealized_gain_pct": round(unrealized_gain_pct, 2),
                "wash_sale_risk": wash_sale_risk,
                "regla_antiaplicacion_risk": regla_antiaplicacion_risk,
                "conflicting_account_bucket": primary_conflict_bucket,
                "conflicting_transactions": conflicting_transactions,
                "safe_after_date": safe_after_date,
                "status": status,
                "swap_candidates": swap_candidates,
                "estimated_tax_savings_usd": estimated_tax_savings_usd,
                "note": " ".join(note_parts),
            }
        )

    # Sort clean opportunities first, largest loss first within each status tier
    status_order = {"ready": 0, "es_antiaplicacion_blocked": 1, "wash_sale_blocked": 2}
    opportunities.sort(key=lambda o: (status_order.get(o["status"], 9), o["unrealized_gain_usd"], o["lot_id"]))

    # Surface taxable holdings with position-level unrealized losses that lack lot-level tax_lots rows
    lot_acct_tickers = {
        (str(lot["account_id"]), str(lot["normalized_ticker"]).strip().upper())
        for lot in taxable_lots
    }
    for h in holdings:
        acc_id = str(h.get("account_id") or "")
        h_acc = active_accounts.get(acc_id)
        if h_acc is None or str(h_acc.get("tax_bucket") or "").lower() != "taxable":
            continue
        norm = str(h.get("normalized_ticker") or "").strip().upper()
        if not norm or (acc_id, norm) in lot_acct_tickers:
            continue
        cb_local = float(h.get("cost_basis_local") or 0.0)
        if cb_local <= 0.0:
            continue
        ccy = str(h.get("currency") or "USD").upper()
        cb_usd, _ = fx_conv.convert_to_usd(cb_local, ccy)
        mv_usd, _ = _holding_value_usd(fx_conv, h)
        if cb_usd <= 0.0 or mv_usd <= 0.0:
            continue
        gain_usd = mv_usd - cb_usd
        gain_pct = (gain_usd / cb_usd) * 100.0
        if gain_usd < 0.0 and (gain_usd <= -min_loss_usd_val or gain_pct <= -min_loss_pct_val):
            acct_label = (str(h_acc.get("display_name") or "").strip() or str(h_acc["name"]))
            warnings.append(
                f"Position-level unrealized loss without tax lots: {norm} in {acct_label} "
                f"(est. -${abs(gain_usd):,.2f}, {gain_pct:.2f}%). Import lot-level statements or enable "
                "broker LOT detail to evaluate wash-sale clearance."
            )

    clean_opps = [o for o in opportunities if o["status"] == "ready"]
    blocked_opps = [o for o in opportunities if o["status"] != "ready"]

    return {
        "as_of_date": as_of_str,
        "tax_residency_pack": pack,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "min_loss_usd": round(min_loss_usd_val, 2),
        "min_loss_pct": round(min_loss_pct_val, 2),
        "read_only_notice": READ_ONLY_NOTICE,
        "summary": {
            "total_taxable_lots": len(taxable_lots),
            "harvestable_lots_count": len(opportunities),
            "clean_harvestable_count": len(clean_opps),
            "wash_sale_blocked_count": len(blocked_opps),
            "total_harvestable_loss_usd": round(sum(abs(o["unrealized_gain_usd"]) for o in opportunities), 2),
            "clean_harvestable_loss_usd": round(sum(abs(o["unrealized_gain_usd"]) for o in clean_opps), 2),
            "estimated_tax_savings_usd": round(sum(o["estimated_tax_savings_usd"] for o in clean_opps), 2),
        },
        "opportunities": opportunities,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }


def _collect_ingested_tax_forms(repo: LedgerRepository) -> list[dict[str, Any]]:
    """Collect parsed 1099 / 1098 tax document summaries from `ingested_documents`."""
    docs = repo.list_ingested_documents(limit=200, status="parsed")
    forms: list[dict[str, Any]] = []
    for doc in docs:
        parser_used = str(doc.get("parser_used") or "")
        summary = doc.get("extracted_summary")
        if not isinstance(summary, dict):
            summary = {}

        # Support both direct `mortgage_tax_pdf` summaries and `record_parsed_statement` verified payloads
        raw_payload = summary.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else summary
        record_type = str(summary.get("record_type") or payload.get("record_type") or "")
        is_tax_doc = (
            parser_used.startswith("tax_")
            or parser_used == "mortgage_tax_pdf"
            or record_type == "tax_document_summary"
        )
        if not is_tax_doc:
            continue

        form_type = str(payload.get("form_type") or summary.get("form_type") or "TAX-DOC")
        raw_year = payload.get("tax_year") if payload.get("tax_year") is not None else summary.get("tax_year")
        try:
            form_year = int(raw_year) if raw_year is not None and not isinstance(raw_year, bool) else None
        except (TypeError, ValueError):
            form_year = None

        raw_totals = payload.get("totals")
        totals = raw_totals if isinstance(raw_totals, dict) else summary.get("totals")
        if not isinstance(totals, dict):
            # Fall back to numeric fields inside payload (excluding booleans and tax_year)
            totals = {
                k: v for k, v in payload.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in {"tax_year"}
            }

        forms.append(
            {
                "document_id": int(doc["id"]),
                "filename": str(doc["filename"]),
                "form_type": form_type,
                "tax_year": form_year,
                "source_url": doc.get("source_url"),
                "totals": totals,
            }
        )

    forms.sort(key=lambda f: (f["tax_year"] or 0, f["document_id"]), reverse=True)
    return forms


def _audit_asset_location(
    repo: LedgerRepository,
    holdings: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Audit placement efficiency of holdings across taxable, tax_deferred, tax_free, and eu_pension buckets."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for h in holdings:
        ticker = str(h.get("normalized_ticker") or h.get("ticker") or "").strip()
        bucket = str(h.get("tax_bucket") or "taxable").strip().lower()
        mv_usd, _ = _holding_value_usd(repo, h)
        if mv_usd <= 0.0:
            continue
        key = (ticker.upper(), bucket)
        entry = grouped.setdefault(
            key,
            {
                "ticker": ticker,
                "name": str(h.get("name") or ticker),
                "category": str(h.get("asset_category") or "Uncategorized"),
                "sector": str(h.get("sector") or ""),
                "current_bucket": bucket,
                "value_usd": 0.0,
            },
        )
        entry["value_usd"] += mv_usd

    audit_items: list[dict[str, Any]] = []
    for item in grouped.values():
        ticker_u = item["ticker"].upper()
        cat_l = item["category"].lower()
        sec_l = item["sector"].lower()
        name_l = item["name"].lower()
        bucket = item["current_bucket"]
        text = f"{cat_l} {sec_l} {name_l}"

        is_reit = ("reit" in text) or ("real estate" in text) or (ticker_u in {"VNQ", "VNQI", "SCHH", "IYR", "XLRE", "RWR"})
        is_fixed_income = (
            ("fixed income" in text)
            or ("bond" in text)
            or ("treasury" in text)
            or (ticker_u in TAX_INEFFICIENT_TICKERS and not is_reit)
        )
        is_growth = ("growth" in cat_l) or (ticker_u in HIGH_GROWTH_TICKERS)
        is_intl = ("international" in cat_l) or ("european" in cat_l) or ("emerging" in cat_l)

        if is_reit or is_fixed_income:
            asset_label = "REIT" if is_reit else "Fixed Income"
            if bucket == "taxable":
                status = "suboptimal"
                recommended = "tax_deferred / tax_free"
                reason = (
                    f"{asset_label} distributions are largely ordinary income, causing recurring tax drag in taxable accounts. "
                    "Prefer holding in tax_deferred or tax_free buckets."
                )
            else:
                status = "optimal"
                recommended = bucket
                reason = f"{asset_label} income is sheltered inside a {bucket} bucket."
        elif is_growth:
            if bucket == "tax_free":
                status = "optimal"
                recommended = "tax_free"
                reason = "High expected growth compounds tax-free inside a Roth / tax_free bucket."
            elif bucket == "taxable":
                status = "optimal"
                recommended = "tax_free / taxable"
                reason = "Low-dividend growth holdings incur minimal annual tax drag in taxable; Roth (tax_free) is also ideal."
            else:
                status = "review"
                recommended = "tax_free / taxable"
                reason = "High-growth assets in tax_deferred turn long-term gains into future ordinary-income withdrawals/RMDs."
        else:
            if bucket == "taxable":
                status = "optimal"
                recommended = "taxable"
                if is_intl:
                    reason = (
                        "Broad international equity ETFs in taxable preserve Foreign Tax Credit eligibility, "
                        "qualified dividends, and TLH flexibility."
                    )
                else:
                    reason = (
                        "Broad low-turnover equity ETFs are tax-efficient in taxable accounts "
                        "(qualified dividends, LTCG rates, and TLH eligibility)."
                    )
            elif bucket == "tax_free":
                status = "optimal"
                recommended = "tax_free"
                reason = "Broad equity compounds tax-free inside a Roth / tax_free bucket."
            elif is_intl and bucket == "tax_deferred":
                status = "review"
                recommended = "taxable"
                reason = "Foreign withholding taxes inside Traditional IRA/401k cannot claim the US Foreign Tax Credit."
            else:
                status = "optimal"
                recommended = bucket
                reason = f"Broad equity placement inside {bucket} is reasonable for long-term compounding."

        audit_items.append(
            {
                "ticker": item["ticker"],
                "name": item["name"],
                "category": item["category"],
                "current_bucket": bucket,
                "recommended_bucket": recommended,
                "value_usd": round(item["value_usd"], 2),
                "status": status,
                "reason": reason,
            }
        )

    status_rank = {"suboptimal": 0, "review": 1, "optimal": 2}
    audit_items.sort(key=lambda x: (status_rank.get(x["status"], 9), -x["value_usd"], x["ticker"]))
    return audit_items


def _is_pfic_candidate(holding: dict[str, Any]) -> bool:
    """Identify non-US domiciled pooled funds (UCITS/SICAV/EU funds/EU pension funds) for IRS Form 8621 review."""
    bucket = str(holding.get("tax_bucket") or "").lower()
    acc_type = str(holding.get("account_type") or "").lower()
    if bucket == "eu_pension" or acc_type == "eu_pension":
        return True

    norm = str(holding.get("normalized_ticker") or holding.get("ticker") or "").strip().upper()
    ccy = str(holding.get("currency") or "USD").upper()
    name_l = str(holding.get("name") or "").lower()
    mer = holding.get("expense_ratio_bps")

    if "ucits" in name_l or "sicav" in name_l:
        return True

    is_pooled_by_meta = (
        (mer is not None and float(mer) > 0.0)
        or any(kw in name_l for kw in ("fund", "etf", "ucits", "index", "sicav", "pension", "bond"))
    )
    if norm.endswith(FOREIGN_FUND_SUFFIXES):
        return is_pooled_by_meta or (mer is None)
    if ccy != "USD" and is_pooled_by_meta:
        return True
    return False


def _evaluate_cross_border_watchpoints(
    repo: LedgerRepository,
    pack: str,
    fx_rate: float,
    accounts: list[dict[str, Any]],
    holdings: list[dict[str, Any]],
    *,
    fx_conv: Any | None = None,
) -> list[dict[str, Any]]:
    """Run deterministic US / Spain cross-border reporting threshold checks."""
    fx_src = fx_conv if fx_conv is not None else repo
    institutions = {i["id"]: i for i in repo.list_institutions(enabled_only=False)}
    holdings_by_account: dict[str, float] = {}
    for h in holdings:
        mv_usd, _ = _holding_value_usd(fx_src, h)
        holdings_by_account[h["account_id"]] = holdings_by_account.get(h["account_id"], 0.0) + max(0.0, mv_usd)

    account_totals_usd: dict[str, float] = {}
    for acc in accounts:
        bal_local = float(acc.get("balance_local") or 0.0)
        cash_usd, _ = fx_src.convert_to_usd(bal_local, str(acc.get("currency") or "USD"))
        acc_type = str(acc.get("account_type") or "").lower()
        asset_cash_usd = max(0.0, cash_usd) if acc_type not in {"credit_card", "loan", "mortgage"} else 0.0
        account_totals_usd[acc["id"]] = asset_cash_usd + holdings_by_account.get(acc["id"], 0.0)

    watchpoints: list[dict[str, Any]] = []

    if pack in {"US", "US_ES"}:
        # 1. US FBAR (FinCEN Form 114): non-US financial accounts aggregate >= $10,000
        fbar_accounts: list[str] = []
        fbar_total_usd = 0.0
        for acc in accounts:
            inst = institutions.get(acc["institution_id"], {})
            country_group = str(inst.get("country_group") or "GLOBAL").upper()
            acc_type = str(acc.get("account_type") or "").lower()
            ccy = str(acc.get("currency") or "USD").upper()
            is_non_us = (
                (country_group not in {"US", "GLOBAL", ""})
                or acc_type == "eu_pension"
                or str(acc.get("tax_bucket") or "").lower() == "eu_pension"
                or (acc_type in {"checking", "savings"} and ccy != "USD")
            )
            if is_non_us:
                val = account_totals_usd.get(acc["id"], 0.0)
                if val > 0.0:
                    fbar_total_usd += val
                    acct_label = (str(acc.get("display_name") or "").strip() or str(acc["name"]))
                    fbar_accounts.append(f"{acct_label} (${val:,.0f})")

        fbar_threshold = 10_000.0
        fbar_triggered = fbar_total_usd >= fbar_threshold
        watchpoints.append(
            {
                "code": "FBAR",
                "jurisdiction": "US",
                "severity": "high" if fbar_triggered else "info",
                "triggered": fbar_triggered,
                "title": "US FBAR (FinCEN Form 114) Foreign Accounts",
                "detail": (
                    f"Aggregate non-US accounts total ${fbar_total_usd:,.2f} across {len(fbar_accounts)} account(s) "
                    f"({', '.join(fbar_accounts) if fbar_accounts else 'none'}). "
                    + (
                        "Exceeds $10,000 threshold — annual FinCEN Form 114 filing is likely required (verify max balance during year)."
                        if fbar_triggered
                        else "Below $10,000 aggregate threshold based on current balances."
                    )
                ),
                "threshold_usd": fbar_threshold,
                "observed_usd": round(fbar_total_usd, 2),
            }
        )

        # 2. US PFIC (IRS Form 8621): non-US domiciled pooled funds (any holding triggers review)
        pfic_entries: list[str] = []
        pfic_total_usd = 0.0
        for h in holdings:
            if _is_pfic_candidate(h):
                mv_usd, _ = _holding_value_usd(repo, h)
                pfic_total_usd += max(0.0, mv_usd)
                pfic_entries.append(f"{h['normalized_ticker']} ({h['account_name']})")

        pfic_triggered = len(pfic_entries) > 0
        watchpoints.append(
            {
                "code": "PFIC",
                "jurisdiction": "US",
                "severity": "high" if pfic_triggered else "info",
                "triggered": pfic_triggered,
                "title": "US PFIC (IRS Form 8621) Non-US Pooled Funds",
                "detail": (
                    (
                        f"Detected {len(pfic_entries)} non-US pooled fund / EU pension holding(s) totaling ${pfic_total_usd:,.2f}: "
                        f"{', '.join(pfic_entries)}. Review IRS Form 8621 PFIC exposure and any applicable tax-treaty pension exemptions with a CPA."
                    )
                    if pfic_triggered
                    else "No non-US domiciled pooled funds or EU pension holdings detected in current ledger."
                ),
                "threshold_usd": None,
                "observed_usd": round(pfic_total_usd, 2),
            }
        )

    if pack in {"ES", "US_ES"}:
        # 3. Spain Modelo 720: non-Spanish assets exceeding €50,000 per reporting category
        es_threshold_eur = 50_000.0
        es_threshold_usd = round(es_threshold_eur * fx_rate, 2)

        bank_usd = 0.0
        securities_usd = 0.0
        for acc in accounts:
            inst = institutions.get(acc["institution_id"], {})
            country_group = str(inst.get("country_group") or "GLOBAL").upper()
            if country_group == "ES":
                continue
            acc_type = str(acc.get("account_type") or "").lower()
            ccy = str(acc.get("currency") or "USD").upper()
            if country_group == "GLOBAL" and ccy == "EUR" and acc_type == "eu_pension":
                continue
            val = account_totals_usd.get(acc["id"], 0.0)
            if val <= 0.0:
                continue
            if acc_type in {"checking", "savings", "private_note"}:
                bank_usd += val
            elif acc_type in {"taxable", "traditional_ira", "roth_ira", "401k", "bond", "eu_pension"}:
                securities_usd += val

        foreign_re_usd = 0.0
        for prop in repo.list_properties_with_mortgages():
            if str(prop.get("country") or "").upper() != "ES":
                prop_val_usd, _ = fx_src.convert_to_usd(
                    float(prop.get("estimated_value") or 0.0),
                    str(prop.get("currency") or "USD"),
                )
                foreign_re_usd += max(0.0, prop_val_usd)

        rate = fx_rate if fx_rate > 0.0 else DEFAULT_FX_USD_PER_EUR
        cat_eur = {
            "Foreign Bank Accounts": bank_usd / rate,
            "Foreign Securities/Brokers": securities_usd / rate,
            "Foreign Real Estate": foreign_re_usd / rate,
        }
        triggered_cats = [name for name, val_eur in cat_eur.items() if val_eur >= es_threshold_eur]
        m720_triggered = len(triggered_cats) > 0
        observed_max_usd = max(bank_usd, securities_usd, foreign_re_usd)

        cat_summary = "; ".join(f"{name}: €{val:,.0f}" for name, val in cat_eur.items())
        watchpoints.append(
            {
                "code": "MODELO_720",
                "jurisdiction": "ES",
                "severity": "high" if m720_triggered else "info",
                "triggered": m720_triggered,
                "title": "Spain Modelo 720 (€50,000 Foreign Asset Categories)",
                "detail": (
                    f"{cat_summary}. "
                    + (
                        f"Category threshold (€50,000) exceeded in: {', '.join(triggered_cats)} — review Modelo 720 filing obligations."
                        if m720_triggered
                        else "All three foreign asset reporting categories are currently below €50,000."
                    )
                ),
                "threshold_usd": es_threshold_usd,
                "observed_usd": round(observed_max_usd, 2),
            }
        )

    return watchpoints


def simulate_tax_plan(
    repo: LedgerRepository,
    profile: UserProfile,
    *,
    tax_year: int | None = None,
    roth_conversion_usd: float = 0.0,
    gain_harvest_target_usd: float = 0.0,
    marginal_tax_rate_pct: float | None = None,
    ltcg_tax_rate_pct: float | None = None,
    rmd_start_age: int = 73,
    tax_residency_pack: str | None = None,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """Run deterministic tax plan simulation (YTD realized gains, gain harvesting, Roth ladder, asset location, cross-border)."""
    pack = _normalize_tax_pack(tax_residency_pack, profile)
    requested_conv = _validate_finite_number("roth_conversion_usd", roth_conversion_usd, min_val=0.0)
    gain_target = _validate_finite_number("gain_harvest_target_usd", gain_harvest_target_usd, min_val=0.0)
    eff_marginal = 24.0 if marginal_tax_rate_pct is None else marginal_tax_rate_pct
    eff_ltcg = (
        round(profile.planning_assumptions.capital_gains_tax_rate * 100.0, 4)
        if ltcg_tax_rate_pct is None
        else ltcg_tax_rate_pct
    )
    marginal_rate_pct = _validate_finite_number("marginal_tax_rate_pct", eff_marginal, min_val=0.0, max_val=100.0)
    ltcg_rate_pct = _validate_finite_number("ltcg_tax_rate_pct", eff_ltcg, min_val=0.0, max_val=100.0)
    rmd_age = _validate_int_range("rmd_start_age", rmd_start_age, min_val=50, max_val=100)

    today = date.today()
    parsed_as_of: date | None = None
    if as_of_date is not None:
        parsed_as_of = _parse_iso_date(as_of_date)
        if parsed_as_of is None:
            raise ValueError(f"Invalid as_of_date '{as_of_date}'. Expected YYYY-MM-DD.")

    if tax_year is not None:
        year = _validate_int_range("tax_year", tax_year, min_val=1900, max_val=2100)
    else:
        year = parsed_as_of.year if parsed_as_of is not None else today.year

    if parsed_as_of is not None:
        as_of = parsed_as_of
    elif year < today.year:
        as_of = min(today, date(year, 12, 31))
    else:
        as_of = today

    year_start = f"{year:04d}-01-01"
    year_end = f"{year:04d}-12-31"

    fx_conv = repo.make_fx_converter()
    fx_rates_usd, _ = fx_conv.get_display_fx_rates()
    fx_rate, _ = fx_conv.get_latest_fx_rate("EUR", "USD")
    active_accounts = repo.list_accounts(active_only=True)
    primary_accounts = [a for a in active_accounts if a["is_dedup_primary"] and a["include_in_net_worth"]]
    primary_account_map = {a["id"]: a for a in primary_accounts}

    holdings = repo.list_latest_holdings(primary_only=True)
    ticker_prices_usd, warnings = _build_latest_ticker_prices_usd(fx_conv, holdings)

    # 1. YTD realized short-term & long-term gains from closed taxable lots
    realized_st_gain_usd = 0.0
    realized_lt_gain_usd = 0.0
    closed_rows = repo.list_closed_tax_lots(start_date=year_start, end_date=year_end)

    for row in closed_rows:
        if row["proceeds_usd"] is None:
            warnings.append(
                f"Skipped closed tax lot #{row['id']} ({row['normalized_ticker']}): missing proceeds_usd."
            )
            continue
        proceeds = float(row["proceeds_usd"])
        basis = float(row["cost_basis_usd"] or 0.0)
        gain = proceeds - basis
        acq_dt = _parse_iso_date(row["acquired_date"])
        disp_dt = _parse_iso_date(row["disposed_date"])
        is_lt = (acq_dt is not None and disp_dt is not None and (disp_dt - acq_dt).days > 365)
        if is_lt:
            realized_lt_gain_usd += gain
        else:
            realized_st_gain_usd += gain

    # 2. YTD dividends, interest, and taxes withheld from transactions
    dividends_usd = 0.0
    interest_usd = 0.0
    taxes_withheld_usd = 0.0
    ytd_txs = repo.list_transactions(
        start_date=year_start,
        end_date=year_end,
        tx_types=["dividend", "interest", "tax"],
    )
    for tx in ytd_txs:
        acc = primary_account_map.get(tx["account_id"])
        if acc is None:
            continue
        tx_type = str(tx.get("tx_type") or "").lower()
        amt_usd_raw = tx.get("amount_usd")
        if amt_usd_raw is not None:
            amt_usd = float(amt_usd_raw)
        else:
            amt_usd, _ = fx_conv.convert_to_usd(float(tx.get("amount_local") or 0.0), str(tx.get("currency") or "USD"))

        bucket = str(acc.get("tax_bucket") or "taxable").lower()
        if tx_type == "dividend" and bucket in TAXABLE_INCOME_BUCKETS and amt_usd > 0.0:
            dividends_usd += amt_usd
        elif tx_type == "interest" and bucket in TAXABLE_INCOME_BUCKETS and amt_usd > 0.0:
            interest_usd += amt_usd
        elif tx_type == "tax":
            desc_l = f"{tx.get('merchant') or ''} {tx.get('description') or ''}".lower()
            if "refund" in desc_l and amt_usd > 0.0:
                taxes_withheld_usd -= amt_usd
            else:
                taxes_withheld_usd += abs(amt_usd)

    ingested_tax_forms = _collect_ingested_tax_forms(repo)

    # 3. Tax-Gain Harvesting Candidates (appreciated long-term taxable lots ranked by lowest gain ratio first)
    ltcg_rate = ltcg_rate_pct / 100.0
    open_lots = repo.list_open_tax_lots(primary_only=True)
    raw_gain_candidates: list[tuple[float, str, int, dict[str, Any]]] = []
    for lot in open_lots:
        if str(lot.get("tax_bucket") or "").lower() != "taxable":
            continue
        qty = float(lot.get("quantity") or 0.0)
        if qty <= 0.0:
            continue
        ticker = str(lot["normalized_ticker"]).strip()
        price_usd = ticker_prices_usd.get(ticker.upper())
        if price_usd is None or price_usd <= 0.0:
            continue
        acq_dt = _parse_iso_date(lot.get("acquired_date"))
        if acq_dt is None or acq_dt > as_of or (as_of - acq_dt).days <= 365:
            continue
        mv_usd = qty * price_usd
        basis_usd = float(lot["cost_basis_usd"])
        gain_usd = mv_usd - basis_usd
        if gain_usd <= 0.0 or mv_usd <= 0.0:
            continue
        gain_ratio = gain_usd / mv_usd
        raw_gain_candidates.append(
            (
                gain_ratio,
                acq_dt.isoformat(),
                int(lot["id"]),
                {
                    "lot_id": int(lot["id"]),
                    "account_name": str(lot["account_name"]),
                    "ticker": ticker,
                    "acquired_date": acq_dt.isoformat(),
                    "holding_period": "long_term",
                    "quantity": round(qty, 6),
                    "market_value_usd": mv_usd,
                    "cost_basis_usd": basis_usd,
                    "unrealized_gain_usd": gain_usd,
                },
            )
        )

    raw_gain_candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    remaining_gain_target = gain_target
    gain_harvest_candidates: list[dict[str, Any]] = []
    for _, _, _, cand in raw_gain_candidates:
        gain_usd = cand["unrealized_gain_usd"]
        mv_usd = cand["market_value_usd"]
        if remaining_gain_target > 0.0:
            realized_here = min(remaining_gain_target, gain_usd)
            sell_fraction = realized_here / gain_usd
            suggested_sell_usd = mv_usd * sell_fraction
            remaining_gain_target -= realized_here
        else:
            realized_here = 0.0
            suggested_sell_usd = 0.0

        gain_harvest_candidates.append(
            {
                "lot_id": cand["lot_id"],
                "account_name": cand["account_name"],
                "ticker": cand["ticker"],
                "acquired_date": cand["acquired_date"],
                "holding_period": cand["holding_period"],
                "quantity": cand["quantity"],
                "market_value_usd": round(mv_usd, 2),
                "cost_basis_usd": round(cand["cost_basis_usd"], 2),
                "unrealized_gain_usd": round(gain_usd, 2),
                "suggested_sell_usd": round(suggested_sell_usd, 2),
                "estimated_gain_realized_usd": round(realized_here, 2),
                "estimated_tax_usd": round(realized_here * ltcg_rate, 2),
            }
        )

    # 4. Multi-year Traditional -> Roth Conversion Plan
    tax_deferred_ids = {
        a["id"] for a in primary_accounts
        if (bucket := str(a.get("tax_bucket") or "").lower()) == "tax_deferred"
        or (
            str(a.get("account_type") or "").lower() in {"traditional_ira", "401k"}
            and bucket != "tax_free"
        )
    }
    tax_deferred_balance_usd = 0.0
    for acc in primary_accounts:
        if acc["id"] in tax_deferred_ids:
            bal_usd, _ = fx_conv.convert_to_usd(float(acc.get("balance_local") or 0.0), str(acc.get("currency") or "USD"))
            tax_deferred_balance_usd += max(0.0, bal_usd)
    for h in holdings:
        if h["account_id"] in tax_deferred_ids:
            mv_usd, _ = _holding_value_usd(fx_conv, h)
            tax_deferred_balance_usd += max(0.0, mv_usd)

    current_age = profile.planning_assumptions.effective_current_age()
    years_until_rmd = max(0, rmd_age - current_age)
    marginal_rate = marginal_rate_pct / 100.0

    schedule_years = min(years_until_rmd, 10)
    projected_annual_schedule: list[dict[str, Any]] = []
    remaining_deferred = tax_deferred_balance_usd
    first_year_tax = 0.0

    if requested_conv > 0.0 and remaining_deferred > 0.0 and schedule_years > 0:
        for idx in range(schedule_years):
            if remaining_deferred <= 0.01:
                break
            conv_this_year = min(requested_conv, remaining_deferred)
            est_tax = conv_this_year * marginal_rate
            if idx == 0:
                first_year_tax = est_tax
            remaining_deferred = max(0.0, remaining_deferred - conv_this_year)
            projected_annual_schedule.append(
                {
                    "year": year + idx,
                    "age": current_age + idx,
                    "conversion_usd": round(conv_this_year, 2),
                    "estimated_tax_usd": round(est_tax, 2),
                    "remaining_tax_deferred_usd": round(remaining_deferred, 2),
                }
            )
    elif requested_conv > 0.0 and remaining_deferred > 0.0:
        first_year_tax = min(requested_conv, remaining_deferred) * marginal_rate

    # 5. Asset Location Audit & Cross-Border Watchpoints
    asset_location_audit = _audit_asset_location(repo, holdings)
    cross_border_watchpoints = _evaluate_cross_border_watchpoints(
        repo, pack, fx_rate, primary_accounts, holdings, fx_conv=fx_conv
    )

    return {
        "tax_year": year,
        "tax_residency_pack": pack,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "ytd_summary": {
            "realized_st_gain_usd": round(realized_st_gain_usd, 2),
            "realized_lt_gain_usd": round(realized_lt_gain_usd, 2),
            "dividends_usd": round(dividends_usd, 2),
            "interest_usd": round(interest_usd, 2),
            "taxes_withheld_usd": round(taxes_withheld_usd, 2),
            "ingested_tax_forms": ingested_tax_forms,
        },
        "gain_harvest_candidates": gain_harvest_candidates,
        "roth_conversion_plan": {
            "requested_conversion_usd": round(requested_conv, 2),
            "tax_deferred_balance_usd": round(tax_deferred_balance_usd, 2),
            "current_age": current_age,
            "rmd_start_age": rmd_age,
            "years_until_rmd": years_until_rmd,
            "estimated_conversion_tax_usd": round(first_year_tax, 2),
            "projected_annual_schedule": projected_annual_schedule,
        },
        "asset_location_audit": asset_location_audit,
        "cross_border_watchpoints": cross_border_watchpoints,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
