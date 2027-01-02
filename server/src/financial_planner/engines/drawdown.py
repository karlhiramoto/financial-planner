"""Deterministic Seeded Monte Carlo Retirement Drawdown & Cash-Flow Bridge Engine.

Implements exact specifications from `design/04-financial-engines.md#8`:
- Seeded `numpy.random.default_rng(seed)` correlated equity/bond real-return Monte Carlo
- Dual-currency living spend with configurable FX stress (±50%)
- Stabilized rental property projections (vacancy, maintenance/repairs, CapEx, optional
  management-fee fallback, real rent growth) with exact mortgage payoff step-ups
- 6-category account & cost-basis partitioning (Taxable Brokerage, Cash, Private Pensions,
  Govt Pension, Rental Properties, Other Investments)
- Closed-form after-tax withdrawal gross-up (effective income tax + capital gains tax on
  tracked embedded gain ratios) and IRS Uniform Lifetime Table RMDs starting at age 73
- Three withdrawal strategies: `fixed_real`, `guardrails` (Guyton-Klinger ±20% WR -> ±10% spend),
  and `vpw` (Variable Percentage Withdrawal)
- Historical Sequence-of-Returns Stress Tests (1966 Stagflation, 2000 Dot-Com, 2008 GFC, 2022)
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Literal

import numpy as np

from ..db.enums import (
    CREDIT_CARD_TYPES,
    DEFAULT_TAX_BUCKET_BY_TYPE,
    STANDALONE_DEBT_TYPES,
    AccountGroup,
    AccountType,
    TaxBucket,
    classify_account_group,
    parse_account_type,
    parse_tax_bucket,
)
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
from ._valuation import holding_value_usd
from .accumulation import _estimate_equity_bond_mix
from .net_worth import compute_net_worth_summary
from .real_estate import (
    get_real_estate_summary,
    project_stabilized_rental_cashflows as project_stabilized_rental_cashflows,
)

VALID_STRATEGIES = {"fixed_real", "guardrails", "vpw"}
EQUITY_BOND_CORRELATION = 0.20
DEFAULT_MISSING_BASIS_RATIO = 0.65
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
    "Monte Carlo retirement drawdown simulations, RMD projections, estimated income and capital gains "
    "taxes, rental operating reserves, mortgage payoff step-ups, and historical stress tests are "
    "probabilistic planning estimates — not guarantees of future returns or licensed financial/tax "
    "advice. Consult a qualified financial planner or CPA before setting withdrawal policies."
)


def _clean_zero(val: float) -> float:
    r = round(float(val), 2)
    return 0.0 if abs(r) < 1e-12 else r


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


def _normalize_bucket_inputs(
    init_buckets: np.ndarray,
    init_bases: tuple[float, float] | None,
) -> tuple[np.ndarray, float, float]:
    """Normalize 4-bucket `[taxable, tax_def, eu_pen, tax_free]` or 6-bucket `[cash, taxable, other, tax_def, eu_pen, tax_free]`."""
    arr = np.asarray(init_buckets, dtype=np.float64)
    if arr.shape == (4,):
        b6 = np.array([0.0, arr[0], 0.0, arr[1], arr[2], arr[3]], dtype=np.float64)
    elif arr.shape == (6,):
        b6 = arr.copy()
    else:
        raise ValueError(f"Expected 4 or 6 drawdown buckets, got shape {arr.shape}.")
    b6 = np.maximum(0.0, b6)
    if init_bases is None:
        taxable_basis = float(b6[1])
        other_basis = float(b6[2])
    else:
        taxable_basis = 0.0 if float(b6[1]) <= 1e-9 else max(0.0, float(init_bases[0]))
        other_basis = 0.0 if float(b6[2]) <= 1e-9 else max(0.0, float(init_bases[1]))
    return b6, taxable_basis, other_basis


def _absorb_bucket_deficits(
    signed_buckets: np.ndarray,
    taxable_basis: float,
    other_basis: float,
) -> tuple[np.ndarray, float, float]:
    """Deduct any negative bucket balances (e.g., excess credit-card or margin debt) from positive buckets.

    Order: cash -> taxable_brokerage -> other_investments -> tax_deferred -> eu_pension -> tax_free.
    Reduces taxable/other cost basis pro-rata and preserves underwater basis (`basis > market_value`).
    """
    arr = np.asarray(signed_buckets, dtype=np.float64)
    if arr.shape != (6,):
        raise ValueError(f"Expected 6 drawdown buckets, got shape {arr.shape}.")
    rem = float(np.sum(np.maximum(0.0, -arr)))
    b = np.maximum(0.0, arr).copy()
    tb = 0.0 if float(b[1]) <= 1e-9 else max(0.0, float(taxable_basis))
    ob = 0.0 if float(b[2]) <= 1e-9 else max(0.0, float(other_basis))
    if rem <= 1e-9:
        return b, tb, ob

    for idx in (0, 1, 2, 3, 4, 5):
        if rem <= 1e-9:
            break
        bal = float(b[idx])
        if bal <= 0.0:
            continue
        take = min(bal, rem)
        new_bal = max(0.0, bal - take)
        b[idx] = new_bal
        if idx == 1:
            tb = 0.0 if new_bal <= 1e-9 else max(0.0, tb * (new_bal / bal))
        elif idx == 2:
            ob = 0.0 if new_bal <= 1e-9 else max(0.0, ob * (new_bal / bal))
        rem -= take

    return b, tb, ob


def _compute_initial_drawdown_buckets(
    repo: LedgerRepository,
    nw: dict[str, Any],
) -> tuple[np.ndarray, float, float]:
    """Partition active primary net-worth accounts into 6 drawdown buckets + cost basis.

    Returns `(raw_buckets, raw_taxable_basis, raw_other_basis)` where `raw_buckets` is
    `[cash, taxable_brokerage, other_investments, tax_deferred, eu_pension, tax_free]`.
    """
    accounts = repo.list_accounts(active_only=True)
    holdings = repo.list_latest_holdings(primary_only=True)
    open_lots = repo.list_open_tax_lots(primary_only=True)
    fx_conv = repo.make_fx_converter()
    debt_account_types = CREDIT_CARD_TYPES | STANDALONE_DEBT_TYPES

    lot_basis_by_acct_ticker: dict[tuple[str, str], float] = {}
    for lot in open_lots:
        if float(lot.get("quantity") or 0.0) <= 0.0:
            continue
        aid = str(lot["account_id"])
        tk = str(lot.get("normalized_ticker") or "").strip().upper()
        lot_cb = float(lot.get("cost_basis_usd") or 0.0)
        if lot_cb <= 0.0:
            cb_local = float(lot.get("cost_basis_local") or 0.0)
            if cb_local > 0.0:
                lot_cb = fx_conv.convert_to_usd(cb_local, str(lot.get("currency") or "USD"))[0]
        if lot_cb > 0.0:
            lot_basis_by_acct_ticker[(aid, tk)] = lot_basis_by_acct_ticker.get((aid, tk), 0.0) + lot_cb

    holdings_val_by_acct: dict[str, float] = {}
    holdings_basis_by_acct: dict[str, float] = {}
    for h in holdings:
        if str(h.get("account_type") or "").strip().lower() in debt_account_types:
            continue
        mv_usd, _ = holding_value_usd(fx_conv, h)
        aid = str(h["account_id"])
        holdings_val_by_acct[aid] = holdings_val_by_acct.get(aid, 0.0) + mv_usd

        if mv_usd <= 0.0:
            continue

        ccy = str(h.get("currency") or "USD").upper()
        tk = str(h.get("normalized_ticker") or h.get("ticker") or "").strip().upper()
        cb_local = float(h.get("cost_basis_local") or 0.0)
        if cb_local > 0.0:
            cb_usd = fx_conv.convert_to_usd(cb_local, ccy)[0]
        else:
            lot_cb = lot_basis_by_acct_ticker.pop((aid, tk), 0.0)
            if lot_cb > 0.0:
                cb_usd = lot_cb
            else:
                cat_l = str(h.get("asset_category") or "").strip().lower()
                raw_cls = str(h.get("raw_asset_class") or "").strip().upper()
                is_cash_holding = (
                    tk.startswith("CASH:")
                    or raw_cls in {"CASH", "CASH_EQUIVALENT", "CURRENCY"}
                    or cat_l in {"cash", "cash & money market"}
                    or "money market" in cat_l
                )
                cb_usd = mv_usd * (1.0 if is_cash_holding else DEFAULT_MISSING_BASIS_RATIO)
        holdings_basis_by_acct[aid] = holdings_basis_by_acct.get(aid, 0.0) + max(0.0, cb_usd)

    cash = 0.0
    taxable = 0.0
    taxable_basis = 0.0
    other_inv = 0.0
    other_basis = 0.0
    tax_def = 0.0
    eu_pen = 0.0
    tax_free = 0.0

    other_investment_types = {AccountType.BOND, AccountType.PRIVATE_NOTE, AccountType.OTHER}
    has_primary_nw_account = False

    for acc in accounts:
        if not acc.get("include_in_net_worth") or not acc.get("is_dedup_primary"):
            continue
        has_primary_nw_account = True
        parsed_type = parse_account_type(acc.get("account_type"), strict=False)
        parsed_bucket = parse_tax_bucket(
            acc.get("tax_bucket"),
            strict=False,
            default=DEFAULT_TAX_BUCKET_BY_TYPE[parsed_type],
        )
        acct_group = classify_account_group(parsed_type, tax_bucket=parsed_bucket)
        bal_usd = fx_conv.convert_to_usd(float(acc.get("balance_local") or 0.0), str(acc.get("currency") or "USD"))[0]
        aid = str(acc["id"])
        pos_usd = holdings_val_by_acct.get(aid, 0.0)
        pos_basis = holdings_basis_by_acct.get(aid, 0.0)

        if acct_group == AccountGroup.RETIREMENT:
            acct_total = pos_usd + bal_usd
            if parsed_bucket == TaxBucket.TAX_FREE:
                tax_free += acct_total
            elif parsed_bucket == TaxBucket.EU_PENSION:
                eu_pen += acct_total
            else:
                tax_def += acct_total
        elif parsed_type in other_investment_types:
            acct_total = pos_usd + bal_usd
            other_inv += acct_total
            other_basis += pos_basis + bal_usd
        elif acct_group == AccountGroup.BROKER:
            acct_total = pos_usd + bal_usd
            taxable += acct_total
            taxable_basis += pos_basis + bal_usd
        elif parsed_type in {AccountType.CHECKING, AccountType.SAVINGS}:
            cash += bal_usd + pos_usd
        elif parsed_type == AccountType.MORTGAGE:
            # Property mortgages are excluded alongside real estate equity (never drain liquid retirement cash).
            continue
        elif parsed_type.value in CREDIT_CARD_TYPES or parsed_type == AccountType.LOAN:
            cash -= abs(bal_usd)

    if has_primary_nw_account:
        signed_buckets = np.array(
            [cash, taxable, other_inv, tax_def, eu_pen, tax_free],
            dtype=np.float64,
        )
        raw_buckets, taxable_basis, other_basis = _absorb_bucket_deficits(
            signed_buckets, taxable_basis, other_basis
        )
    else:
        buckets_now = nw.get("tax_buckets_usd") or {}
        signed_buckets = np.array(
            [
                float((nw.get("totals") or {}).get("cash_usd", 0.0)),
                float(buckets_now.get("taxable", 0.0)),
                0.0,
                float(buckets_now.get("tax_deferred", 0.0)),
                float(buckets_now.get("eu_pension", 0.0)),
                float(buckets_now.get("tax_free", 0.0)),
            ],
            dtype=np.float64,
        )
        investable_fallback_usd = float((nw.get("totals") or {}).get("brokers_usd", 0.0)) + float(
            (nw.get("totals") or {}).get("retirement_usd", 0.0)
        )
        if not np.any(np.abs(signed_buckets[1:]) > 1e-9) and abs(investable_fallback_usd) > 1e-9:
            signed_buckets[1] = investable_fallback_usd
        taxable_basis = max(0.0, float(signed_buckets[1])) * DEFAULT_MISSING_BASIS_RATIO
        other_basis = max(0.0, float(signed_buckets[2]))
        raw_buckets, taxable_basis, other_basis = _absorb_bucket_deficits(
            signed_buckets, taxable_basis, other_basis
        )

    return raw_buckets, taxable_basis, other_basis


def _draw_net_gap_scalar(
    *,
    net_rem: float,
    cash: float,
    taxable: float,
    taxable_basis: float,
    other_inv: float,
    other_basis: float,
    tax_def: float,
    eu_pen: float,
    tax_free: float,
    inc_rate: float,
    cg_rate: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, float, float, float, float, float, float]:
    """Closed-form tax-grossed-up sequential draw to cover an after-tax `net_rem` gap.

    Order: Cash -> Taxable Brokerage -> Other Investments -> Traditional IRA/401k -> EU Pension -> Roth IRA.
    Returns `(cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
              draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_tax, inc_tax, net_rem)`.
    """
    draw_cash = draw_tax = draw_other = draw_def = draw_eu = draw_free = 0.0
    cg_tax = inc_tax = 0.0
    if net_rem <= 0.0:
        return (
            cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
            draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_tax, inc_tax, 0.0,
        )

    # 1. Cash (0% tax)
    draw_cash = min(cash, net_rem)
    cash -= draw_cash
    net_rem = max(0.0, net_rem - draw_cash)

    # 2. Taxable Brokerage (LTCG tax on embedded gain ratio)
    if net_rem > 0.0 and taxable > 1e-9:
        taxable_before = taxable
        g_tax = max(0.0, 1.0 - taxable_basis / taxable_before)
        k_tax = max(1e-6, 1.0 - g_tax * cg_rate)
        draw_tax = min(taxable_before, net_rem / k_tax)
        tax_cg_1 = draw_tax * g_tax * cg_rate
        taxable = max(0.0, taxable_before - draw_tax)
        taxable_basis = 0.0 if taxable <= 1e-9 else max(0.0, taxable_basis * (taxable / taxable_before))
        cg_tax += tax_cg_1
        net_rem = max(0.0, net_rem - (draw_tax - tax_cg_1))

    # 3. Other Investments (LTCG tax on embedded gain ratio)
    if net_rem > 0.0 and other_inv > 1e-9:
        other_before = other_inv
        g_other = max(0.0, 1.0 - other_basis / other_before)
        k_other = max(1e-6, 1.0 - g_other * cg_rate)
        draw_other = min(other_before, net_rem / k_other)
        tax_cg_2 = draw_other * g_other * cg_rate
        other_inv = max(0.0, other_before - draw_other)
        other_basis = 0.0 if other_inv <= 1e-9 else max(0.0, other_basis * (other_inv / other_before))
        cg_tax += tax_cg_2
        net_rem = max(0.0, net_rem - (draw_other - tax_cg_2))

    # 4. Traditional IRA / 401(k) (ordinary income tax)
    k_inc = max(1e-6, 1.0 - inc_rate)
    if net_rem > 0.0 and tax_def > 1e-9:
        draw_def = min(tax_def, net_rem / k_inc)
        tax_inc_def = draw_def * inc_rate
        tax_def -= draw_def
        inc_tax += tax_inc_def
        net_rem = max(0.0, net_rem - (draw_def - tax_inc_def))

    # 5. EU Private Pension (ordinary income tax)
    if net_rem > 0.0 and eu_pen > 1e-9:
        draw_eu = min(eu_pen, net_rem / k_inc)
        tax_inc_eu = draw_eu * inc_rate
        eu_pen -= draw_eu
        inc_tax += tax_inc_eu
        net_rem = max(0.0, net_rem - (draw_eu - tax_inc_eu))

    # 6. Roth / Tax-Free (0% tax — drawn last)
    if net_rem > 0.0 and tax_free > 1e-9:
        draw_free = min(tax_free, net_rem)
        tax_free -= draw_free
        net_rem = max(0.0, net_rem - draw_free)

    return (
        cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
        draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_tax, inc_tax, net_rem,
    )


def _draw_gross_budget_scalar(
    *,
    gross_rem: float,
    cash: float,
    taxable: float,
    taxable_basis: float,
    other_inv: float,
    other_basis: float,
    tax_def: float,
    eu_pen: float,
    tax_free: float,
    inc_rate: float,
    cg_rate: float,
) -> tuple[float, float, float, float, float, float, float, float, float, float, float, float, float, float, float, float]:
    """Sequential gross-amount draw (used by VPW) recording exact capital gains & income tax."""
    draw_cash = draw_tax = draw_other = draw_def = draw_eu = draw_free = 0.0
    cg_tax = inc_tax = 0.0
    if gross_rem <= 0.0:
        return (
            cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
            draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_tax, inc_tax,
        )

    draw_cash = min(cash, gross_rem)
    cash -= draw_cash
    gross_rem -= draw_cash

    if gross_rem > 0.0 and taxable > 1e-9:
        taxable_before = taxable
        g_tax = max(0.0, 1.0 - taxable_basis / taxable_before)
        draw_tax = min(taxable_before, gross_rem)
        cg_tax += draw_tax * g_tax * cg_rate
        taxable = max(0.0, taxable_before - draw_tax)
        taxable_basis = 0.0 if taxable <= 1e-9 else max(0.0, taxable_basis * (taxable / taxable_before))
        gross_rem -= draw_tax

    if gross_rem > 0.0 and other_inv > 1e-9:
        other_before = other_inv
        g_other = max(0.0, 1.0 - other_basis / other_before)
        draw_other = min(other_before, gross_rem)
        cg_tax += draw_other * g_other * cg_rate
        other_inv = max(0.0, other_before - draw_other)
        other_basis = 0.0 if other_inv <= 1e-9 else max(0.0, other_basis * (other_inv / other_before))
        gross_rem -= draw_other

    if gross_rem > 0.0 and tax_def > 1e-9:
        draw_def = min(tax_def, gross_rem)
        inc_tax += draw_def * inc_rate
        tax_def -= draw_def
        gross_rem -= draw_def

    if gross_rem > 0.0 and eu_pen > 1e-9:
        draw_eu = min(eu_pen, gross_rem)
        inc_tax += draw_eu * inc_rate
        eu_pen -= draw_eu
        gross_rem -= draw_eu

    if gross_rem > 0.0 and tax_free > 1e-9:
        draw_free = min(tax_free, gross_rem)
        tax_free -= draw_free
        gross_rem -= draw_free

    return (
        cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
        draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_tax, inc_tax,
    )


def _execute_single_year_step(
    *,
    cash: float,
    taxable: float,
    taxable_basis: float,
    other_inv: float,
    other_basis: float,
    tax_def: float,
    eu_pen: float,
    tax_free: float,
    age: int,
    rental_net: float,
    govt_pension: float,
    target_spend: float,
    strategy: str,
    mu_port: float,
    life_expectancy: int,
    inc_rate: float,
    cg_rate: float,
) -> dict[str, float]:
    """Execute one retirement year's withdrawal, RMD, and closed-form tax step (before compounding)."""
    port = cash + taxable + other_inv + tax_def + eu_pen + tax_free

    # 1. IRS RMD on tax_deferred starting at age 73
    div = _rmd_divisor(age)
    rmd = (tax_def / div) if (div is not None and tax_def > 0.0) else 0.0
    rmd = min(rmd, tax_def)
    tax_def -= rmd

    base_inc_tax = (max(0.0, rental_net) + govt_pension + rmd) * inc_rate
    net_passive = rental_net + govt_pension + rmd - base_inc_tax

    draw_cash = draw_tax = draw_other = draw_def = draw_eu = draw_free = 0.0
    cg_tax = 0.0
    inc_tax = base_inc_tax
    excess_reinvested = 0.0
    net_rem = 0.0

    if strategy == "vpw":
        vpw_gross_w = max(0.0, port * _vpw_rate(life_expectancy - age + 2, mu_port))
        if rmd >= vpw_gross_w:
            # Excess RMD above VPW target is reinvested after-tax into taxable brokerage
            excess_after_tax = (rmd - vpw_gross_w) * (1.0 - inc_rate)
            # Only reinvest surplus that isn't needed to offset negative rental cash flow
            available_after_offsets = net_passive
            if available_after_offsets > 0.0:
                excess_reinvested = min(excess_after_tax, available_after_offsets)
                taxable += excess_reinvested
                taxable_basis += excess_reinvested
            net_after_vpw = net_passive - excess_reinvested
        else:
            gross_rem = vpw_gross_w - rmd
            (
                cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
                draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_1, inc_1,
            ) = _draw_gross_budget_scalar(
                gross_rem=gross_rem,
                cash=cash,
                taxable=taxable,
                taxable_basis=taxable_basis,
                other_inv=other_inv,
                other_basis=other_basis,
                tax_def=tax_def,
                eu_pen=eu_pen,
                tax_free=tax_free,
                inc_rate=inc_rate,
                cg_rate=cg_rate,
            )
            cg_tax += cg_1
            inc_tax += inc_1
            net_after_vpw = (
                net_passive
                + (draw_cash + draw_tax + draw_other + draw_def + draw_eu + draw_free)
                - cg_1
                - inc_1
            )

        # If severe negative rental cash flow pushes net cash below $0, top up from remaining portfolio
        if net_after_vpw < 0.0:
            (
                cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
                tc, tt, to, td, te, tf, cg_2, inc_2, net_rem,
            ) = _draw_net_gap_scalar(
                net_rem=-net_after_vpw,
                cash=cash,
                taxable=taxable,
                taxable_basis=taxable_basis,
                other_inv=other_inv,
                other_basis=other_basis,
                tax_def=tax_def,
                eu_pen=eu_pen,
                tax_free=tax_free,
                inc_rate=inc_rate,
                cg_rate=cg_rate,
            )
            draw_cash += tc
            draw_tax += tt
            draw_other += to
            draw_def += td
            draw_eu += te
            draw_free += tf
            cg_tax += cg_2
            inc_tax += inc_2
            actual_spend = 0.0
        else:
            actual_spend = net_after_vpw
    else:
        if net_passive >= target_spend:
            excess_reinvested = net_passive - target_spend
            taxable += excess_reinvested
            taxable_basis += excess_reinvested
            actual_spend = target_spend
        else:
            (
                cash, taxable, taxable_basis, other_inv, other_basis, tax_def, eu_pen, tax_free,
                draw_cash, draw_tax, draw_other, draw_def, draw_eu, draw_free, cg_1, inc_1, net_rem,
            ) = _draw_net_gap_scalar(
                net_rem=target_spend - net_passive,
                cash=cash,
                taxable=taxable,
                taxable_basis=taxable_basis,
                other_inv=other_inv,
                other_basis=other_basis,
                tax_def=tax_def,
                eu_pen=eu_pen,
                tax_free=tax_free,
                inc_rate=inc_rate,
                cg_rate=cg_rate,
            )
            cg_tax += cg_1
            inc_tax += inc_1
            actual_spend = max(0.0, target_spend - net_rem)

    private_pensions = rmd + draw_def + draw_eu + draw_free
    gross_port_drawn = draw_cash + draw_tax + draw_other + private_pensions
    net_port_withdrawal = max(0.0, gross_port_drawn - excess_reinvested)

    return {
        "cash": cash,
        "taxable": taxable,
        "taxable_basis": taxable_basis,
        "other_inv": other_inv,
        "other_basis": other_basis,
        "tax_def": tax_def,
        "eu_pen": eu_pen,
        "tax_free": tax_free,
        "rmd": rmd,
        "draw_cash": draw_cash,
        "draw_tax": draw_tax,
        "draw_other": draw_other,
        "draw_def": draw_def,
        "draw_eu": draw_eu,
        "draw_free": draw_free,
        "private_pensions": private_pensions,
        "gross_port_drawn": gross_port_drawn,
        "net_port_withdrawal": net_port_withdrawal,
        "cg_tax": cg_tax,
        "inc_tax": inc_tax,
        "excess_reinvested": excess_reinvested,
        "actual_spend": actual_spend,
        "net_rem": net_rem,
    }


