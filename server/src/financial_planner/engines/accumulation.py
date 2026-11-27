"""Deterministic Working-Years Accumulation, Mortgage-vs-Invest & FI Projection Engine.

Implements exact specifications from `design/04-financial-engines.md#7`:
- Monthly surplus priority waterfall (Emergency Fund -> Tax-Advantaged Retirement ->
  Taxable Index Allocation -> Optional Extra Mortgage Paydown)
- Exact mortgage extra-paydown amortization vs. compounding investment comparison
- Read-only RSU / single-stock multi-year diversification schedule with est. LTCG impact
- FI & Coast-FI target calculation factoring in net rental cash-flow offsets
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from ..db.repository import LedgerRepository
from ..profile import UserProfile
from .net_worth import compute_net_worth_summary
from .real_estate import compute_amortization_schedule, get_real_estate_summary
from .rebalancer import BROAD_FUND_TICKERS

TAX_ADVANTAGED_MONTHLY_CAP_USD = 2500.0  # ~$30k/yr combined 401(k) + IRA guideline
LTCG_TAX_RATE = 0.15

ADVISORY_DISCLAIMER = (
    "Working-years accumulation, mortgage-vs-invest comparisons, RSU diversification tranches, and FI "
    "projections are deterministic informational models using configured return assumptions — not "
    "licensed financial or tax advice. No trades or mortgage payments are executed."
)


def _validate_finite(name: str, value: Any, *, min_val: float | None = None, max_val: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if min_val is not None and num < min_val:
        raise ValueError(f"{name} must be >= {min_val} (got {num}).")
    if max_val is not None and num > max_val:
        raise ValueError(f"{name} must be <= {max_val} (got {num}).")
    return num


def _validate_int(name: str, value: Any, *, min_val: int, max_val: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer between {min_val} and {max_val}.")
    if value < min_val or value > max_val:
        raise ValueError(f"{name} must be between {min_val} and {max_val} (got {value}).")
    return value


def _estimate_equity_bond_mix(repo: LedgerRepository) -> tuple[float, float]:
    """Return `(equity_weight, bond_weight)` from latest deduplicated holdings (default 80/20)."""
    holdings = repo.list_latest_holdings(primary_only=True)
    eq_usd = 0.0
    bond_usd = 0.0
    for h in holdings:
        mv_local = float(h.get("market_value_local") or 0.0)
        ccy = str(h.get("currency") or "USD").upper()
        mv_usd = repo.convert_to_usd(mv_local, ccy)[0] if mv_local != 0.0 else float(h.get("market_value_usd") or 0.0)
        if mv_usd <= 0.0:
            continue
        cat_sec = f"{h.get('asset_category') or ''} {h.get('sector') or ''} {h.get('name') or ''}".lower()
        if any(k in cat_sec for k in ("fixed income", "bond", "treasury", "cash")):
            bond_usd += mv_usd
        else:
            eq_usd += mv_usd
    total = eq_usd + bond_usd
    if total <= 0.0:
        return 0.80, 0.20
    w_eq = eq_usd / total
    return w_eq, 1.0 - w_eq


def _compound_monthly_contributions(monthly_usd: float, annual_rate: float, months: int) -> float:
    if monthly_usd <= 0.0 or months <= 0:
        return 0.0
    r_m = annual_rate / 12.0
    if abs(r_m) < 1e-9:
        return monthly_usd * months
    return monthly_usd * (((1.0 + r_m) ** months - 1.0) / r_m)


def simulate_working_years_plan(
    repo: LedgerRepository,
    profile: UserProfile,
    *,
    monthly_surplus_usd: float,
    horizon_years: int = 10,
    extra_mortgage_usd: float = 0.0,
    emergency_fund_months: int = 6,
    swr_pct: float = 4.0,
    target_single_stock_pct: float = 10.0,
) -> dict[str, Any]:
    """Run deterministic working-years accumulation, mortgage-vs-invest, RSU diversification, and FI simulation."""
    surplus = _validate_finite("monthly_surplus_usd", monthly_surplus_usd, min_val=0.0)
    horizon = _validate_int("horizon_years", horizon_years, min_val=1, max_val=50)
    extra_mtg = _validate_finite("extra_mortgage_usd", extra_mortgage_usd, min_val=0.0)
    ef_months = _validate_int("emergency_fund_months", emergency_fund_months, min_val=0, max_val=36)
    swr = _validate_finite("swr_pct", swr_pct, min_val=1.0, max_val=10.0)
    target_stock_pct = _validate_finite("target_single_stock_pct", target_single_stock_pct, min_val=1.0, max_val=100.0)

    pa = profile.planning_assumptions
    current_age = int(pa.current_age)
    retirement_age = int(pa.retirement_age)
    base_year = date.today().year

    nw = compute_net_worth_summary(repo, currency="USD", persist_snapshot=False)
    re_data = get_real_estate_summary(repo, currency="USD")
    fx_rate = float(nw["fx_usd_per_eur"])
    warnings: list[str] = list(re_data.get("warnings") or [])

    current_investable_usd = max(0.0, float(nw["totals"]["brokers_usd"]))
    ef_current_usd = max(0.0, float(nw["totals"]["cash_usd"]))
    annual_spend_usd = float(pa.annual_spend_usd) + float(pa.annual_spend_eur) * fx_rate
    ef_target_usd = (annual_spend_usd / 12.0) * ef_months
    ef_gap_usd = max(0.0, ef_target_usd - ef_current_usd)

    rental_offset_annual_usd = float(re_data["summary"]["rental_annual_net_cashflow_usd"])
    net_portfolio_spend_usd = max(0.0, annual_spend_usd - rental_offset_annual_usd)
    fi_target_usd = net_portfolio_spend_usd / (swr / 100.0)

    w_eq, w_bond = _estimate_equity_bond_mix(repo)
    expected_real_return = w_eq * float(pa.expected_equity_return_real) + w_bond * float(pa.expected_bond_return_real)
    expected_nominal_return = (1.0 + expected_real_return) * (1.0 + float(pa.inflation_rate)) - 1.0

    years_to_ret = max(0, retirement_age - current_age)
    coast_fi_target_usd = (
        fi_target_usd / ((1.0 + expected_real_return) ** years_to_ret)
        if (1.0 + expected_real_return) > 0.01
        else fi_target_usd
    )

    # ── 1. Monthly Surplus Waterfall ──────────────────────────────────────
    remaining = surplus
    ef_alloc = min(remaining, ef_gap_usd / 12.0) if ef_gap_usd > 0.0 else 0.0
    remaining = max(0.0, remaining - ef_alloc)

    tax_adv_alloc = min(remaining, TAX_ADVANTAGED_MONTHLY_CAP_USD)
    remaining = max(0.0, remaining - tax_adv_alloc)

    extra_mtg_alloc = min(remaining, extra_mtg)
    remaining = max(0.0, remaining - extra_mtg_alloc)

    taxable_alloc = remaining

    if extra_mtg > extra_mtg_alloc + 0.01:
        warnings.append(
            f"Requested extra_mortgage_usd (${extra_mtg:,.0f}/mo) exceeds surplus remaining after emergency fund "
            f"and tax-advantaged caps; allocated ${extra_mtg_alloc:,.0f}/mo in waterfall."
        )

    def _share(val: float) -> float:
        return round((val / surplus * 100.0) if surplus > 0.0 else 0.0, 2)

    waterfall = [
        {
            "step": "emergency_fund",
            "label": "Emergency Fund Top-Up",
            "monthly_usd": round(ef_alloc, 2),
            "share_pct": _share(ef_alloc),
            "note": (
                f"Closes ${ef_gap_usd:,.0f} gap toward {ef_months}-month cash target (${ef_target_usd:,.0f})."
                if ef_gap_usd > 0.0
                else f"Fully funded ({ef_months}-month cash floor met at ${ef_current_usd:,.0f})."
            ),
        },
        {
            "step": "tax_advantaged_retirement",
            "label": "Tax-Advantaged Retirement (401k / IRA / Roth)",
            "monthly_usd": round(tax_adv_alloc, 2),
            "share_pct": _share(tax_adv_alloc),
            "note": f"Prioritizes tax-sheltered retirement caps (up to ${TAX_ADVANTAGED_MONTHLY_CAP_USD:,.0f}/mo).",
        },
        {
            "step": "taxable_index",
            "label": "Taxable / EU Index Allocation",
            "monthly_usd": round(taxable_alloc, 2),
            "share_pct": _share(taxable_alloc),
            "note": "Low-cost diversified ETFs in taxable brokerage (cash-only rebalancing).",
        },
        {
            "step": "extra_mortgage_paydown",
            "label": "Optional Extra Mortgage Principal",
            "monthly_usd": round(extra_mtg_alloc, 2),
            "share_pct": _share(extra_mtg_alloc),
            "note": (
                "Directed to highest-APR mortgage principal."
                if extra_mtg_alloc > 0.0
                else "No extra mortgage principal configured."
            ),
        },
    ]

    # ── 2. Matched-Horizon Mortgage Paydown vs. Invest Comparison ─────────
    all_mortgages: list[tuple[float, dict[str, Any], str]] = []
    for prop in [*re_data["primary_residences"], *re_data["rentals"]]:
        for m in prop.get("mortgages") or []:
            if float(m.get("principal_balance_usd") or 0.0) > 0.01:
                all_mortgages.append((float(m["interest_rate_pct"]), m, str(prop["name"])))
    all_mortgages.sort(key=lambda x: (-x[0], -float(x[1]["principal_balance_usd"])))

    if all_mortgages:
        top_apr, target_m, target_prop_name = all_mortgages[0]
        m_ccy = str(target_m["currency"]).upper()
        bal_local = float(target_m["principal_balance_local"])
        pi_local = float(target_m["monthly_pi_local"])

        ccy_usd_rate = repo.convert_to_usd(1.0, m_ccy)[0]
        extra_local = (extra_mtg / ccy_usd_rate) if ccy_usd_rate > 0.0 else extra_mtg
        pi_usd = pi_local * ccy_usd_rate

        base_amort = compute_amortization_schedule(bal_local, top_apr, pi_local)
        accel_amort = compute_amortization_schedule(bal_local, top_apr, pi_local + extra_local)
        if base_amort["amortizing"] and accel_amort["amortizing"] and extra_mtg > 0.0:
            months_shaved = max(0, int(base_amort["months_remaining"] or 0) - int(accel_amort["months_remaining"] or 0))
        else:
            months_shaved = 0

        # Compare identical monthly budget (pi_usd + extra_mtg) over exact matched horizon T = horizon * 12
        horizon_months = horizon * 12
        r_m = (top_apr / 100.0) / 12.0
        r_inv_m = expected_nominal_return / 12.0
        monthly_budget_usd = pi_usd + extra_mtg

        bal_a = bal_local
        bal_b = bal_local
        tot_int_a_local = 0.0
        tot_int_b_local = 0.0
        port_a = 0.0
        basis_a = 0.0
        port_b = 0.0
        basis_b = 0.0

        for _ in range(horizon_months):
            # Scenario A: Base P&I payment + invest extra_mtg (and any freed P&I if mortgage ends before T)
            if bal_a > 0.01:
                int_a = bal_a * r_m
                prin_a = min(bal_a, max(0.0, pi_local - int_a))
                paid_a_local = prin_a + int_a
                bal_a = max(0.0, bal_a - prin_a)
                tot_int_a_local += int_a
            else:
                paid_a_local = 0.0
            contrib_a = max(0.0, monthly_budget_usd - paid_a_local * ccy_usd_rate)
            port_a = port_a * (1.0 + r_inv_m) + contrib_a
            basis_a += contrib_a

            # Scenario B: Accelerated P&I + extra_local; reinvest freed cash through month T once paid off
            if bal_b > 0.01:
                int_b = bal_b * r_m
                prin_b = min(bal_b, max(0.0, (pi_local + extra_local) - int_b))
                paid_b_local = prin_b + int_b
                bal_b = max(0.0, bal_b - prin_b)
                tot_int_b_local += int_b
            else:
                paid_b_local = 0.0
            contrib_b = max(0.0, monthly_budget_usd - paid_b_local * ccy_usd_rate)
            port_b = port_b * (1.0 + r_inv_m) + contrib_b
            basis_b += contrib_b

        interest_saved_usd = max(0.0, (tot_int_a_local - tot_int_b_local) * ccy_usd_rate)
        port_a_after_tax = port_a - max(0.0, port_a - basis_a) * LTCG_TAX_RATE
        port_b_after_tax = port_b - max(0.0, port_b - basis_b) * LTCG_TAX_RATE
        nw_a = port_a_after_tax - bal_a * ccy_usd_rate
        nw_b = port_b_after_tax - bal_b * ccy_usd_rate
        net_invest_adv = nw_a - nw_b
        proj_invest_val = _compound_monthly_contributions(extra_mtg, expected_nominal_return, horizon_months)

        if extra_mtg <= 0.0:
            after_tax_exp_pct = expected_nominal_return * (1.0 - LTCG_TAX_RATE) * 100.0
            rec_msg = (
                f"Expected after-tax return (~{after_tax_exp_pct:.1f}% nominal) vs. highest mortgage APR ({top_apr:.2f}%): "
                + ("investing favors long-term wealth." if after_tax_exp_pct >= top_apr else "paying down mortgage offers strong guaranteed yield.")
            )
        elif net_invest_adv >= 0.0:
            rec_msg = (
                f"Investing ${extra_mtg:,.0f}/mo projects +${net_invest_adv:,.0f} higher after-tax net wealth than "
                f"paying down {target_prop_name} ({top_apr:.2f}% APR) over the matched {horizon}y horizon."
            )
        else:
            rec_msg = (
                f"Extra paydown on {target_prop_name} ({top_apr:.2f}% APR) saves ${interest_saved_usd:,.0f} interest "
                f"over {horizon}y (shaving {months_shaved} months total) and beats investing by ${abs(net_invest_adv):,.0f} after tax."
            )

        mortgage_vs_invest = {
            "target_mortgage_id": str(target_m["id"]),
            "property_name": target_prop_name,
            "mortgage_apr_pct": round(top_apr, 2),
            "extra_monthly_usd": round(extra_mtg, 2),
            "interest_saved_usd": round(interest_saved_usd, 2),
            "months_shaved": months_shaved,
            "projected_invest_value_usd": round(proj_invest_val, 2),
            "net_invest_advantage_usd": round(net_invest_adv, 2),
            "recommendation": rec_msg,
        }
    else:
        mortgage_vs_invest = {
            "target_mortgage_id": None,
            "property_name": None,
            "mortgage_apr_pct": 0.0,
            "extra_monthly_usd": round(extra_mtg, 2),
            "interest_saved_usd": 0.0,
            "months_shaved": 0,
            "projected_invest_value_usd": round(
                _compound_monthly_contributions(extra_mtg, expected_nominal_return, horizon * 12), 2
            ),
            "net_invest_advantage_usd": 0.0,
            "recommendation": "No active mortgages found in local ledger.",
        }

    # ── 3. RSU / Single-Stock Diversification Schedule (Read-Only) ────────
    holdings = repo.list_latest_holdings(primary_only=True)
    stock_agg: dict[str, dict[str, Any]] = {}
    for h in holdings:
        norm = str(h.get("normalized_ticker") or h.get("ticker") or "").strip().upper()
        if not norm:
            continue
        mer = h.get("expense_ratio_bps")
        is_single = (mer == 0.0) or (
            mer is None
            and norm not in BROAD_FUND_TICKERS
            and not norm.startswith(("CASH:", "MANUAL:", "TR-"))
        )
        if not is_single:
            continue
        ccy = str(h.get("currency") or "USD").upper()
        mv_local = float(h.get("market_value_local") or 0.0)
        mv_usd = repo.convert_to_usd(mv_local, ccy)[0] if mv_local != 0.0 else float(h.get("market_value_usd") or 0.0)
        cost_local = float(h.get("cost_basis_local") or 0.0)
        cost_usd = repo.convert_to_usd(cost_local, ccy)[0] if cost_local > 0.0 else 0.0
        entry = stock_agg.setdefault(
            norm,
            {"ticker": norm, "name": str(h.get("name") or norm), "value_usd": 0.0, "cost_usd": 0.0, "taxable_value_usd": 0.0},
        )
        entry["value_usd"] += max(0.0, mv_usd)
        entry["cost_usd"] += max(0.0, cost_usd)
        if str(h.get("tax_bucket") or "").lower() == "taxable":
            entry["taxable_value_usd"] += max(0.0, mv_usd)

    diversification_schedule: list[dict[str, Any]] = []
    if current_investable_usd > 0.0:
        for info in sorted(stock_agg.values(), key=lambda x: -x["value_usd"]):
            cur_weight = info["value_usd"] / current_investable_usd * 100.0
            if cur_weight <= target_stock_pct + 0.05:
                continue
            target_val = current_investable_usd * (target_stock_pct / 100.0)
            excess_val = max(0.0, info["value_usd"] - target_val)
            gain_ratio = max(0.0, (info["value_usd"] - info["cost_usd"]) / info["value_usd"]) if info["cost_usd"] > 0.0 else 0.35
            taxable_share = (info["taxable_value_usd"] / info["value_usd"]) if info["value_usd"] > 0.0 else 1.0

            n_tranches = min(max(2, int(math.ceil((cur_weight - target_stock_pct) / 5.0))), min(horizon, 5))
            annual_sell = excess_val / n_tranches
            rem_stock = info["value_usd"]
            tranches: list[dict[str, Any]] = []
            for idx in range(n_tranches):
                rem_stock = max(0.0, rem_stock - annual_sell)
                est_gain = annual_sell * taxable_share * gain_ratio
                est_tax = est_gain * LTCG_TAX_RATE
                post_weight = (rem_stock / current_investable_usd * 100.0) if current_investable_usd > 0.0 else 0.0
                tranches.append(
                    {
                        "year": base_year + idx,
                        "sell_usd": round(annual_sell, 2),
                        "est_ltcg_tax_usd": round(est_tax, 2),
                        "post_weight_pct": round(post_weight, 2),
                    }
                )
            diversification_schedule.append(
                {
                    "ticker": info["ticker"],
                    "name": info["name"],
                    "current_weight_pct": round(cur_weight, 2),
                    "target_weight_pct": round(target_stock_pct, 2),
                    "excess_value_usd": round(excess_val, 2),
                    "annual_tranches": tranches,
                }
            )

    # ── 4. FI / Coast-FI Trajectory ───────────────────────────────────────
    annual_invested_savings = 12.0 * (tax_adv_alloc + taxable_alloc)
    trajectory: list[dict[str, Any]] = []
    years_to_fi: int | None = None
    bal = current_investable_usd
    max_scan = max(horizon, 50)

    for y in range(max_scan + 1):
        if years_to_fi is None and (fi_target_usd <= 0.0 or bal >= fi_target_usd):
            years_to_fi = y
        if y <= horizon:
            prog = (bal / fi_target_usd * 100.0) if fi_target_usd > 0.0 else 100.0
            trajectory.append(
                {
                    "year": base_year + y,
                    "age": current_age + y,
                    "projected_portfolio_usd": round(bal, 2),
                    "fi_target_usd": round(fi_target_usd, 2),
                    "progress_pct": round(prog, 2),
                }
            )
        bal = bal * (1.0 + expected_real_return) + annual_invested_savings

    fi_age = (current_age + years_to_fi) if years_to_fi is not None else None

    return {
        "fx_usd_per_eur": round(fx_rate, 6),
        "inputs": {
            "monthly_surplus_usd": round(surplus, 2),
            "horizon_years": horizon,
            "extra_mortgage_usd": round(extra_mtg, 2),
            "emergency_fund_months": ef_months,
            "swr_pct": round(swr, 2),
            "target_single_stock_pct": round(target_stock_pct, 2),
            "expected_real_return_pct": round(expected_real_return * 100.0, 2),
        },
        "summary": {
            "current_investable_usd": round(current_investable_usd, 2),
            "monthly_surplus_usd": round(surplus, 2),
            "annual_spend_usd": round(annual_spend_usd, 2),
            "rental_offset_annual_usd": round(rental_offset_annual_usd, 2),
            "fi_target_usd": round(fi_target_usd, 2),
            "coast_fi_target_usd": round(coast_fi_target_usd, 2),
            "years_to_fi": years_to_fi,
            "fi_age": fi_age,
            "emergency_fund_target_usd": round(ef_target_usd, 2),
            "emergency_fund_current_usd": round(ef_current_usd, 2),
            "emergency_fund_gap_usd": round(ef_gap_usd, 2),
        },
        "waterfall": waterfall,
        "mortgage_vs_invest": mortgage_vs_invest,
        "diversification_schedule": diversification_schedule,
        "trajectory": trajectory,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
