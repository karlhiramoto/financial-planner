"""Deterministic Seeded Monte Carlo Retirement Drawdown & Cash-Flow Bridge Engine.

Implements exact specifications from `design/04-financial-engines.md#8`:
- Seeded `numpy.random.default_rng(seed)` correlated equity/bond real-return Monte Carlo
- Dual-currency living spend (`USD + EUR * stressed_FX`) with configurable FX stress (±50%)
- Dynamic income offsets: rental NOI automatically stepping UP in the exact year each
  rental mortgage pays off (`projected_payoff_date`), plus Social Security & EU Pension
- Three withdrawal strategies: `fixed_real`, `guardrails` (Guyton-Klinger ±20% WR -> ±10% spend),
  and `vpw` (Variable Percentage Withdrawal)
- IRS Uniform Lifetime Table RMDs starting at age 73 on `tax_deferred` balances +
  tax-bucket withdrawal sequencing (`RMDs -> taxable -> tax_deferred -> eu_pension -> tax_free`)
- Historical Sequence-of-Returns Stress Tests (1966 Stagflation, 2000 Dot-Com, 2008 GFC, 2022)
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Literal

import numpy as np

from ..db.repository import LedgerRepository
from ..profile import UserProfile
from ..util.currency import (
    SUPPORTED_DISPLAY_CURRENCIES,
    DisplayCurrency,
    format_fx_fallback_warning,
    resolve_display_currency,
)
from ..util.numbers import validate_finite as _validate_finite
from ..util.numbers import validate_int_range as _validate_int
from .accumulation import _estimate_equity_bond_mix
from .net_worth import compute_net_worth_summary
from .real_estate import get_real_estate_summary

VALID_STRATEGIES = {"fixed_real", "guardrails", "vpw"}
EQUITY_BOND_CORRELATION = 0.20
SWR_TARGET_TIERS: tuple[tuple[str, int], ...] = (
    ("Conservative", 95),
    ("Balanced", 90),
    ("Flexible", 85),
)

# IRS Uniform Lifetime Table divisors (SECURE 2.0, RMD starts age 73)
IRS_UNIFORM_LIFETIME_DIVISORS: dict[int, float] = {
    73: 26.5, 74: 25.5, 75: 24.6, 76: 23.7, 77: 22.9,
    78: 22.0, 79: 21.1, 80: 20.2, 81: 19.4, 82: 18.5,
    83: 17.7, 84: 16.8, 85: 16.0, 86: 15.2, 87: 14.4,
    88: 13.7, 89: 12.9, 90: 12.2, 91: 11.5, 92: 10.8,
    93: 10.1, 94: 9.5, 95: 8.9, 96: 8.4, 97: 7.8,
    98: 7.3, 99: 6.8, 100: 6.4, 101: 6.0, 102: 5.6,
    103: 5.2, 104: 4.9, 105: 4.6, 106: 4.3, 107: 4.1,
    108: 3.9, 109: 3.7, 110: 3.5,
}

# Canonical historical real annual return sequences (equity_real, bond_real)
HISTORICAL_STRESS_SEQUENCES: list[tuple[str, int, list[tuple[float, float]]]] = [
    (
        "1966 Stagflation",
        1966,
        [
            (-0.13, 0.00), (0.20, -0.05), (0.06, -0.03), (-0.13, -0.07), (-0.01, 0.07),
            (0.10, 0.08), (0.15, 0.02), (-0.21, -0.06), (-0.35, -0.07), (0.28, 0.01),
            (0.18, 0.10), (-0.13, -0.04), (-0.02, -0.07), (0.05, -0.10), (0.18, -0.11),
            (-0.13, -0.02), (0.16, 0.25), (0.18, 0.03), (0.02, 0.10), (0.27, 0.18),
        ],
    ),
    (
        "2000 Dot-Com Crash",
        2000,
        [
            (-0.12, 0.08), (-0.13, 0.07), (-0.24, 0.08), (0.26, 0.02), (0.07, 0.01),
            (0.01, -0.01), (0.13, 0.02), (0.01, 0.03), (-0.37, 0.05), (0.23, 0.03),
            (0.13, 0.05), (-0.01, 0.05), (0.14, 0.02), (0.30, -0.03), (0.13, 0.05),
            (0.01, 0.00), (0.10, 0.01), (0.19, 0.01), (-0.06, -0.02), (0.28, 0.06),
        ],
    ),
    (
        "2008 Global Financial Crisis",
        2008,
        [
            (-0.37, 0.05), (0.23, 0.03), (0.13, 0.05), (-0.01, 0.05), (0.14, 0.02),
            (0.30, -0.03), (0.13, 0.05), (0.01, 0.00), (0.10, 0.01), (0.19, 0.01),
            (-0.06, -0.02), (0.28, 0.06), (0.17, 0.06), (0.20, -0.08), (-0.23, -0.18),
            (0.22, 0.02), (0.21, -0.01), (0.06, 0.02), (0.06, 0.02), (0.06, 0.02),
        ],
    ),
    (
        "2022 Bond & Equity Drawdown",
        2022,
        [
            (-0.23, -0.18), (0.22, 0.02), (0.21, -0.01), (0.05, 0.01), (-0.08, -0.02),
            (0.09, 0.02), (0.07, 0.02), (0.04, 0.02), (-0.05, 0.01), (0.10, 0.02),
            (0.06, 0.02), (0.05, 0.02), (0.06, 0.02), (0.05, 0.02), (0.06, 0.02),
        ],
    ),
]

ADVISORY_DISCLAIMER = (
    "Monte Carlo retirement drawdown simulations, RMD projections, mortgage payoff step-ups, and historical "
    "stress tests are probabilistic planning estimates — not guarantees of future returns or licensed "
    "financial/tax advice. Consult a qualified financial planner or CPA before setting withdrawal policies."
)


def _rmd_divisor(age: int) -> float | None:
    if age < 73:
        return None
    if age in IRS_UNIFORM_LIFETIME_DIVISORS:
        return IRS_UNIFORM_LIFETIME_DIVISORS[age]
    return max(2.0, 3.5 - 0.1 * (age - 110))


def _vpw_rate(remaining_years: int, expected_return: float) -> float:
    """Exact start-of-year Variable Percentage Withdrawal (annuity-due) rate, bounded in (0, 1]."""
    n = max(1, remaining_years)
    r = max(0.01, expected_return)
    return min(1.0, r / ((1.0 + r) * (1.0 - (1.0 + r) ** (-n))))


def _simulate_single_path(
    *,
    init_buckets: np.ndarray,  # [taxable, tax_deferred, eu_pension, tax_free]
    returns: np.ndarray,       # shape (n_years,)
    ages: list[int],
    years: list[int],
    base_spend_usd: float,
    rental_net_by_year: list[float],
    pensions_by_year: list[float],
    payoff_notes_by_year: dict[int, str],
    strategy: str,
    mu_port: float,
    life_expectancy: int,
) -> tuple[list[float], list[dict[str, Any]], float, int | None]:
    """Run one deterministic retirement path (used for cashflow bridge and historical stress tests)."""
    taxable, tax_def, eu_pen, tax_free = [float(x) for x in init_buckets]
    start_port = taxable + tax_def + eu_pen + tax_free
    curr_spend = base_spend_usd
    init_w = max(0.0, base_spend_usd - rental_net_by_year[0] - pensions_by_year[0]) if ages else 0.0
    initial_wr = (init_w / start_port) if start_port > 0.0 else 0.04
    initial_wr = max(0.01, initial_wr)

    balances: list[float] = []
    bridge: list[dict[str, Any]] = []
    min_balance = start_port
    depletion_age: int | None = None

    for idx, (yr, age) in enumerate(zip(years, ages, strict=True)):
        port = taxable + tax_def + eu_pen + tax_free
        rental_net = rental_net_by_year[idx]
        pensions = pensions_by_year[idx]
        offsets = rental_net + pensions

        if strategy == "fixed_real":
            target_spend = base_spend_usd
        elif strategy == "guardrails":
            if idx > 0 and port > 0.0:
                curr_w = max(0.0, curr_spend - offsets)
                curr_wr = curr_w / port
                if curr_wr > initial_wr * 1.20:
                    curr_spend = max(base_spend_usd * 0.70, curr_spend * 0.90)
                elif curr_wr < initial_wr * 0.80:
                    curr_spend = min(base_spend_usd * 1.30, curr_spend * 1.10)
            target_spend = curr_spend
        else:  # vpw (horizon extends 1 year past life_expectancy so portfolio stays positive through final year)
            vpw_w = port * _vpw_rate(life_expectancy - age + 2, mu_port)
            target_spend = max(0.0, offsets + vpw_w)

        withdrawal_needed = max(0.0, target_spend - offsets)

        # 1. IRS RMD on tax_deferred starting at age 73
        div = _rmd_divisor(age)
        rmd = (tax_def / div) if (div is not None and tax_def > 0.0) else 0.0
        rmd = min(rmd, tax_def)
        tax_def -= rmd

        actual_drawn = rmd
        if rmd >= withdrawal_needed:
            # Reinvest excess RMD into taxable bucket
            taxable += rmd - withdrawal_needed
            rem_need = 0.0
        else:
            rem_need = withdrawal_needed - rmd

        # 2. Tax-bucket withdrawal sequencing: taxable -> tax_deferred -> eu_pension -> tax_free
        take_taxable = min(taxable, rem_need)
        taxable -= take_taxable
        rem_need -= take_taxable
        actual_drawn += take_taxable

        take_def = min(tax_def, rem_need)
        tax_def -= take_def
        rem_need -= take_def
        actual_drawn += take_def

        take_eu = min(eu_pen, rem_need)
        eu_pen -= take_eu
        rem_need -= take_eu
        actual_drawn += take_eu

        take_free = min(tax_free, rem_need)
        tax_free -= take_free
        rem_need -= take_free
        actual_drawn += take_free

        # 3. Apply annual real return
        growth = max(0.05, 1.0 + float(returns[idx]))
        taxable *= growth
        tax_def *= growth
        eu_pen *= growth
        tax_free *= growth

        end_port = taxable + tax_def + eu_pen + tax_free
        balances.append(end_port)
        if end_port < min_balance:
            min_balance = end_port
        if depletion_age is None and (end_port <= 0.01 or rem_need > 1.0):
            depletion_age = age

        bridge.append(
            {
                "year": yr,
                "age": age,
                "total_spend_usd": round(target_spend, 2),
                "rental_net_usd": round(rental_net, 2),
                "pensions_usd": round(pensions, 2),
                "rmd_usd": round(rmd, 2),
                "portfolio_withdrawal_usd": round(min(withdrawal_needed, actual_drawn), 2),
                "mortgage_payoff_note": payoff_notes_by_year.get(yr),
            }
        )

    return balances, bridge, min_balance, depletion_age


def _run_mc_vectorized(
    *,
    init_buckets: np.ndarray,
    port_returns: np.ndarray,
    ages: list[int],
    base_spend_usd: float,
    rental_net_by_year: list[float],
    pensions_by_year: list[float],
    strategy: str,
    mu_port: float,
    life_exp: int,
    record_matrix: bool = True,
) -> tuple[np.ndarray | None, np.ndarray]:
    """Run vectorized Monte Carlo drawdown paths over pre-sampled `port_returns`."""
    n_runs, n_years = port_returns.shape
    starting_portfolio_at_ret = float(init_buckets.sum())
    init_withdrawal = (
        max(0.0, base_spend_usd - rental_net_by_year[0] - pensions_by_year[0]) if ages else 0.0
    )

    taxable = np.full(n_runs, init_buckets[0], dtype=np.float64)
    tax_def = np.full(n_runs, init_buckets[1], dtype=np.float64)
    eu_pen = np.full(n_runs, init_buckets[2], dtype=np.float64)
    tax_free = np.full(n_runs, init_buckets[3], dtype=np.float64)
    curr_spend = np.full(n_runs, base_spend_usd, dtype=np.float64)
    initial_wr = max(0.01, (init_withdrawal / starting_portfolio_at_ret) if starting_portfolio_at_ret > 0.0 else 0.04)

    bal_matrix = np.zeros((n_runs, n_years), dtype=np.float64) if record_matrix else None
    survived_mask = np.ones(n_runs, dtype=bool)

    for idx, age in enumerate(ages):
        port = taxable + tax_def + eu_pen + tax_free
        offsets = rental_net_by_year[idx] + pensions_by_year[idx]

        target_spend: np.ndarray[Any, np.dtype[np.float64]]
        if strategy == "fixed_real":
            target_spend = np.full(n_runs, base_spend_usd, dtype=np.float64)
        elif strategy == "guardrails":
            if idx > 0:
                pos = port > 0.0
                curr_wr = np.zeros(n_runs, dtype=np.float64)
                curr_wr[pos] = np.maximum(0.0, curr_spend[pos] - offsets) / port[pos]
                cut = pos & (curr_wr > initial_wr * 1.20)
                raise_ = pos & (curr_wr < initial_wr * 0.80)
                curr_spend[cut] = np.maximum(base_spend_usd * 0.70, curr_spend[cut] * 0.90)
                curr_spend[raise_] = np.minimum(base_spend_usd * 1.30, curr_spend[raise_] * 1.10)
            target_spend = curr_spend
        else:  # vpw
            rate = _vpw_rate(life_exp - age + 2, mu_port)
            target_spend = np.maximum(0.0, offsets + port * rate)

        w_need = np.maximum(0.0, target_spend - offsets)

        # IRS Uniform Lifetime Table RMD starting at age 73
        div = _rmd_divisor(age)
        if div is not None:
            rmd = np.minimum(tax_def, np.maximum(0.0, tax_def / div))
            tax_def -= rmd
        else:
            rmd = np.zeros(n_runs, dtype=np.float64)

        excess_rmd = np.maximum(0.0, rmd - w_need)
        taxable += excess_rmd
        rem = np.maximum(0.0, w_need - rmd)

        # Sequential tax-bucket withdrawal: taxable -> tax_deferred -> eu_pension -> tax_free
        t_draw = np.minimum(taxable, rem)
        taxable -= t_draw
        rem -= t_draw

        d_draw = np.minimum(tax_def, rem)
        tax_def -= d_draw
        rem -= d_draw

        e_draw = np.minimum(eu_pen, rem)
        eu_pen -= e_draw
        rem -= e_draw

        f_draw = np.minimum(tax_free, rem)
        tax_free -= f_draw
        rem -= f_draw

        growth = np.maximum(0.05, 1.0 + port_returns[:, idx])
        taxable *= growth
        tax_def *= growth
        eu_pen *= growth
        tax_free *= growth

        end_port = taxable + tax_def + eu_pen + tax_free
        if bal_matrix is not None:
            bal_matrix[:, idx] = end_port
        survived_mask &= (rem <= 1.0) & (end_port > 0.01)

    return bal_matrix, survived_mask


def _compute_safe_withdrawal_guide(
    *,
    init_buckets: np.ndarray,
    port_returns: np.ndarray,
    ages: list[int],
    ret_age: int,
    life_exp: int,
    mu_port: float,
    strategy: str,
    spend_ccy: str,
    spend_fx_stressed: float,
    rental_net_by_year: list[float],
    pensions_by_year: list[float],
) -> dict[str, Any]:
    """Solve deterministic sustainable annual spend & safe initial withdrawal rates on the shared MC matrix.

    Intentionally independent of the current `annual_spend` input so applying a suggested tier
    reproduces identical solved tiers (strict idempotency).
    """
    starting_portfolio_at_ret = float(init_buckets.sum())
    offsets_0 = (rental_net_by_year[0] + pensions_by_year[0]) if ages else 0.0

    if strategy == "vpw":
        vpw_y1_rate = _vpw_rate(life_exp - ret_age + 2, mu_port)
        vpw_y1_raw_w_usd = starting_portfolio_at_ret * vpw_y1_rate
        vpw_y1_total_usd = max(0.0, offsets_0 + vpw_y1_raw_w_usd)
        # Match `cashflow_bridge[0]["portfolio_withdrawal_usd"]`, including negative rental offsets
        vpw_y1_w_usd = min(starting_portfolio_at_ret, max(0.0, vpw_y1_total_usd - offsets_0))
        vpw_y1_w_ccy = (vpw_y1_w_usd / spend_fx_stressed) if spend_fx_stressed > 1e-9 else 0.0
        vpw_y1_total_ccy = (vpw_y1_total_usd / spend_fx_stressed) if spend_fx_stressed > 1e-9 else 0.0
        dec = 0 if spend_ccy == "JPY" else 2
        return {
            "mode": "dynamic_vpw",
            "spend_currency": spend_ccy,
            "vpw_initial_rate_pct": round(vpw_y1_rate * 100.0, 2) if starting_portfolio_at_ret > 0.0 else 0.0,
            "vpw_year1_withdrawal_usd": round(vpw_y1_w_usd, 2),
            "vpw_year1_withdrawal_in_spend_ccy": round(vpw_y1_w_ccy, dec),
            "vpw_year1_total_spend_usd": round(vpw_y1_total_usd, 2),
            "vpw_year1_total_spend_in_spend_ccy": round(vpw_y1_total_ccy, dec),
            "tiers": [],
        }

    def _empty_tier(label: str, target_pct: int) -> dict[str, Any]:
        return {
            "label": label,
            "target_success_pct": target_pct,
            "achievable": False,
            "safe_annual_spend_usd": None,
            "safe_annual_spend_in_spend_ccy": None,
            "safe_initial_withdrawal_usd": None,
            "safe_initial_withdrawal_rate_pct": None,
            "achieved_success_pct": None,
        }

    if starting_portfolio_at_ret <= 0.0 or spend_fx_stressed <= 1e-9 or not ages:
        return {
            "mode": "target_success",
            "spend_currency": spend_ccy,
            "tiers": [_empty_tier(label, target_pct) for label, target_pct in SWR_TARGET_TIERS],
        }

    def _eval_survival_pct(spend_usd: float) -> float:
        _, mask = _run_mc_vectorized(
            init_buckets=init_buckets,
            port_returns=port_returns,
            ages=ages,
            base_spend_usd=spend_usd,
            rental_net_by_year=rental_net_by_year,
            pensions_by_year=pensions_by_year,
            strategy=strategy,
            mu_port=mu_port,
            life_exp=life_exp,
            record_matrix=False,
        )
        return float(np.mean(mask) * 100.0)

    prob_at_zero = _eval_survival_pct(0.0)
    max_offsets = max((r + p for r, p in zip(rental_net_by_year, pensions_by_year, strict=True)), default=0.0)
    # Solve in descending target order (95% -> 90% -> 85%) tracking exact integer `prev_lo_ccy`
    # so float-division rounding can never violate `95% <= 90% <= 85%` monotonicity.
    prev_lo_ccy = 0
    prev_lo_usd = 0.0
    prev_lo_valid = False
    tol_usd = max(0.5, 0.5 * spend_fx_stressed)
    ccy_unit = max(1, round(1.0 / spend_fx_stressed))
    tiers: list[dict[str, Any]] = []

    for label, target_pct in SWR_TARGET_TIERS:
        target = float(target_pct)
        if prob_at_zero < target:
            tiers.append(_empty_tier(label, target_pct))
            continue

        min_ccy = prev_lo_ccy if prev_lo_valid else 0
        hi_cap_usd = min(1e11 * spend_fx_stressed, max(1e9, starting_portfolio_at_ret * 2.0 + max(0.0, max_offsets) * 2.0))
        lo = prev_lo_usd if prev_lo_valid else 0.0
        hi = min(
            hi_cap_usd,
            max(
                lo * 1.25 + 10_000.0,
                starting_portfolio_at_ret * 0.20 + max(0.0, max_offsets),
                50_000.0,
            ),
        )
        hi_prob = _eval_survival_pct(hi)
        for _ in range(25):
            if hi_prob < target or hi >= hi_cap_usd:
                break
            lo = hi
            hi = min(hi * 2.0, hi_cap_usd)
            hi_prob = _eval_survival_pct(hi)

        if hi_prob >= target:
            lo = hi
        else:
            for _ in range(28):
                if hi - lo <= tol_usd:
                    break
                mid = 0.5 * (lo + hi)
                if _eval_survival_pct(mid) >= target:
                    lo = mid
                else:
                    hi = mid

        # Floor to whole currency unit clamped below by `min_ccy` so Apply guarantees >= target_success_pct
        # and exact IEEE-754 non-USD divisions never drop 1 unit below a prior tier.
        floored_ccy = max(min_ccy, min(100_000_000_000, math.floor(lo / spend_fx_stressed)))
        applied_usd = float(floored_ccy) * spend_fx_stressed
        achieved_pct = _eval_survival_pct(applied_usd)

        # Guard rare Guyton-Klinger threshold discreteness if flooring crossed a guardrail step.
        if achieved_pct < target:
            span = max(0, floored_ccy - min_ccy)
            raw_steps = [
                1, 2, 5, 10, 25, 100,
                ccy_unit, 2 * ccy_unit, 5 * ccy_unit, 10 * ccy_unit, 25 * ccy_unit, 100 * ccy_unit,
                int(span * 0.01), int(span * 0.05), int(span * 0.15),
            ]
            step_candidates = sorted({s for s in raw_steps if 0 < s <= span})
            for step in step_candidates:
                cand_ccy = max(min_ccy, floored_ccy - step)
                cand_usd = float(cand_ccy) * spend_fx_stressed
                cand_pct = _eval_survival_pct(cand_usd)
                if cand_pct >= target:
                    floored_ccy = cand_ccy
                    applied_usd = cand_usd
                    achieved_pct = cand_pct
                    break
            else:
                if prev_lo_valid:
                    prev_usd = float(prev_lo_ccy) * spend_fx_stressed
                    prev_pct = _eval_survival_pct(prev_usd)
                    if prev_pct >= target:
                        floored_ccy = prev_lo_ccy
                        applied_usd = prev_usd
                        achieved_pct = prev_pct
                if achieved_pct < target:
                    floored_ccy = 0
                    applied_usd = 0.0
                    achieved_pct = prob_at_zero

        prev_lo_ccy = floored_ccy
        prev_lo_usd = applied_usd
        prev_lo_valid = True

        safe_init_w_usd = max(0.0, applied_usd - offsets_0)
        safe_init_wr_pct = (safe_init_w_usd / starting_portfolio_at_ret) * 100.0
        tiers.append(
            {
                "label": label,
                "target_success_pct": target_pct,
                "achievable": True,
                "safe_annual_spend_usd": round(applied_usd, 2),
                "safe_annual_spend_in_spend_ccy": float(floored_ccy),
                "safe_initial_withdrawal_usd": round(safe_init_w_usd, 2),
                "safe_initial_withdrawal_rate_pct": round(safe_init_wr_pct, 2),
                "achieved_success_pct": round(achieved_pct, 2),
            }
        )

    return {
        "mode": "target_success",
        "spend_currency": spend_ccy,
        "tiers": tiers,
    }


def parse_drawdown_spend_inputs(
    *,
    annual_spend: Any = None,
    annual_spend_currency: Any = None,
    annual_spend_usd: Any = None,
    annual_spend_eur: Any = None,
    default_annual_spend: float,
    default_annual_spend_currency: str,
    allow_numeric_strings: bool = False,
) -> tuple[bool, float, str, float | None, float | None]:
    """Validate unified (`annual_spend`/`annual_spend_currency`) vs. legacy (`annual_spend_usd`/`annual_spend_eur`) inputs.

    Returns ``(has_legacy_arg, spend_amount, spend_ccy, legacy_spend_usd, legacy_spend_eur)``.
    Shared by ``simulate_retirement_drawdown`` and ``tools/dashboard.py`` to prevent validation drift.
    """
    has_unified_arg = annual_spend is not None or annual_spend_currency is not None
    has_legacy_arg = annual_spend_usd is not None or annual_spend_eur is not None
    if has_unified_arg and has_legacy_arg:
        raise ValueError(
            "Pass either annual_spend/annual_spend_currency OR legacy annual_spend_usd/annual_spend_eur, not both."
        )

    def _coerce(name: str, raw: Any, default: float) -> float:
        if raw is None:
            val: Any = default
        elif allow_numeric_strings and isinstance(raw, str):
            try:
                val = float(raw)
            except ValueError as exc:
                raise ValueError(f"{name} must be a valid number.") from exc
        else:
            val = raw
        return _validate_finite(name, val, min_val=0.0, max_val=1e11)

    if has_legacy_arg:
        legacy_spend_usd = _coerce("annual_spend_usd", annual_spend_usd, 0.0)
        legacy_spend_eur = _coerce("annual_spend_eur", annual_spend_eur, 0.0)
        spend_ccy = "EUR" if (legacy_spend_usd == 0.0 and legacy_spend_eur > 0.0) else "USD"
        return True, 0.0, spend_ccy, legacy_spend_usd, legacy_spend_eur

    spend_amount = _coerce("annual_spend", annual_spend, default_annual_spend)
    if annual_spend_currency is None:
        spend_ccy = resolve_display_currency(default_annual_spend_currency)
    elif isinstance(annual_spend_currency, str):
        stripped_ccy = annual_spend_currency.strip()
        spend_ccy = resolve_display_currency(stripped_ccy if stripped_ccy else default_annual_spend_currency)
    else:
        raise ValueError(f"annual_spend_currency must be one of {sorted(SUPPORTED_DISPLAY_CURRENCIES)}.")
    return False, spend_amount, spend_ccy, None, None


def simulate_retirement_drawdown(
    repo: LedgerRepository,
    profile: UserProfile,
    *,
    retirement_age: int | None = None,
    life_expectancy: int | None = None,
    annual_spend: float | None = None,
    annual_spend_currency: DisplayCurrency | str | None = None,
    annual_spend_usd: float | None = None,
    annual_spend_eur: float | None = None,
    strategy: Literal["fixed_real", "guardrails", "vpw"] = "guardrails",
    runs: int = 2000,
    seed: int = 42,
    expected_real_return: float | None = None,
    fx_stress_pct: float = 0.0,
) -> dict[str, Any]:
    """Run seeded Monte Carlo retirement drawdown simulation with mortgage payoffs, RMDs, and stress tests."""
    pa = profile.planning_assumptions
    current_age = pa.effective_current_age()
    rollover_warning: str | None = None
    if retirement_age is not None:
        ret_age = _validate_int("retirement_age", retirement_age, min_val=18, max_val=119)
    else:
        ret_age = int(pa.retirement_age)
        if ret_age < current_age:
            rollover_warning = (
                f"Saved retirement_age ({ret_age}) is below effective current_age ({current_age}); "
                f"modeling immediate retirement starting at age {current_age}."
            )
            ret_age = current_age
    life_exp = (
        _validate_int("life_expectancy", life_expectancy, min_val=19, max_val=120)
        if life_expectancy is not None
        else _validate_int("life_expectancy", int(pa.life_expectancy), min_val=19, max_val=120)
    )

    if current_age < 18 or current_age > ret_age:
        raise ValueError(f"retirement_age ({ret_age}) must be >= current_age ({current_age}).")
    if ret_age >= life_exp:
        raise ValueError(f"life_expectancy ({life_exp}) must be strictly greater than retirement_age ({ret_age}).")

    has_legacy_arg, spend_amount, spend_ccy, legacy_spend_usd, legacy_spend_eur = parse_drawdown_spend_inputs(
        annual_spend=annual_spend,
        annual_spend_currency=annual_spend_currency,
        annual_spend_usd=annual_spend_usd,
        annual_spend_eur=annual_spend_eur,
        default_annual_spend=float(pa.annual_spend),
        default_annual_spend_currency=pa.annual_spend_currency,
    )

    if strategy not in VALID_STRATEGIES:
        raise ValueError(f"Unsupported strategy '{strategy}'. Expected one of {sorted(VALID_STRATEGIES)}.")
    n_runs = _validate_int("runs", runs, min_val=100, max_val=10000)
    seed_val = _validate_int("seed", seed, min_val=0, max_val=2**31 - 1)
    fx_stress = _validate_finite("fx_stress_pct", fx_stress_pct, min_val=-50.0, max_val=50.0)
    custom_ret = (
        _validate_finite("expected_real_return", expected_real_return, min_val=-0.10, max_val=0.25)
        if expected_real_return is not None
        else None
    )

    nw = compute_net_worth_summary(repo, currency="USD", persist_snapshot=False)
    re_data = get_real_estate_summary(repo, currency="USD")
    fx_rates_usd, fx_as_of_by_ccy = repo.get_display_fx_rates()
    warnings: list[str] = list(re_data.get("warnings") or [])
    if rollover_warning:
        warnings.append(rollover_warning)

    if not has_legacy_arg and annual_spend is None and spend_ccy != pa.annual_spend_currency:
        src_ccy = pa.annual_spend_currency
        src_fx = fx_rates_usd.get(src_ccy, 1.0)
        dst_fx = fx_rates_usd.get(spend_ccy, 1.0)
        if src_ccy != "USD" and fx_as_of_by_ccy.get(src_ccy) == "fallback":
            src_warn = format_fx_fallback_warning(src_ccy, src_fx, subject="retirement spend")
            if src_warn not in warnings:
                warnings.append(src_warn)
        if dst_fx > 1e-9:
            converted = (spend_amount * src_fx) / dst_fx
            spend_amount = _validate_finite(
                "annual_spend",
                round(converted, 0 if spend_ccy == "JPY" else 2),
                min_val=0.0,
                max_val=1e11,
            )

    base_fx = float(nw["fx_usd_per_eur"])
    fx_scale = 1.0 + fx_stress / 100.0
    fx_stressed = base_fx * fx_scale
    spend_fx_usd = fx_rates_usd.get(spend_ccy, 1.0)
    if spend_ccy != "USD" and fx_as_of_by_ccy.get(spend_ccy) == "fallback":
        warnings.append(format_fx_fallback_warning(spend_ccy, spend_fx_usd, subject="retirement spend"))
    spend_fx_stressed = (spend_fx_usd * fx_scale) if spend_ccy != "USD" else 1.0

    # Portfolio asset mix & expected real return / volatility
    w_eq, w_bond = _estimate_equity_bond_mix(repo)
    mu_eq = float(pa.expected_equity_return_real)
    mu_bond = float(pa.expected_bond_return_real)
    sig_eq = float(pa.equity_volatility)
    sig_bond = float(pa.bond_volatility)
    mu_port = custom_ret if custom_ret is not None else (w_eq * mu_eq + w_bond * mu_bond)

    # Current tax-bucket balances compounded deterministically to retirement_age
    buckets_now = nw.get("tax_buckets_usd") or {}
    raw_buckets = np.array(
        [
            max(0.0, float(buckets_now.get("taxable", 0.0))),
            max(0.0, float(buckets_now.get("tax_deferred", 0.0))),
            max(0.0, float(buckets_now.get("eu_pension", 0.0))),
            max(0.0, float(buckets_now.get("tax_free", 0.0))),
        ],
        dtype=np.float64,
    )
    # Include investable total if brokerage buckets are empty
    investable_fallback_usd = float(nw["totals"]["brokers_usd"]) + float(nw["totals"].get("retirement_usd", 0.0))
    if raw_buckets.sum() <= 0.0 and investable_fallback_usd > 0.0:
        raw_buckets[0] = investable_fallback_usd

    years_to_ret = max(0, ret_age - current_age)
    pre_ret_growth = (1.0 + mu_port) ** years_to_ret
    init_buckets = raw_buckets * pre_ret_growth
    starting_portfolio_at_ret = float(init_buckets.sum())

    base_year = date.today().year
    ret_start_year = base_year + years_to_ret
    n_years = life_exp - ret_age + 1
    years = [ret_start_year + i for i in range(n_years)]
    ages = [ret_age + i for i in range(n_years)]

    # ── Dynamic Rental Net Cash Flow + Mortgage Payoff Inflection Points ──
    mortgage_payoff_events: list[dict[str, Any]] = []
    rental_stepups_by_year: dict[int, float] = {}
    payoff_notes_by_year: dict[int, str] = {}

    base_rental_net_usd = 0.0
    for prop in re_data["rentals"]:
        p_ccy = str(prop["currency"]).upper()
        ccy_factor = fx_scale if p_ccy != "USD" else 1.0
        base_rental_net_usd += float(prop["annual_net_cashflow_usd"]) * ccy_factor
        for m in prop.get("mortgages") or []:
            # Skip paid-off or non-amortizing mortgages so we never emit phantom payoff step-ups
            if float(m.get("principal_balance_usd") or 0.0) <= 0.01:
                continue
            if m.get("months_remaining") == 0 or m.get("amortizing") is False:
                continue
            payoff_str = m.get("projected_payoff_date") or m.get("maturity_date")
            if not payoff_str:
                continue
            try:
                payoff_yr = int(str(payoff_str)[:4])
            except ValueError:
                continue
            m_ccy = str(m.get("currency") or p_ccy).upper()
            m_factor = fx_scale if m_ccy != "USD" else 1.0
            stepup_usd = 12.0 * float(m.get("monthly_pi_usd") or 0.0) * m_factor
            if stepup_usd <= 0.0:
                continue
            mortgage_payoff_events.append(
                {
                    "property_name": str(prop["name"]),
                    "property_role": str(prop["property_role"]),
                    "payoff_year": payoff_yr,
                    "annual_cashflow_stepup_usd": round(stepup_usd, 2),
                }
            )
            rental_stepups_by_year[payoff_yr] = rental_stepups_by_year.get(payoff_yr, 0.0) + stepup_usd
            note = f"{prop['name']} mortgage paid off (+${stepup_usd:,.0f}/yr rental cash flow)"
            payoff_notes_by_year[payoff_yr] = (
                f"{payoff_notes_by_year[payoff_yr]}; {note}" if payoff_yr in payoff_notes_by_year else note
            )

    for prop in re_data["primary_residences"]:
        p_ccy = str(prop["currency"]).upper()
        for m in prop.get("mortgages") or []:
            if float(m.get("principal_balance_usd") or 0.0) <= 0.01:
                continue
            if m.get("months_remaining") == 0 or m.get("amortizing") is False:
                continue
            payoff_str = m.get("projected_payoff_date") or m.get("maturity_date")
            if not payoff_str:
                continue
            try:
                payoff_yr = int(str(payoff_str)[:4])
            except ValueError:
                continue
            m_ccy = str(m.get("currency") or p_ccy).upper()
            m_factor = fx_scale if m_ccy != "USD" else 1.0
            stepup_usd = 12.0 * float(m.get("monthly_pi_usd") or 0.0) * m_factor
            if stepup_usd <= 0.0:
                continue
            mortgage_payoff_events.append(
                {
                    "property_name": str(prop["name"]),
                    "property_role": "primary_residence",
                    "payoff_year": payoff_yr,
                    "annual_cashflow_stepup_usd": round(stepup_usd, 2),
                }
            )
            note = f"{prop['name']} primary mortgage paid off (-${stepup_usd:,.0f}/yr housing debt service)"
            payoff_notes_by_year[payoff_yr] = (
                f"{payoff_notes_by_year[payoff_yr]}; {note}" if payoff_yr in payoff_notes_by_year else note
            )

    mortgage_payoff_events.sort(key=lambda e: (e["payoff_year"], e["property_name"]))

    rental_net_by_year: list[float] = []
    pensions_by_year: list[float] = []
    for yr, age in zip(years, ages, strict=True):
        cum_stepup = sum(amt for p_yr, amt in rental_stepups_by_year.items() if p_yr <= yr)
        rental_net_by_year.append(base_rental_net_usd + cum_stepup)

        pen = 0.0
        if age >= int(pa.social_security_age):
            pen += float(pa.social_security_annual_usd)
        if age >= int(pa.eu_pension_age):
            pen += float(pa.eu_pension_annual_eur) * fx_stressed
        pensions_by_year.append(pen)

    if has_legacy_arg and legacy_spend_usd is not None and legacy_spend_eur is not None:
        base_spend_usd = legacy_spend_usd + legacy_spend_eur * fx_stressed
        if spend_ccy == "EUR":
            spend_amount = legacy_spend_eur
        else:
            spend_amount = legacy_spend_usd + legacy_spend_eur * base_fx
    else:
        base_spend_usd = spend_amount * spend_fx_stressed
    if strategy == "vpw":
        vpw_y1_rate = _vpw_rate(life_exp - ret_age + 2, mu_port)
        initial_wr_pct = (vpw_y1_rate * 100.0) if starting_portfolio_at_ret > 0.0 else 0.0
    else:
        init_withdrawal = max(0.0, base_spend_usd - rental_net_by_year[0] - pensions_by_year[0])
        initial_wr_pct = (init_withdrawal / starting_portfolio_at_ret * 100.0) if starting_portfolio_at_ret > 0.0 else 0.0

    # ── Seeded Correlated Monte Carlo (Vectorized across `n_runs`) ────────
    rng = np.random.default_rng(seed_val)
    cov = np.array(
        [
            [sig_eq * sig_eq, EQUITY_BOND_CORRELATION * sig_eq * sig_bond],
            [EQUITY_BOND_CORRELATION * sig_eq * sig_bond, sig_bond * sig_bond],
        ],
        dtype=np.float64,
    )
    if custom_ret is not None:
        base_blend = w_eq * mu_eq + w_bond * mu_bond
        shift = custom_ret - base_blend
        means = np.array([mu_eq + shift, mu_bond + shift], dtype=np.float64)
    else:
        means = np.array([mu_eq, mu_bond], dtype=np.float64)

    draws = rng.multivariate_normal(means, cov, size=(n_runs, n_years))
    port_returns = np.clip(w_eq * draws[:, :, 0] + w_bond * draws[:, :, 1], -0.85, 2.0)

    bal_matrix, survived_mask = _run_mc_vectorized(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        base_spend_usd=base_spend_usd,
        rental_net_by_year=rental_net_by_year,
        pensions_by_year=pensions_by_year,
        strategy=strategy,
        mu_port=mu_port,
        life_exp=life_exp,
        record_matrix=True,
    )
    if bal_matrix is None:
        raise RuntimeError("Expected Monte Carlo balance matrix when record_matrix=True.")

    ending_vals = bal_matrix[:, -1]
    success_prob = float(np.mean(survived_mask) * 100.0)
    p10_end, p50_end, p90_end = [float(x) for x in np.percentile(ending_vals, [10, 50, 90])]

    safe_withdrawal_guide = _compute_safe_withdrawal_guide(
        init_buckets=init_buckets,
        port_returns=port_returns,
        ages=ages,
        ret_age=ret_age,
        life_exp=life_exp,
        mu_port=mu_port,
        strategy=strategy,
        spend_ccy=spend_ccy,
        spend_fx_stressed=spend_fx_stressed,
        rental_net_by_year=rental_net_by_year,
        pensions_by_year=pensions_by_year,
    )

    trajectories: list[dict[str, Any]] = []
    for idx, (yr, age) in enumerate(zip(years, ages, strict=True)):
        p10, p25, p50, p75, p90 = [float(x) for x in np.percentile(bal_matrix[:, idx], [10, 25, 50, 75, 90])]
        trajectories.append(
            {
                "year": yr,
                "age": age,
                "p10_usd": round(p10, 2),
                "p25_usd": round(p25, 2),
                "p50_usd": round(p50, 2),
                "p75_usd": round(p75, 2),
                "p90_usd": round(p90, 2),
            }
        )

    # Deterministic median-return yearly cashflow bridge
    det_returns = np.full(n_years, mu_port, dtype=np.float64)
    _, cashflow_bridge, _, _ = _simulate_single_path(
        init_buckets=init_buckets,
        returns=det_returns,
        ages=ages,
        years=years,
        base_spend_usd=base_spend_usd,
        rental_net_by_year=rental_net_by_year,
        pensions_by_year=pensions_by_year,
        payoff_notes_by_year=payoff_notes_by_year,
        strategy=strategy,
        mu_port=mu_port,
        life_expectancy=life_exp,
    )

    # Historical Sequence-of-Returns Stress Tests
    historical_stress: list[dict[str, Any]] = []
    for scenario_name, start_yr, seq in HISTORICAL_STRESS_SEQUENCES:
        seq_returns = np.full(n_years, mu_port, dtype=np.float64)
        for i in range(min(n_years, len(seq))):
            eq_r, bond_r = seq[i]
            seq_returns[i] = w_eq * eq_r + w_bond * bond_r
        path_bals, _, min_bal, dep_age = _simulate_single_path(
            init_buckets=init_buckets,
            returns=seq_returns,
            ages=ages,
            years=years,
            base_spend_usd=base_spend_usd,
            rental_net_by_year=rental_net_by_year,
            pensions_by_year=pensions_by_year,
            payoff_notes_by_year=payoff_notes_by_year,
            strategy=strategy,
            mu_port=mu_port,
            life_expectancy=life_exp,
        )
        end_b = path_bals[-1] if path_bals else 0.0
        historical_stress.append(
            {
                "scenario": scenario_name,
                "start_year": start_yr,
                "survived": bool(dep_age is None and end_b > 0.01),
                "ending_balance_usd": round(end_b, 2),
                "min_balance_usd": round(min_bal, 2),
                "depletion_age": dep_age,
            }
        )

    if starting_portfolio_at_ret <= 0.0:
        warnings.append("Starting investable portfolio is $0; sync broker accounts or load demo data to model drawdown.")

    return {
        "fx_usd_per_eur": round(base_fx, 6),
        "fx_rates_usd": fx_rates_usd,
        "inputs": {
            "current_age": current_age,
            "birth_date": pa.birth_date,
            "retirement_age": ret_age,
            "life_expectancy": life_exp,
            "annual_spend": round(spend_amount, 2),
            "annual_spend_currency": spend_ccy,
            "total_annual_spend_usd": round(base_spend_usd, 2),
            "strategy": strategy,
            "runs": n_runs,
            "seed": seed_val,
            "expected_real_return_pct": round(mu_port * 100.0, 2),
            "fx_stress_pct": round(fx_stress, 2),
        },
        "summary": {
            "success_probability_pct": round(success_prob, 2),
            "median_ending_balance_usd": round(p50_end, 2),
            "p10_ending_balance_usd": round(p10_end, 2),
            "p90_ending_balance_usd": round(p90_end, 2),
            "starting_portfolio_at_retirement_usd": round(starting_portfolio_at_ret, 2),
            "initial_withdrawal_rate_pct": round(initial_wr_pct, 2),
            "fx_usd_per_eur_stressed": round(fx_stressed, 6),
            "spend_fx_currency": spend_ccy,
            "spend_fx_usd_rate": round(spend_fx_usd, 8),
            "spend_fx_usd_stressed": round(spend_fx_stressed, 8),
            "mortgage_payoff_events": mortgage_payoff_events,
        },
        "safe_withdrawal_guide": safe_withdrawal_guide,
        "trajectories": trajectories,
        "cashflow_bridge": cashflow_bridge,
        "historical_stress": historical_stress,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