def _compute_year1_step(
    *,
    init_buckets: np.ndarray,
    init_bases: tuple[float, float] | None,
    age0: int,
    base_spend_usd: float,
    rental_net_0: float,
    govt_pension_0: float,
    strategy: str,
    mu_port: float,
    life_expectancy: int,
    income_tax_rate: float,
    cap_gains_tax_rate: float,
) -> dict[str, float]:
    b6, tb, ob = _normalize_bucket_inputs(init_buckets, init_bases)
    return _execute_single_year_step(
        cash=float(b6[0]),
        taxable=float(b6[1]),
        taxable_basis=tb,
        other_inv=float(b6[2]),
        other_basis=ob,
        tax_def=float(b6[3]),
        eu_pen=float(b6[4]),
        tax_free=float(b6[5]),
        age=age0,
        rental_net=rental_net_0,
        govt_pension=govt_pension_0,
        target_spend=base_spend_usd,
        strategy=strategy,
        mu_port=mu_port,
        life_expectancy=life_expectancy,
        inc_rate=income_tax_rate,
        cg_rate=cap_gains_tax_rate,
    )


def _simulate_single_path(
    *,
    init_buckets: np.ndarray,  # 6-bucket [cash, taxable, other, tax_def, eu_pen, tax_free] or legacy 4-bucket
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
    init_bases: tuple[float, float] | None = None,
    income_tax_rate: float = 0.0,
    cap_gains_tax_rate: float = 0.0,
) -> tuple[list[float], list[dict[str, Any]], float, int | None]:
    """Run one deterministic retirement path (used for yearly drawdown table and historical stress tests)."""
    b6, taxable_basis, other_basis = _normalize_bucket_inputs(init_buckets, init_bases)
    cash, taxable, other_inv, tax_def, eu_pen, tax_free = [float(x) for x in b6]
    start_port = cash + taxable + other_inv + tax_def + eu_pen + tax_free
    curr_spend = base_spend_usd

    if ages:
        net_off_0 = (
            rental_net_by_year[0]
            + pensions_by_year[0]
            - (max(0.0, rental_net_by_year[0]) + pensions_by_year[0]) * income_tax_rate
        )
        init_net_w = max(0.0, base_spend_usd - net_off_0)
    else:
        init_net_w = 0.0
    raw_init_wr = (init_net_w / start_port) if start_port > 0.0 else 0.0
    guardrails_upper_wr = (raw_init_wr if raw_init_wr >= 0.005 else 0.04) * 1.20
    guardrails_lower_wr = (raw_init_wr * 0.80) if raw_init_wr >= 0.005 else -1.0

    balances: list[float] = []
    bridge: list[dict[str, Any]] = []
    min_balance = start_port
    depletion_age: int | None = None

    for idx, (yr, age) in enumerate(zip(years, ages, strict=True)):
        port = cash + taxable + other_inv + tax_def + eu_pen + tax_free
        rental_net = rental_net_by_year[idx]
        govt_pension = pensions_by_year[idx]
        net_offsets_no_rmd = rental_net + govt_pension - (max(0.0, rental_net) + govt_pension) * income_tax_rate

        if strategy == "fixed_real":
            target_spend = base_spend_usd
        elif strategy == "guardrails":
            if idx > 0 and port > 0.0:
                curr_w = max(0.0, curr_spend - net_offsets_no_rmd)
                curr_wr = curr_w / port
                if curr_wr > guardrails_upper_wr:
                    curr_spend = max(base_spend_usd * 0.70, curr_spend * 0.90)
                elif guardrails_lower_wr > 0.0 and curr_wr < guardrails_lower_wr:
                    curr_spend = min(base_spend_usd * 1.30, curr_spend * 1.10)
            target_spend = curr_spend
        else:
            target_spend = 0.0

        step = _execute_single_year_step(
            cash=cash,
            taxable=taxable,
            taxable_basis=taxable_basis,
            other_inv=other_inv,
            other_basis=other_basis,
            tax_def=tax_def,
            eu_pen=eu_pen,
            tax_free=tax_free,
            age=age,
            rental_net=rental_net,
            govt_pension=govt_pension,
            target_spend=target_spend,
            strategy=strategy,
            mu_port=mu_port,
            life_expectancy=life_expectancy,
            inc_rate=income_tax_rate,
            cg_rate=cap_gains_tax_rate,
        )

        cash = step["cash"]
        taxable = step["taxable"]
        taxable_basis = step["taxable_basis"]
        other_inv = step["other_inv"]
        other_basis = step["other_basis"]
        tax_def = step["tax_def"]
        eu_pen = step["eu_pen"]
        tax_free = step["tax_free"]

        # Apply annual real return (invested buckets compound at market return; Cash holds 0% real)
        growth = max(0.05, 1.0 + float(returns[idx]))
        taxable *= growth
        other_inv *= growth
        tax_def *= growth
        eu_pen *= growth
        tax_free *= growth

        end_port = cash + taxable + other_inv + tax_def + eu_pen + tax_free
        balances.append(end_port)
        if end_port < min_balance:
            min_balance = end_port
        if depletion_age is None and (end_port <= 0.01 or step["net_rem"] > 1.0):
            depletion_age = age

        r_tax = _clean_zero(step["draw_tax"])
        r_cash = _clean_zero(step["draw_cash"])
        r_priv = _clean_zero(step["private_pensions"])
        r_govt = _clean_zero(govt_pension)
        r_rent = _clean_zero(rental_net)
        r_other = _clean_zero(step["draw_other"])
        r_total_withdraw = _clean_zero(r_tax + r_cash + r_priv + r_govt + r_rent + r_other)

        bridge.append(
            {
                "year": yr,
                "age": age,
                "total_spend_usd": _clean_zero(step["actual_spend"]),
                "rental_net_usd": r_rent,
                "pensions_usd": r_govt,
                "rmd_usd": _clean_zero(step["rmd"]),
                "portfolio_withdrawal_usd": _clean_zero(step["net_port_withdrawal"]),
                "mortgage_payoff_note": payoff_notes_by_year.get(yr),
                "total_withdraw_usd": r_total_withdraw,
                "taxable_brokerage_usd": r_tax,
                "cash_usd": r_cash,
                "private_pensions_usd": r_priv,
                "govt_pension_usd": r_govt,
                "rental_properties_usd": r_rent,
                "other_investments_usd": r_other,
                "estimated_cap_gains_tax_usd": _clean_zero(step["cg_tax"]),
                "estimated_income_tax_usd": _clean_zero(step["inc_tax"]),
                "excess_reinvested_usd": _clean_zero(step["excess_reinvested"]),
                "ending_balance_usd": _clean_zero(end_port),
            }
        )

    return balances, bridge, min_balance, depletion_age


