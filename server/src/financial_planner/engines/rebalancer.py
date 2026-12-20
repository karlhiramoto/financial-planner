"""Asset allocation drift & strictly read-only tax-aware rebalancing engine.

Implements exact formulas specified in `design/04-financial-engines.md#3`.
Never places, drafts, or executes trades; emits human-executable checklists only.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from ..connectors.asset_classification import (
    TICKER_ASSET_CATEGORIES,
    canonicalize_investment_category,
)
from ..connectors.market_data import normalize_ticker_for_yahoo
from ..db.repository import LedgerRepository
from ..util.numbers import round2, validate_finite

TAX_ADVANTAGED_BUCKETS = {"tax_free", "tax_deferred", "eu_pension"}
VALID_MODES = {"cash_only", "tax_advantaged_first", "full_tax_aware"}

# Well-known broad index ETFs/funds excluded from single-stock concentration alerts when MER metadata is absent
BROAD_FUND_TICKERS: frozenset[str] = frozenset(TICKER_ASSET_CATEGORIES.keys())


def compute_rebalancing_plan(
    repo: LedgerRepository,
    *,
    contribution_usd: float = 0.0,
    mode: Literal["cash_only", "tax_advantaged_first", "full_tax_aware"] = "cash_only",
    max_drift_pct: float | None = None,
    single_stock_limit_pct: float = 10.0,
) -> dict[str, Any]:
    """Compute allocation drift, concentration alerts, and read-only rebalancing checklist."""
    if mode not in VALID_MODES:
        raise ValueError(f"Unsupported rebalancing mode '{mode}'. Expected one of {sorted(VALID_MODES)}.")
    contribution_usd = validate_finite("contribution_usd", contribution_usd)
    if max_drift_pct is not None:
        max_drift_pct = validate_finite("max_drift_pct", max_drift_pct, min_val=0.0)
    single_stock_limit_pct = validate_finite("single_stock_limit_pct", single_stock_limit_pct, min_val=0.0, max_val=100.0)

    fx_rates_usd, _ = repo.get_display_fx_rates()
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    holdings = repo.list_latest_holdings(primary_only=True)
    targets = repo.list_allocation_targets()
    open_lots = repo.list_open_tax_lots(primary_only=True)
    override_map = repo.get_ticker_category_map()

    target_map: dict[str, dict[str, Any]] = {}
    target_cf_to_display: dict[str, str] = {}
    target_names: list[str] = []
    for t in targets:
        raw_t_cat = " ".join(str(t.get("category") or "").strip().split())
        if not raw_t_cat:
            continue
        cf = raw_t_cat.casefold()
        if cf not in target_cf_to_display:
            target_cf_to_display[cf] = raw_t_cat
            target_names.append(raw_t_cat)
            target_map[raw_t_cat] = dict(t)
        else:
            existing_disp = target_cf_to_display[cf]
            target_map[existing_disp]["target_pct"] = float(target_map[existing_disp]["target_pct"]) + float(
                t["target_pct"]
            )

    seen_cf_to_display: dict[str, str] = dict(target_cf_to_display)

    fx_warnings: set[str] = set()
    current_by_cat: dict[str, float] = {}
    tax_adv_by_cat: dict[str, float] = {}
    taxable_holdings_by_cat: dict[str, list[dict[str, Any]]] = {}
    holdings_by_cat_ticker: dict[str, dict[str, dict[str, Any]]] = {}
    currency_exposure: dict[str, float] = {}
    ticker_totals: dict[str, dict[str, Any]] = {}
    ticker_prices_usd: dict[str, float] = {}
    ticker_to_cat: dict[str, str] = {}
    uncategorized_count = 0

    total_value_usd = 0.0
    for h in holdings:
        raw_cat = str(h.get("asset_category") or "").strip()
        if not raw_cat:
            raw_cat = "Uncategorized"
        canon_cat = canonicalize_investment_category(raw_cat, known_categories=target_names)
        cat_cf = canon_cat.casefold()
        if cat_cf == "uncategorized" and "uncategorized" not in target_cf_to_display:
            cat = "Uncategorized"
        elif cat_cf in seen_cf_to_display:
            cat = seen_cf_to_display[cat_cf]
        else:
            seen_cf_to_display[cat_cf] = canon_cat
            cat = canon_cat

        if cat.casefold() == "uncategorized":
            uncategorized_count += 1

        ccy = str(h["currency"]).upper()
        mv_local = float(h.get("market_value_local") or 0.0)
        if mv_local != 0.0:
            mv_usd, warn = repo.convert_to_usd(mv_local, ccy)
            if warn:
                fx_warnings.add(warn)
        else:
            mv_usd = float(h["market_value_usd"])

        norm = str(h["normalized_ticker"])
        canon_norm = normalize_ticker_for_yahoo(norm) or norm
        qty = float(h["quantity"])
        total_value_usd += mv_usd

        current_by_cat[cat] = current_by_cat.get(cat, 0.0) + mv_usd
        currency_exposure[ccy] = currency_exposure.get(ccy, 0.0) + mv_usd
        ticker_to_cat[norm] = cat
        ticker_to_cat[canon_norm] = cat

        enriched_h = {**h, "dynamic_market_value_usd": mv_usd}
        if h["tax_bucket"] in TAX_ADVANTAGED_BUCKETS:
            tax_adv_by_cat[cat] = tax_adv_by_cat.get(cat, 0.0) + mv_usd
        else:
            taxable_holdings_by_cat.setdefault(cat, []).append(enriched_h)

        if qty > 0:
            unit_px = mv_usd / qty
            ticker_prices_usd[norm] = unit_px
            ticker_prices_usd[canon_norm] = unit_px

        h_ticker = str(h.get("ticker") or norm).strip() or norm
        h_name = str(h.get("name") or "").strip()
        cat_h_map = holdings_by_cat_ticker.setdefault(cat, {})
        cat_h_entry = cat_h_map.get(canon_norm)
        if cat_h_entry is None:
            cat_h_entry = {
                "ticker": h_ticker,
                "normalized_ticker": canon_norm,
                "name": h_name or h_ticker,
                "value_usd": 0.0,
                "account_ids": set(),
            }
            cat_h_map[canon_norm] = cat_h_entry
        elif h_name and (cat_h_entry["name"] == cat_h_entry["ticker"] or not cat_h_entry["name"]):
            cat_h_entry["name"] = h_name
        cat_h_entry["value_usd"] += mv_usd
        cat_h_entry["account_ids"].add(str(h["account_id"]))

        entry = ticker_totals.setdefault(
            canon_norm,
            {
                "ticker": canon_norm,
                "name": h_name or h_ticker,
                "category": cat,
                "value_usd": 0.0,
                "expense_ratio_bps": h.get("expense_ratio_bps"),
            },
        )
        entry["value_usd"] += mv_usd

    all_categories = list(dict.fromkeys([*target_map.keys(), *current_by_cat.keys()]))
    targeted_cats = [cat for cat in all_categories if cat in target_map]
    untargeted_cats = [cat for cat in all_categories if cat not in target_map]
    targeted_value_usd = sum(current_by_cat.get(cat, 0.0) for cat in targeted_cats)
    untargeted_value_usd = sum(current_by_cat.get(cat, 0.0) for cat in untargeted_cats)
    targeted_post_usd = max(0.0, targeted_value_usd + contribution_usd)
    target_sum = sum(float(t["target_pct"]) for t in target_map.values())

    # Index taxable open tax lots by category for full_tax_aware lot ordering
    taxable_lots_by_cat: dict[str, list[dict[str, Any]]] = {}
    for lot in open_lots:
        if lot.get("tax_bucket") != "taxable":
            continue
        lot_norm = str(lot["normalized_ticker"])
        lot_cat = ticker_to_cat.get(lot_norm) or ticker_to_cat.get(normalize_ticker_for_yahoo(lot_norm))
        if lot_cat:
            taxable_lots_by_cat.setdefault(lot_cat, []).append(lot)

    # First pass: compute exact raw target deltas strictly across configured target categories
    # (untargeted categories with `has_target == False` are held unchanged rather than liquidated).
    # Targets are always normalized by `target_sum` within the targeted sub-portfolio so the plan
    # never jumps discontinuously when a tiny untargeted holding appears or disappears.
    raw_deltas: dict[str, float] = {}
    for cat in targeted_cats:
        tgt_pct = float(target_map[cat]["target_pct"])
        if target_sum > 0.0 and targeted_post_usd > 0.0:
            target_usd = targeted_post_usd * (tgt_pct / target_sum)
        else:
            target_usd = 0.0
        raw_deltas[cat] = target_usd - current_by_cat.get(cat, 0.0)

    # Second pass: compute recommended trade amounts according to mode
    recommended_delta: dict[str, float] = {cat: 0.0 for cat in all_categories}
    bucket_note: dict[str, str] = {cat: "" for cat in all_categories}
    residual_drift_notes: list[str] = []

    if mode == "cash_only":
        if contribution_usd > 0:
            deficits = {cat: max(0.0, d) for cat, d in raw_deltas.items() if d > 0}
            total_deficit = sum(deficits.values())
            if total_deficit >= contribution_usd and total_deficit > 0:
                for cat, deficit in deficits.items():
                    recommended_delta[cat] = contribution_usd * (deficit / total_deficit)
                    bucket_note[cat] = "Deploy new cash (zero tax drag)"
            else:
                remaining = contribution_usd - total_deficit
                for cat, deficit in deficits.items():
                    recommended_delta[cat] = deficit
                if remaining > 0 and target_sum > 0:
                    for cat, t in target_map.items():
                        recommended_delta[cat] += remaining * (float(t["target_pct"]) / target_sum)
                for cat in targeted_cats:
                    if recommended_delta[cat] > 0.01:
                        bucket_note[cat] = "Deploy new cash (zero tax drag)"
        elif contribution_usd < 0:
            withdrawal = min(abs(contribution_usd), total_value_usd)
            surpluses = {cat: max(0.0, -d) for cat, d in raw_deltas.items() if d < 0}
            total_surplus = sum(surpluses.values())
            if total_surplus >= withdrawal and total_surplus > 0:
                for cat, surplus in surpluses.items():
                    recommended_delta[cat] = -(withdrawal * (surplus / total_surplus))
                    bucket_note[cat] = "Withdraw from overweight category"
            else:
                for cat, surplus in surpluses.items():
                    recommended_delta[cat] = -surplus
                remaining_w = withdrawal - total_surplus
                if remaining_w > 0:
                    # Draw pro-rata from remaining targeted holdings first
                    targeted_rem_pool = {
                        cat: max(0.0, current_by_cat.get(cat, 0.0) + recommended_delta[cat])
                        for cat in targeted_cats
                    }
                    targeted_rem_total = sum(targeted_rem_pool.values())
                    if targeted_rem_total > 0:
                        targeted_draw = min(remaining_w, targeted_rem_total)
                        for cat, avail in targeted_rem_pool.items():
                            recommended_delta[cat] -= targeted_draw * (avail / targeted_rem_total)
                        remaining_w -= targeted_draw
                    # Only draw pro-rata from untargeted categories once targeted holdings are exhausted
                    if remaining_w > 1e-6 and untargeted_cats:
                        untargeted_rem_pool = {
                            cat: max(0.0, current_by_cat.get(cat, 0.0) + recommended_delta[cat])
                            for cat in untargeted_cats
                        }
                        untargeted_rem_total = sum(untargeted_rem_pool.values())
                        if untargeted_rem_total > 0:
                            untargeted_draw = min(remaining_w, untargeted_rem_total)
                            for cat, avail in untargeted_rem_pool.items():
                                recommended_delta[cat] -= untargeted_draw * (avail / untargeted_rem_total)
                for cat in all_categories:
                    if recommended_delta[cat] < -0.01:
                        if cat in target_map:
                            bucket_note[cat] = "Withdraw pro-rata (overweight exhausted)"
                        else:
                            bucket_note[cat] = "Withdraw pro-rata from untargeted holding (targeted categories exhausted)"
    elif mode == "tax_advantaged_first":
        total_tax_adv_sells = 0.0
        for cat, delta in raw_deltas.items():
            if delta < 0:
                available_tax_adv = tax_adv_by_cat.get(cat, 0.0)
                sell_amt = min(abs(delta), available_tax_adv)
                recommended_delta[cat] = -sell_amt if sell_amt > 0.0 else 0.0
                total_tax_adv_sells += sell_amt
                if sell_amt > 0.01:
                    bucket_note[cat] = "Trim inside IRA/Roth/EU Pension (no immediate tax)"
                unmet = abs(delta) - sell_amt
                if unmet > 100.0:
                    residual_drift_notes.append(
                        f"{cat}: ${unmet:,.0f} overweight remains in taxable accounts (not sold in tax_advantaged_first mode)."
                    )
        # Net cash available to buy after honoring withdrawals (negative contribution_usd)
        buy_budget = max(0.0, total_tax_adv_sells + contribution_usd)
        if contribution_usd < 0 and total_tax_adv_sells < abs(contribution_usd):
            shortfall = abs(contribution_usd) - total_tax_adv_sells
            residual_drift_notes.append(
                f"Withdrawal exceeds tax-advantaged overweight trim by ${shortfall:,.0f}; remaining cash requires taxable sales or cash reserves."
            )
        deficits = {cat: max(0.0, d) for cat, d in raw_deltas.items() if d > 0}
        total_deficit = sum(deficits.values())
        if buy_budget > 0 and total_deficit > 0:
            for cat, deficit in deficits.items():
                buy_amt = buy_budget * (deficit / total_deficit)
                recommended_delta[cat] = buy_amt
                bucket_note[cat] = "Buy with tax-advantaged proceeds / new cash"
    else:  # full_tax_aware
        today = date.today()
        for cat, delta in raw_deltas.items():
            recommended_delta[cat] = delta
            if delta < -0.01:
                avail_ta = tax_adv_by_cat.get(cat, 0.0)
                if avail_ta >= abs(delta):
                    bucket_note[cat] = "Sell in tax-advantaged bucket first (no capital gains)"
                else:
                    taxable_sell = abs(delta) - avail_ta
                    lots = taxable_lots_by_cat.get(cat, [])
                    if lots:
                        est_gain, lot_note = _estimate_lot_ordered_gain(lots, ticker_prices_usd, taxable_sell, today)
                        prefix = f"Sell ${avail_ta:,.0f} tax-adv + ${taxable_sell:,.0f} taxable" if avail_ta > 1.0 else "Sell taxable lots"
                        bucket_note[cat] = f"{prefix} ({lot_note}; est. gain/loss: ${est_gain:+,.0f})"
                    else:
                        taxable_list = taxable_holdings_by_cat.get(cat, [])
                        est_gain_ratio, missing_basis = _estimate_taxable_gain_ratio(repo, taxable_list)
                        if missing_basis:
                            bucket_note[cat] = "Sell taxable lots (cost basis missing — verify tax impact before selling)"
                        else:
                            est_gain = taxable_sell * est_gain_ratio
                            if avail_ta > 1.0:
                                bucket_note[cat] = (
                                    f"Sell ${avail_ta:,.0f} tax-advantaged + ${taxable_sell:,.0f} taxable "
                                    f"(est. gain/loss: ${est_gain:+,.0f})"
                                )
                            else:
                                bucket_note[cat] = f"Sell taxable lots (est. gain/loss: ${est_gain:+,.0f}; pick loss/LT lots first)"
            elif delta > 0.01:
                bucket_note[cat] = "Buy underweight target"
        if contribution_usd < 0 and untargeted_value_usd > 0.0 and abs(contribution_usd) > targeted_value_usd:
            shortfall = abs(contribution_usd) - targeted_value_usd
            residual_drift_notes.append(
                f"Withdrawal exceeds targeted holdings by ${shortfall:,.0f}; untargeted categories are held unchanged unless assigned a target (or set to 0% to trim)."
            )

    # Normalize rounded trade amounts (eliminating -0.0) and derive actual post-trade totals
    # so `post_trade_total_usd == sum(post_trade_value_usd)` and `sum(post_trade_pct) == 100%`
    # even on partial-execution shortfalls, untargeted withdrawals, or empty/0%-only targets.
    rounded_deltas: dict[str, float] = {}
    post_values: dict[str, float] = {}
    for cat in all_categories:
        rec = round2(recommended_delta.get(cat, 0.0))
        rounded_deltas[cat] = rec
        post_values[cat] = round(max(0.0, current_by_cat.get(cat, 0.0) + rec), 2)
    actual_post_total_usd = round(sum(post_values.values()), 2)

    if (
        untargeted_value_usd > 0.0
        and target_sum > 0.0
        and not any(rounded_deltas[cat] < -1.0 for cat in untargeted_cats)
    ):
        residual_drift_notes.append(
            f"Targeted sleeves rebalance proportionally within the targeted sub-portfolio "
            f"(${targeted_value_usd:,.0f} current) while untargeted holdings "
            f"(${untargeted_value_usd:,.0f}) remain unchanged."
        )
    if contribution_usd > 0.0 and target_sum <= 0.0:
        residual_drift_notes.append(
            f"New cash contribution (${contribution_usd:,.0f}) could not be allocated because no positive "
            "allocation targets are configured. Add positive target percentages in Edit Targets."
        )
    if target_sum > 0.0 and abs(target_sum - 100.0) > 0.05:
        residual_drift_notes.append(
            f"Allocation targets sum to {target_sum:.2f}% (not 100%); each target is scaled proportionally "
            "(target ÷ target sum) across the targeted holdings. Use Normalize to 100% in Edit Targets to make this explicit."
        )

    # Effective whole-portfolio target share: targets apply within the targeted sub-portfolio
    # (normalized by `target_sum`), so drift is measured against the same base the trade math uses.
    targeted_share = (targeted_value_usd / total_value_usd) if total_value_usd > 0 else 1.0

    categories_out: list[dict[str, Any]] = []
    drift_alerts: list[str] = []

    for cat in all_categories:
        curr_val = current_by_cat.get(cat, 0.0)
        curr_pct = (curr_val / total_value_usd * 100.0) if total_value_usd > 0 else 0.0
        t_cfg = target_map.get(cat)
        has_target = t_cfg is not None
        tgt_pct = float(t_cfg["target_pct"]) if t_cfg else 0.0
        eff_tgt_pct = (tgt_pct / target_sum * 100.0 * targeted_share) if target_sum > 0.0 else 0.0
        cfg_abs_band = float(t_cfg["drift_band_abs_pct"]) if t_cfg else 2.0
        abs_band = max_drift_pct if max_drift_pct is not None else cfg_abs_band
        rel_band = float(t_cfg["drift_band_rel_pct"]) if t_cfg else 20.0
        pref_ticker = t_cfg.get("preferred_ticker") if t_cfg else None

        if has_target:
            drift_abs = curr_pct - eff_tgt_pct
            drift_rel = (
                ((drift_abs / eff_tgt_pct) * 100.0) if eff_tgt_pct > 0 else (100.0 if curr_pct > 0 else 0.0)
            )
            is_breached = abs(drift_abs) >= abs_band or (eff_tgt_pct > 0 and abs(drift_rel) >= rel_band)
        else:
            drift_abs = 0.0
            drift_rel = 0.0
            is_breached = False

        rec_amt = rounded_deltas[cat]
        action = "Buy" if rec_amt > 1.0 else ("Sell" if rec_amt < -1.0 else "Hold")
        post_val = post_values[cat]
        post_pct = (post_val / actual_post_total_usd * 100.0) if actual_post_total_usd > 0 else 0.0

        note = bucket_note.get(cat, "")
        if not has_target:
            if not note:
                note = "No target configured — held unchanged (add target % in Edit Targets, or set 0% to trim)"
            if curr_val > 0.0 and action == "Hold":
                residual_drift_notes.append(
                    f"{cat} (${curr_val:,.0f}, {curr_pct:.1f}%): no allocation target configured — held unchanged. "
                    "Add a target % in Edit Targets (or explicitly set 0% to trim)."
                )

        est_shares = None
        if pref_ticker and abs(rec_amt) > 1.0:
            pref_px = ticker_prices_usd.get(pref_ticker, 0.0) or ticker_prices_usd.get(
                normalize_ticker_for_yahoo(str(pref_ticker)), 0.0
            )
            if pref_px > 0:
                est_shares = round(rec_amt / pref_px, 2)

        if is_breached:
            tgt_label = (
                f"{eff_tgt_pct:.1f}%"
                if abs(eff_tgt_pct - tgt_pct) < 0.05
                else f"{eff_tgt_pct:.1f}% ({tgt_pct:.1f}% of targeted holdings)"
            )
            drift_alerts.append(f"{cat}: {curr_pct:.1f}% vs target {tgt_label} (drift {drift_abs:+.1f}%)")

        raw_cat_holdings = list(holdings_by_cat_ticker.get(cat, {}).values())
        cat_holdings_out: list[dict[str, Any]] = []
        for ch in sorted(raw_cat_holdings, key=lambda x: (-float(x["value_usd"]), str(x["normalized_ticker"]).upper())):
            ch_val = float(ch["value_usd"])
            ch_wt = (ch_val / total_value_usd * 100.0) if total_value_usd > 0 else 0.0
            ch_norm = str(ch["normalized_ticker"])
            cat_holdings_out.append(
                {
                    "ticker": str(ch["ticker"]),
                    "normalized_ticker": ch_norm,
                    "name": str(ch["name"]),
                    "value_usd": round(ch_val, 2),
                    "weight_pct": round(ch_wt, 2),
                    "account_count": len(ch["account_ids"]),
                    "category_locked": normalize_ticker_for_yahoo(ch_norm) in override_map,
                }
            )

        categories_out.append(
            {
                "category": cat,
                "current_value_usd": round(curr_val, 2),
                "current_pct": round(curr_pct, 2),
                "target_pct": round(tgt_pct, 2),
                "has_target": has_target,
                "drift_band_abs_pct": round(cfg_abs_band, 4),
                "drift_band_rel_pct": round(rel_band, 4),
                "drift_abs_pct": round(drift_abs, 2),
                "drift_rel_pct": round(drift_rel, 2),
                "drift_breached": is_breached,
                "action": action,
                "trade_amount_usd": rec_amt,
                "preferred_ticker": pref_ticker,
                "estimated_shares": est_shares,
                "post_trade_value_usd": round(post_val, 2),
                "post_trade_pct": round(post_pct, 2),
                "tax_note": note,
                "holdings_count": len(cat_holdings_out),
                "holdings": cat_holdings_out,
            }
        )

    # Single-stock concentration alerts (fires for explicit MER=0 OR unknown-MER non-broad-ETF tickers)
    concentration_alerts: list[dict[str, Any]] = []
    if total_value_usd > 0:
        for t_info in sorted(ticker_totals.values(), key=lambda x: x["value_usd"], reverse=True):
            pct = t_info["value_usd"] / total_value_usd * 100.0
            mer = t_info.get("expense_ratio_bps")
            ticker_upper = str(t_info["ticker"]).upper()
            is_single_stock = (mer == 0.0) or (
                mer is None
                and ticker_upper not in BROAD_FUND_TICKERS
                and not ticker_upper.startswith(("CASH:", "MANUAL:", "TR-"))
            )
            if is_single_stock and pct >= single_stock_limit_pct:
                concentration_alerts.append(
                    {
                        "ticker": t_info["ticker"],
                        "name": t_info["name"],
                        "value_usd": round(t_info["value_usd"], 2),
                        "weight_pct": round(pct, 2),
                        "limit_pct": single_stock_limit_pct,
                        "note": f"Single-stock exposure ({pct:.1f}%) exceeds {single_stock_limit_pct:.1f}% concentration threshold.",
                    }
                )

    currency_pct = {
        ccy: round((val / total_value_usd * 100.0) if total_value_usd > 0 else 0.0, 2)
        for ccy, val in sorted(currency_exposure.items())
    }

    return {
        "read_only_notice": "Read-only rebalancing plan. No trades have been placed or drafted.",
        "mode": mode,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": fx_as_of,
        "total_value_usd": round(total_value_usd, 2),
        "contribution_usd": round(contribution_usd, 2),
        "post_trade_total_usd": actual_post_total_usd,
        "target_sum_pct": round(target_sum, 2),
        "drift_alerts": drift_alerts,
        "concentration_alerts": concentration_alerts,
        "residual_drift_notes": residual_drift_notes,
        "fx_warnings": sorted(fx_warnings),
        "currency_exposure_pct": currency_pct,
        "categories": categories_out,
        "available_categories": repo.list_available_investment_categories(),
        "uncategorized_count": uncategorized_count,
    }


def _estimate_lot_ordered_gain(
    lots: list[dict[str, Any]],
    ticker_prices_usd: dict[str, float],
    sell_usd: float,
    today: date,
) -> tuple[float, str]:
    """Order taxable lots per design/04: (1) loss lots, (2) LT lowest gain ratio, (3) ST lowest gain ratio."""
    scored: list[tuple[int, float, float, float, str]] = []
    for lot in lots:
        raw_t = str(lot.get("normalized_ticker") or "").strip()
        upper_t = raw_t.upper()
        canon_t = normalize_ticker_for_yahoo(upper_t) if upper_t else ""
        px = ticker_prices_usd.get(raw_t, 0.0)
        if px <= 0.0 and upper_t:
            px = ticker_prices_usd.get(upper_t, 0.0)
        if px <= 0.0 and canon_t:
            px = ticker_prices_usd.get(canon_t, 0.0)
        qty = float(lot["quantity"])
        mv = px * qty
        basis = float(lot["cost_basis_usd"])
        if mv <= 0:
            continue
        gain_ratio = (mv - basis) / mv
        try:
            acq = date.fromisoformat(str(lot["acquired_date"])[:10])
            is_lt = (today - acq).days > 365
        except ValueError:
            is_lt = True
        tier = 0 if gain_ratio < 0 else (1 if is_lt else 2)
        label = "loss lots" if tier == 0 else ("LT lots" if tier == 1 else "ST lots")
        scored.append((tier, gain_ratio, mv, basis, label))

    scored.sort(key=lambda x: (x[0], x[1]))
    remaining = sell_usd
    est_gain = 0.0
    used_labels: list[str] = []
    for _, gain_ratio, mv, _, label in scored:
        if remaining <= 0:
            break
        take = min(remaining, mv)
        est_gain += take * gain_ratio
        remaining -= take
        if label not in used_labels:
            used_labels.append(label)
    return est_gain, "+".join(used_labels) if used_labels else "lot-ordered"


def _estimate_taxable_gain_ratio(
    repo: LedgerRepository,
    taxable_holdings: list[dict[str, Any]],
) -> tuple[float, bool]:
    total_mv = 0.0
    total_cost = 0.0
    for h in taxable_holdings:
        mv = float(h.get("dynamic_market_value_usd") or h["market_value_usd"])
        cost_local = float(h.get("cost_basis_local") or 0.0)
        if mv > 0 and cost_local <= 0.0:
            return 0.0, True
        cost_usd, _ = repo.convert_to_usd(cost_local, str(h["currency"]))
        total_mv += mv
        total_cost += cost_usd
    if total_mv <= 0:
        return 0.0, False
    return (total_mv - total_cost) / total_mv, False