def _draw_net_gap_vec(
    *,
    net_rem: np.ndarray,
    cash: np.ndarray,
    taxable: np.ndarray,
    taxable_basis: np.ndarray,
    other_inv: np.ndarray,
    other_basis: np.ndarray,
    tax_def: np.ndarray,
    eu_pen: np.ndarray,
    tax_free: np.ndarray,
    inc_rate: float,
    cg_rate: float,
) -> np.ndarray:
    """In-place vectorized closed-form after-tax gap drawdown across `n_runs`; returns remaining `net_rem`."""
    # 1. Cash (0% tax)
    c_draw = np.minimum(cash, net_rem)
    cash -= c_draw
    net_rem = np.maximum(0.0, net_rem - c_draw)

    # 2. Taxable Brokerage
    taxable_before = taxable.copy()
    pos_t = taxable_before > 1e-9
    g_t = np.zeros_like(taxable)
    g_t[pos_t] = np.maximum(0.0, 1.0 - taxable_basis[pos_t] / taxable_before[pos_t])
    k_t = np.maximum(1e-6, 1.0 - g_t * cg_rate)
    t_draw = np.minimum(taxable_before, net_rem / k_t)
    t_tax = t_draw * g_t * cg_rate
    taxable[:] = np.maximum(0.0, taxable_before - t_draw)
    safe_t_before = np.where(pos_t, taxable_before, 1.0)
    taxable_basis[:] = np.where(taxable <= 1e-9, 0.0, np.maximum(0.0, taxable_basis * (taxable / safe_t_before)))
    net_rem = np.maximum(0.0, net_rem - (t_draw - t_tax))

    # 3. Other Investments
    other_before = other_inv.copy()
    pos_o = other_before > 1e-9
    g_o = np.zeros_like(other_inv)
    g_o[pos_o] = np.maximum(0.0, 1.0 - other_basis[pos_o] / other_before[pos_o])
    k_o = np.maximum(1e-6, 1.0 - g_o * cg_rate)
    o_draw = np.minimum(other_before, net_rem / k_o)
    o_tax = o_draw * g_o * cg_rate
    other_inv[:] = np.maximum(0.0, other_before - o_draw)
    safe_o_before = np.where(pos_o, other_before, 1.0)
    other_basis[:] = np.where(other_inv <= 1e-9, 0.0, np.maximum(0.0, other_basis * (other_inv / safe_o_before)))
    net_rem = np.maximum(0.0, net_rem - (o_draw - o_tax))

    # 4. Traditional IRA / 401(k)
    k_inc = max(1e-6, 1.0 - inc_rate)
    d_draw = np.minimum(tax_def, net_rem / k_inc)
    tax_def -= d_draw
    net_rem = np.maximum(0.0, net_rem - d_draw * k_inc)

    # 5. EU Private Pension
    e_draw = np.minimum(eu_pen, net_rem / k_inc)
    eu_pen -= e_draw
    net_rem = np.maximum(0.0, net_rem - e_draw * k_inc)

    # 6. Roth / Tax-Free
    f_draw = np.minimum(tax_free, net_rem)
    tax_free -= f_draw
    net_rem = np.maximum(0.0, net_rem - f_draw)

    return net_rem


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
    init_bases: tuple[float, float] | None = None,
    income_tax_rate: float = 0.0,
    cap_gains_tax_rate: float = 0.0,
) -> tuple[np.ndarray | None, np.ndarray]:
    """Run vectorized Monte Carlo drawdown paths over pre-sampled `port_returns` with closed-form tax gross-up."""
    n_runs, n_years = port_returns.shape
    b6, tb0, ob0 = _normalize_bucket_inputs(init_buckets, init_bases)
    starting_portfolio_at_ret = float(b6.sum())

    if ages:
        net_off_0 = (
            rental_net_by_year[0]
            + pensions_by_year[0]
            - (max(0.0, rental_net_by_year[0]) + pensions_by_year[0]) * income_tax_rate
        )
        init_net_w = max(0.0, base_spend_usd - net_off_0)
    else:
        init_net_w = 0.0

    cash = np.full(n_runs, b6[0], dtype=np.float64)
    taxable = np.full(n_runs, b6[1], dtype=np.float64)
    taxable_basis = np.full(n_runs, tb0, dtype=np.float64)
    other_inv = np.full(n_runs, b6[2], dtype=np.float64)
    other_basis = np.full(n_runs, ob0, dtype=np.float64)
    tax_def = np.full(n_runs, b6[3], dtype=np.float64)
    eu_pen = np.full(n_runs, b6[4], dtype=np.float64)
    tax_free = np.full(n_runs, b6[5], dtype=np.float64)

    curr_spend = np.full(n_runs, base_spend_usd, dtype=np.float64)
    raw_init_wr = (init_net_w / starting_portfolio_at_ret) if starting_portfolio_at_ret > 0.0 else 0.0
    guardrails_upper_wr = (raw_init_wr if raw_init_wr >= 0.005 else 0.04) * 1.20
    guardrails_lower_wr = (raw_init_wr * 0.80) if raw_init_wr >= 0.005 else -1.0

    bal_matrix = np.zeros((n_runs, n_years), dtype=np.float64) if record_matrix else None
    survived_mask = np.ones(n_runs, dtype=bool)
    k_inc = max(1e-6, 1.0 - income_tax_rate)

    for idx, age in enumerate(ages):
        port = cash + taxable + other_inv + tax_def + eu_pen + tax_free
        rental_net = rental_net_by_year[idx]
        govt_pension = pensions_by_year[idx]
        base_passive_tax = (max(0.0, rental_net) + govt_pension) * income_tax_rate
        net_offsets_no_rmd = rental_net + govt_pension - base_passive_tax

        # IRS Uniform Lifetime Table RMD starting at age 73
        div = _rmd_divisor(age)
        if div is not None:
            rmd = np.minimum(tax_def, np.maximum(0.0, tax_def / div))
            tax_def -= rmd
        else:
            rmd = np.zeros(n_runs, dtype=np.float64)

        net_passive = net_offsets_no_rmd + rmd * k_inc

        if strategy == "vpw":
            rate = _vpw_rate(life_exp - age + 2, mu_port)
            vpw_gross_w = np.maximum(0.0, port * rate)
            excess_rmd_after_tax = np.maximum(0.0, rmd - vpw_gross_w) * k_inc
            reinvest = np.where(net_passive > 0.0, np.minimum(excess_rmd_after_tax, net_passive), 0.0)
            taxable += reinvest
            taxable_basis += reinvest

            gross_rem = np.maximum(0.0, vpw_gross_w - rmd)
            c_draw = np.minimum(cash, gross_rem)
            cash -= c_draw
            gross_rem -= c_draw

            taxable_before = taxable.copy()
            pos_t = taxable_before > 1e-9
            g_t = np.zeros_like(taxable)
            g_t[pos_t] = np.maximum(0.0, 1.0 - taxable_basis[pos_t] / taxable_before[pos_t])
            t_draw = np.minimum(taxable_before, gross_rem)
            t_tax = t_draw * g_t * cap_gains_tax_rate
            taxable[:] = np.maximum(0.0, taxable_before - t_draw)
            safe_t_before = np.where(pos_t, taxable_before, 1.0)
            taxable_basis[:] = np.where(
                taxable <= 1e-9, 0.0, np.maximum(0.0, taxable_basis * (taxable / safe_t_before))
            )
            gross_rem -= t_draw

            other_before = other_inv.copy()
            pos_o = other_before > 1e-9
            g_o = np.zeros_like(other_inv)
            g_o[pos_o] = np.maximum(0.0, 1.0 - other_basis[pos_o] / other_before[pos_o])
            o_draw = np.minimum(other_before, gross_rem)
            o_tax = o_draw * g_o * cap_gains_tax_rate
            other_inv[:] = np.maximum(0.0, other_before - o_draw)
            safe_o_before = np.where(pos_o, other_before, 1.0)
            other_basis[:] = np.where(
                other_inv <= 1e-9, 0.0, np.maximum(0.0, other_basis * (other_inv / safe_o_before))
            )
            gross_rem -= o_draw

            d_draw = np.minimum(tax_def, gross_rem)
            tax_def -= d_draw
            gross_rem -= d_draw

            e_draw = np.minimum(eu_pen, gross_rem)
            eu_pen -= e_draw
            gross_rem -= e_draw

            f_draw = np.minimum(tax_free, gross_rem)
            tax_free -= f_draw
            gross_rem -= f_draw

            net_after_vpw = (
                net_passive
                - reinvest
                + c_draw
                + (t_draw - t_tax)
                + (o_draw - o_tax)
                + (d_draw + e_draw) * k_inc
                + f_draw
            )
            shortfall = np.maximum(0.0, -net_after_vpw)
            if np.any(shortfall > 0.0):
                net_rem = _draw_net_gap_vec(
                    net_rem=shortfall,
                    cash=cash,
                    taxable=taxable,
                    taxable_basis=taxable_basis,
                    other_inv=other_inv,
                    other_basis=other_basis,
                    tax_def=tax_def,
                    eu_pen=eu_pen,
                    tax_free=tax_free,
                    inc_rate=income_tax_rate,
                    cg_rate=cap_gains_tax_rate,
                )
            else:
                net_rem = np.zeros(n_runs, dtype=np.float64)
        else:
            target_spend: np.ndarray[Any, np.dtype[np.float64]]
            if strategy == "fixed_real":
                target_spend = np.full(n_runs, base_spend_usd, dtype=np.float64)
            else:  # guardrails
                if idx > 0:
                    pos = port > 0.0
                    curr_wr = np.zeros(n_runs, dtype=np.float64)
                    curr_wr[pos] = np.maximum(0.0, curr_spend[pos] - net_offsets_no_rmd) / port[pos]
                    cut = pos & (curr_wr > guardrails_upper_wr)
                    raise_ = pos & (guardrails_lower_wr > 0.0) & (curr_wr < guardrails_lower_wr)
                    curr_spend[cut] = np.maximum(base_spend_usd * 0.70, curr_spend[cut] * 0.90)
                    curr_spend[raise_] = np.minimum(base_spend_usd * 1.30, curr_spend[raise_] * 1.10)
                target_spend = curr_spend

            excess = np.maximum(0.0, net_passive - target_spend)
            taxable += excess
            taxable_basis += excess
            net_gap = np.maximum(0.0, target_spend - net_passive)

            net_rem = _draw_net_gap_vec(
                net_rem=net_gap,
                cash=cash,
                taxable=taxable,
                taxable_basis=taxable_basis,
                other_inv=other_inv,
                other_basis=other_basis,
                tax_def=tax_def,
                eu_pen=eu_pen,
                tax_free=tax_free,
                inc_rate=income_tax_rate,
                cg_rate=cap_gains_tax_rate,
            )

        growth = np.maximum(0.05, 1.0 + port_returns[:, idx])
        taxable *= growth
        other_inv *= growth
        tax_def *= growth
        eu_pen *= growth
        tax_free *= growth

        end_port = cash + taxable + other_inv + tax_def + eu_pen + tax_free
        if bal_matrix is not None:
            bal_matrix[:, idx] = end_port
        survived_mask &= (net_rem <= 1.0) & (end_port > 0.01)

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
    init_bases: tuple[float, float] | None = None,
    income_tax_rate: float = 0.0,
    cap_gains_tax_rate: float = 0.0,
) -> dict[str, Any]:
    """Solve deterministic sustainable after-tax annual spend & safe initial withdrawal rates on the shared MC matrix.

    Intentionally independent of the current `annual_spend` input so applying a suggested tier
    reproduces identical solved tiers (strict idempotency).
    """
    b6, tb0, ob0 = _normalize_bucket_inputs(init_buckets, init_bases)
    starting_portfolio_at_ret = float(b6.sum())

    if strategy == "vpw":
        vpw_y1_rate = _vpw_rate(life_exp - ret_age + 2, mu_port)
        if ages:
            y1 = _compute_year1_step(
                init_buckets=b6,
                init_bases=(tb0, ob0),
                age0=ages[0],
                base_spend_usd=0.0,
                rental_net_0=rental_net_by_year[0],
                govt_pension_0=pensions_by_year[0],
                strategy="vpw",
                mu_port=mu_port,
                life_expectancy=life_exp,
                income_tax_rate=income_tax_rate,
                cap_gains_tax_rate=cap_gains_tax_rate,
            )
            vpw_y1_w_usd = y1["net_port_withdrawal"]
            vpw_y1_total_usd = y1["actual_spend"]
        else:
            vpw_y1_w_usd = 0.0
            vpw_y1_total_usd = 0.0
        vpw_y1_w_ccy = (vpw_y1_w_usd / spend_fx_stressed) if spend_fx_stressed > 1e-9 else 0.0
        vpw_y1_total_ccy = (vpw_y1_total_usd / spend_fx_stressed) if spend_fx_stressed > 1e-9 else 0.0
        dec = 0 if spend_ccy == "JPY" else 2
        return {
            "mode": "dynamic_vpw",
            "spend_currency": spend_ccy,
            "vpw_initial_rate_pct": round(vpw_y1_rate * 100.0, 2) if starting_portfolio_at_ret > 0.0 else 0.0,
            "vpw_year1_withdrawal_usd": _clean_zero(vpw_y1_w_usd),
            "vpw_year1_withdrawal_in_spend_ccy": round(vpw_y1_w_ccy, dec),
            "vpw_year1_total_spend_usd": _clean_zero(vpw_y1_total_usd),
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
            init_buckets=b6,
            port_returns=port_returns,
            ages=ages,
            base_spend_usd=spend_usd,
            rental_net_by_year=rental_net_by_year,
            pensions_by_year=pensions_by_year,
            strategy=strategy,
            mu_port=mu_port,
            life_exp=life_exp,
            record_matrix=False,
            init_bases=(tb0, ob0),
            income_tax_rate=income_tax_rate,
            cap_gains_tax_rate=cap_gains_tax_rate,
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
        hi_cap_usd = min(
            1e11 * spend_fx_stressed,
            max(1e9, starting_portfolio_at_ret * 2.0 + max(0.0, max_offsets) * 2.0),
        )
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

        y1_tier = _compute_year1_step(
            init_buckets=b6,
            init_bases=(tb0, ob0),
            age0=ages[0],
            base_spend_usd=applied_usd,
            rental_net_0=rental_net_by_year[0],
            govt_pension_0=pensions_by_year[0],
            strategy=strategy,
            mu_port=mu_port,
            life_expectancy=life_exp,
            income_tax_rate=income_tax_rate,
            cap_gains_tax_rate=cap_gains_tax_rate,
        )
        safe_init_w_usd = y1_tier["net_port_withdrawal"]
        safe_init_wr_pct = (safe_init_w_usd / starting_portfolio_at_ret) * 100.0
        tiers.append(
            {
                "label": label,
                "target_success_pct": target_pct,
                "achievable": True,
                "safe_annual_spend_usd": _clean_zero(applied_usd),
                "safe_annual_spend_in_spend_ccy": float(floored_ccy),
                "safe_initial_withdrawal_usd": _clean_zero(safe_init_w_usd),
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
    Shared by ``simulate_retirement_drawdown`` and ``dashboard_tabs.py`` to prevent validation drift.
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
    """Run seeded Monte Carlo retirement drawdown simulation with rental reserves, tax gross-up, RMDs, and stress tests."""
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
    fx_conv = repo.make_fx_converter()
    fx_rates_usd, fx_as_of_by_ccy = fx_conv.get_display_fx_rates()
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

    inc_tax_rate = float(pa.effective_income_tax_rate)
    cg_tax_rate = float(pa.capital_gains_tax_rate)

    # Current 6-bucket balances + cost basis compounded deterministically to retirement_age
    # Order: [cash, taxable_brokerage, other_investments, tax_deferred, eu_pension, tax_free]
    raw_buckets, raw_taxable_basis, raw_other_basis = _compute_initial_drawdown_buckets(repo, nw)
    years_to_ret = max(0, ret_age - current_age)
    pre_ret_growth = (1.0 + mu_port) ** years_to_ret
    init_buckets = np.array(
        [
            raw_buckets[0],  # Cash holds 0% real return
            raw_buckets[1] * pre_ret_growth,
            raw_buckets[2] * pre_ret_growth,
            raw_buckets[3] * pre_ret_growth,
            raw_buckets[4] * pre_ret_growth,
            raw_buckets[5] * pre_ret_growth,
        ],
        dtype=np.float64,
    )
    init_taxable_basis = 0.0 if float(init_buckets[1]) <= 1e-9 else max(0.0, raw_taxable_basis)
    init_other_basis = 0.0 if float(init_buckets[2]) <= 1e-9 else max(0.0, raw_other_basis)
    init_bases = (init_taxable_basis, init_other_basis)
    starting_portfolio_at_ret = float(init_buckets.sum())
    init_taxable_gain_ratio = (
        max(0.0, 1.0 - init_taxable_basis / float(init_buckets[1]))
        if float(init_buckets[1]) > 1e-9
        else 0.0
    )

    base_year = date.today().year
    ret_start_year = base_year + years_to_ret
    n_years = life_exp - ret_age + 1
    years = [ret_start_year + i for i in range(n_years)]
    ages = [ret_age + i for i in range(n_years)]

    # ── Stabilized Rental Net Cash Flow + Mortgage Payoff Inflection Points ──
    rental_net_by_year, mortgage_payoff_events, payoff_notes_by_year = project_stabilized_rental_cashflows(
        re_data,
        pa,
        years=years,
        base_year=base_year,
        fx_scale=fx_scale,
    )

    pensions_by_year: list[float] = []
    for age in ages:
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
    elif starting_portfolio_at_ret > 0.0 and ages:
        y1 = _compute_year1_step(
            init_buckets=init_buckets,
            init_bases=init_bases,
            age0=ages[0],
            base_spend_usd=base_spend_usd,
            rental_net_0=rental_net_by_year[0],
            govt_pension_0=pensions_by_year[0],
            strategy=strategy,
            mu_port=mu_port,
            life_expectancy=life_exp,
            income_tax_rate=inc_tax_rate,
            cap_gains_tax_rate=cg_tax_rate,
        )
        initial_wr_pct = (y1["net_port_withdrawal"] / starting_portfolio_at_ret) * 100.0
    else:
        initial_wr_pct = 0.0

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
        init_bases=init_bases,
        income_tax_rate=inc_tax_rate,
        cap_gains_tax_rate=cg_tax_rate,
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
        init_bases=init_bases,
        income_tax_rate=inc_tax_rate,
        cap_gains_tax_rate=cg_tax_rate,
    )

    trajectories: list[dict[str, Any]] = []
    for idx, (yr, age) in enumerate(zip(years, ages, strict=True)):
        p10, p25, p50, p75, p90 = [float(x) for x in np.percentile(bal_matrix[:, idx], [10, 25, 50, 75, 90])]
        trajectories.append(
            {
                "year": yr,
                "age": age,
                "p10_usd": _clean_zero(p10),
                "p25_usd": _clean_zero(p25),
                "p50_usd": _clean_zero(p50),
                "p75_usd": _clean_zero(p75),
                "p90_usd": _clean_zero(p90),
            }
        )

    # Deterministic median-return yearly cashflow bridge & drawdown table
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
        init_bases=init_bases,
        income_tax_rate=inc_tax_rate,
        cap_gains_tax_rate=cg_tax_rate,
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
            init_bases=init_bases,
            income_tax_rate=inc_tax_rate,
            cap_gains_tax_rate=cg_tax_rate,
        )
        end_b = path_bals[-1] if path_bals else 0.0
        historical_stress.append(
            {
                "scenario": scenario_name,
                "start_year": start_yr,
                "survived": bool(dep_age is None and end_b > 0.01),
                "ending_balance_usd": _clean_zero(end_b),
                "min_balance_usd": _clean_zero(min_bal),
                "depletion_age": dep_age,
            }
        )

    if starting_portfolio_at_ret <= 0.0:
        warnings.append("Starting investable portfolio is $0; sync broker accounts or load demo data to model drawdown.")

    lifetime_total_withdraw = sum(row["total_withdraw_usd"] for row in cashflow_bridge)
    lifetime_cg_tax = sum(row["estimated_cap_gains_tax_usd"] for row in cashflow_bridge)
    lifetime_inc_tax = sum(row["estimated_income_tax_usd"] for row in cashflow_bridge)

    return {
        "fx_usd_per_eur": round(base_fx, 6),
        "fx_rates_usd": fx_rates_usd,
        "inputs": {
            "current_age": current_age,
            "birth_date": pa.birth_date,
            "retirement_age": ret_age,
            "life_expectancy": life_exp,
            "annual_spend": _clean_zero(spend_amount),
            "annual_spend_currency": spend_ccy,
            "total_annual_spend_usd": _clean_zero(base_spend_usd),
            "strategy": strategy,
            "runs": n_runs,
            "seed": seed_val,
            "expected_real_return_pct": _clean_zero(mu_port * 100.0),
            "fx_stress_pct": _clean_zero(fx_stress),
            "rental_vacancy_rate_pct": _clean_zero(float(pa.rental_vacancy_rate) * 100.0),
            "rental_maintenance_pct": _clean_zero(float(pa.rental_maintenance_pct) * 100.0),
            "rental_capex_pct": _clean_zero(float(pa.rental_capex_pct) * 100.0),
            "rental_management_fee_pct": _clean_zero(float(pa.rental_management_fee_pct) * 100.0),
            "rental_real_growth_rate_pct": _clean_zero(float(pa.rental_real_growth_rate) * 100.0),
            "effective_income_tax_rate_pct": _clean_zero(inc_tax_rate * 100.0),
            "capital_gains_tax_rate_pct": _clean_zero(cg_tax_rate * 100.0),
            "initial_taxable_gain_ratio_pct": _clean_zero(init_taxable_gain_ratio * 100.0),
        },
        "summary": {
            "success_probability_pct": round(success_prob, 2),
            "median_ending_balance_usd": _clean_zero(p50_end),
            "p10_ending_balance_usd": _clean_zero(p10_end),
            "p90_ending_balance_usd": _clean_zero(p90_end),
            "starting_portfolio_at_retirement_usd": _clean_zero(starting_portfolio_at_ret),
            "starting_buckets_usd": {
                "cash": _clean_zero(float(init_buckets[0])),
                "taxable_brokerage": _clean_zero(float(init_buckets[1])),
                "other_investments": _clean_zero(float(init_buckets[2])),
                "private_pensions": _clean_zero(float(init_buckets[3] + init_buckets[4] + init_buckets[5])),
            },
            "initial_withdrawal_rate_pct": round(initial_wr_pct, 2),
            "fx_usd_per_eur_stressed": round(fx_stressed, 6),
            "spend_fx_currency": spend_ccy,
            "spend_fx_usd_rate": round(spend_fx_usd, 8),
            "spend_fx_usd_stressed": round(spend_fx_stressed, 8),
            "mortgage_payoff_events": mortgage_payoff_events,
            "lifetime_total_withdraw_usd": _clean_zero(lifetime_total_withdraw),
            "lifetime_estimated_cap_gains_tax_usd": _clean_zero(lifetime_cg_tax),
            "lifetime_estimated_income_tax_usd": _clean_zero(lifetime_inc_tax),
        },
        "safe_withdrawal_guide": safe_withdrawal_guide,
        "trajectories": trajectories,
        "cashflow_bridge": cashflow_bridge,
        "historical_stress": historical_stress,
        "warnings": warnings,
        "advisory_disclaimer": ADVISORY_DISCLAIMER,
    }
