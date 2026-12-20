"""Deterministic Portfolio Analyst & Benchmark Comparison Engine.

Implements exact mathematical formulas from `design/04-financial-engines.md#2`:
- Chain-linked Time-Weighted Return (TWR) with Modified Dietz cashflow weighting
- Money-Weighted Return (XIRR) via bracketed Brent/secant-bisection solver
- CAGR (undefined for < 30 days), Annualized Volatility, Sharpe, Sortino
- Max Drawdown, Recovery Duration, and Underwater Drawdown series
- Beta, Jensen's Alpha, and Correlation vs. benchmarks (^GSPC, ^NDX, VT, VGK, AGG, 60/40, custom)
- Normalized Growth-of-10,000 comparison series in USD or EUR
- Portfolio X-Ray (weighted MER, dividend yield, currency, geography, sector, concentration)
"""

from __future__ import annotations

import json
import math
import statistics
from bisect import bisect_right
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any, Literal

from ..db.enums import AccountGroup, classify_account_group
from ..db.repository import LedgerRepository
from ..util.currency import DEFAULT_FX_USD_PER_EUR, SUPPORTED_DISPLAY_CURRENCIES, resolve_display_currency
from ..util.numbers import validate_finite
from .net_worth import compute_net_worth_summary
from .rebalancer import BROAD_FUND_TICKERS

VALID_TIMEFRAMES = {"1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"}
VALID_CURRENCIES = SUPPORTED_DISPLAY_CURRENCIES  # kept for callers/tests importing the old name

BENCHMARK_LABELS: dict[str, str] = {
    "^GSPC": "S&P 500",
    "^NDX": "Nasdaq-100",
    "VT": "MSCI / Total World (VT)",
    "VGK": "MSCI Europe (VGK)",
    "AGG": "US Aggregate Bond (AGG)",
    "60/40": "60/40 Balanced (S&P 500 / AGG)",
}


def _to_date(val: date | str) -> date:
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


# ── Pure Deterministic Financial Math Functions ───────────────────────────


def compute_twr(
    subperiods: list[tuple[float, float, float]],
    *,
    cf_timing: Literal["end", "start"] = "end",
    weights: list[float] | None = None,
) -> float | None:
    """Compute chain-linked Time-Weighted Return (TWR) across sub-periods.

    Each sub-period tuple is `(start_value, end_value, net_external_cashflow)`:
    - `cf_timing="end"` (weight=0.0): `R_i = (V_end - CF) / V_start - 1`
    - `cf_timing="start"` (weight=1.0): `R_i = V_end / (V_start + CF) - 1`
    - Explicit `weights` list (Modified Dietz `w_i in [0, 1]`):
      `R_i = (V_end - V_start - CF) / (V_start + w_i * CF)`
    """
    if not subperiods:
        return None
    if weights is not None and len(weights) != len(subperiods):
        raise ValueError("weights length must match subperiods length")

    growth = 1.0
    valid_periods = 0
    for idx, (v_start, v_end, cf) in enumerate(subperiods):
        w = weights[idx] if weights is not None else (1.0 if cf_timing == "start" else 0.0)
        denom = v_start + w * cf
        if denom <= 0.0:
            continue
        r_i = (v_end - v_start - cf) / denom
        if 1.0 + r_i <= 0.0:
            return -1.0
        growth *= 1.0 + r_i
        valid_periods += 1

    if valid_periods == 0:
        return None
    return growth - 1.0


def compute_xirr(
    cashflows: Sequence[tuple[date | str, float]],
    *,
    lower_bound: float = -0.9999,
    upper_bound: float = 10.0,
    tol: float = 1e-10,
    max_iter: int = 200,
) -> float | None:
    """Compute annualized Money-Weighted Return (XIRR) via bracketed root finding.

    Solves `sum_k CF_k / (1 + r)^((d_k - d_0)/365.0) = 0` inside `[lower_bound, upper_bound]`.
    Cashflows follow investor sign convention: deposits/initial outlay < 0, ending value/withdrawals > 0.
    Returns `None` if cashflows lack both positive and negative flows or do not span > 0 days.
    """
    if len(cashflows) < 2:
        return None

    parsed = sorted(((_to_date(d), float(cf)) for d, cf in cashflows if abs(float(cf)) > 1e-12), key=lambda x: x[0])
    if len(parsed) < 2:
        return None

    has_pos = any(cf > 0 for _, cf in parsed)
    has_neg = any(cf < 0 for _, cf in parsed)
    if not (has_pos and has_neg):
        return None

    d0 = parsed[0][0]
    total_days = (parsed[-1][0] - d0).days
    if total_days <= 0:
        return None

    exponents = [((d - d0).days / 365.0, cf) for d, cf in parsed]

    def npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return math.inf
        total = 0.0
        for t_yr, cf in exponents:
            total += cf / (base**t_yr)
        return total

    # Scan ordered grid points to locate a bracket closest to realistic returns (near 0%)
    grid = [
        lower_bound, -0.99, -0.95, -0.8, -0.5, -0.25, -0.1,
        0.0, 0.05, 0.1, 0.2, 0.4, 0.75, 1.5, 3.0, 6.0, upper_bound,
    ]
    grid = sorted({r for r in grid if lower_bound <= r <= upper_bound})

    brackets: list[tuple[float, float, float, float]] = []
    prev_r = grid[0]
    prev_v = npv(prev_r)
    if abs(prev_v) < tol:
        return prev_r
    for r in grid[1:]:
        val = npv(r)
        if abs(val) < tol:
            return r
        if math.isfinite(prev_v) and math.isfinite(val) and prev_v * val < 0.0:
            brackets.append((prev_r, r, prev_v, val))
        prev_r, prev_v = r, val

    if not brackets:
        return None

    # Prefer the bracket whose midpoint is closest to 0.0
    a, b, fa, fb = min(brackets, key=lambda br: abs(0.5 * (br[0] + br[1])))
    scale = max(1.0, max(abs(cf) for _, cf in parsed))
    npv_tol = tol * scale

    # Illinois-modified regula falsi with safeguarded bisection fallback (immune to convex endpoint stalls)
    last_side = 0
    for step in range(max_iter):
        if abs(fb) < npv_tol or abs(b - a) < tol:
            return b if abs(fb) <= abs(fa) else a
        # Force bisection every 4th step or when secant denominator is ill-conditioned
        if step % 4 == 3 or abs(fb - fa) <= 1e-18:
            s = 0.5 * (a + b)
        else:
            s = b - fb * (b - a) / (fb - fa)
            lo, hi = (a, b) if a < b else (b, a)
            if not (lo < s < hi):
                s = 0.5 * (a + b)
        fs = npv(s)
        if abs(fs) < npv_tol:
            return s
        if fa * fs < 0.0:
            b, fb = s, fs
            if last_side == -1:
                fa *= 0.5
            last_side = -1
        else:
            a, fa = s, fs
            if last_side == 1:
                fb *= 0.5
            last_side = 1

    return a if abs(npv(a)) <= abs(npv(b)) else b


def compute_cagr(twr: float | None, days: int) -> float | None:
    """Compute Compound Annual Growth Rate; returns `None` when `days < 30`."""
    if twr is None or days < 30 or (1.0 + twr) <= 0.0:
        return None
    return (1.0 + twr) ** (365.25 / float(days)) - 1.0


def compute_volatility(returns: list[float], periods_per_year: float) -> float | None:
    """Annualized sample volatility (`ddof=1`)."""
    if len(returns) < 2 or periods_per_year <= 0.0:
        return None
    return statistics.stdev(returns) * math.sqrt(periods_per_year)


def compute_sharpe(
    returns: list[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> float | None:
    """Annualized Sharpe ratio `(mean(r) * P - r_f) / sigma_ann`."""
    vol = compute_volatility(returns, periods_per_year)
    if vol is None or vol <= 1e-12:
        return None
    ann_return = statistics.fmean(returns) * periods_per_year
    return (ann_return - risk_free_rate) / vol


def compute_sortino(
    returns: list[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> float | None:
    """Annualized Sortino ratio using downside deviation below `r_f / P`."""
    if len(returns) < 2 or periods_per_year <= 0.0:
        return None
    rf_period = risk_free_rate / periods_per_year
    downside_sq = [min(r - rf_period, 0.0) ** 2 for r in returns]
    mean_downside_sq = sum(downside_sq) / len(returns)
    downside_ann = math.sqrt(mean_downside_sq) * math.sqrt(periods_per_year)
    if downside_ann <= 1e-12:
        return None
    ann_return = statistics.fmean(returns) * periods_per_year
    return (ann_return - risk_free_rate) / downside_ann


def compute_drawdown_series(
    dates: list[str],
    wealth_values: list[float],
) -> tuple[list[dict[str, Any]], float, dict[str, Any] | None]:
    """Compute underwater drawdown series, Max Drawdown (<= 0), and peak/trough/recovery info."""
    if not dates or len(dates) != len(wealth_values):
        return [], 0.0, None

    series: list[dict[str, Any]] = []
    running_peak = -math.inf
    running_peak_date = dates[0]

    max_dd = 0.0
    max_peak_date: str | None = None
    max_trough_date: str | None = None
    max_trough_idx = -1
    max_peak_val = 0.0

    for idx, (dt, val) in enumerate(zip(dates, wealth_values, strict=True)):
        if val > running_peak:
            running_peak = val
            running_peak_date = dt
        dd = ((val - running_peak) / running_peak) if running_peak > 0.0 else 0.0
        dd = min(0.0, dd)
        series.append({"date": dt, "drawdown_pct": round(dd * 100.0, 2)})
        if dd < max_dd:
            max_dd = dd
            max_peak_date = running_peak_date
            max_trough_date = dt
            max_trough_idx = idx
            max_peak_val = running_peak

    detail: dict[str, Any] | None = None
    if max_trough_idx >= 0 and max_peak_date and max_trough_date:
        recovery_date: str | None = None
        recovery_days: int | None = None
        for dt, val in zip(dates[max_trough_idx + 1 :], wealth_values[max_trough_idx + 1 :], strict=True):
            if val >= max_peak_val - 1e-9:
                recovery_date = dt
                recovery_days = (_to_date(dt) - _to_date(max_peak_date)).days
                break
        detail = {
            "max_drawdown_pct": round(max_dd * 100.0, 2),
            "peak_date": max_peak_date,
            "trough_date": max_trough_date,
            "recovery_date": recovery_date,
            "recovery_days": recovery_days,
        }

    return series, max_dd, detail


def compute_alpha_beta(
    port_returns: list[float],
    bench_returns: list[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> tuple[float | None, float | None, float | None]:
    """Compute annualized Jensen's Alpha, Beta, and Pearson correlation vs. a benchmark."""
    n = min(len(port_returns), len(bench_returns))
    if n < 2 or periods_per_year <= 0.0:
        return None, None, None
    rp = port_returns[:n]
    rb = bench_returns[:n]
    mean_p = statistics.fmean(rp)
    mean_b = statistics.fmean(rb)

    cov = sum((p - mean_p) * (b - mean_b) for p, b in zip(rp, rb, strict=True)) / (n - 1)
    var_b = sum((b - mean_b) ** 2 for b in rb) / (n - 1)
    var_p = sum((p - mean_p) ** 2 for p in rp) / (n - 1)

    if var_b <= 1e-15:
        return None, None, None

    beta = cov / var_b
    rf_p = risk_free_rate / periods_per_year
    alpha_ann = ((mean_p - rf_p) - beta * (mean_b - rf_p)) * periods_per_year
    corr = (cov / math.sqrt(var_p * var_b)) if var_p > 1e-15 else None
    return alpha_ann, beta, corr


# ── Internal Series Alignment & Repository Integration ────────────────────


def _infer_periods_per_year(dates: list[str]) -> tuple[float, str]:
    if len(dates) < 2:
        return 12.0, "insufficient"
    gaps = [(_to_date(dates[i]) - _to_date(dates[i - 1])).days for i in range(1, len(dates))]
    positive_gaps = [g for g in gaps if g > 0]
    if not positive_gaps:
        return 12.0, "insufficient"
    med = statistics.median(positive_gaps)
    if med <= 5:
        return 252.0, "daily"
    if med <= 10:
        return 52.0, "weekly"
    if med <= 45:
        return 12.0, "monthly"
    if med <= 120:
        return 4.0, "quarterly"
    return max(1.0, 365.25 / med), "irregular"


def _timeframe_start(end_dt: date, timeframe: str) -> date | None:
    if timeframe == "ALL":
        return None
    if timeframe == "1M":
        return end_dt - timedelta(days=31)
    if timeframe == "3M":
        return end_dt - timedelta(days=92)
    if timeframe == "YTD":
        return date(end_dt.year, 1, 1)
    if timeframe == "1Y":
        return end_dt - timedelta(days=366)
    if timeframe == "3Y":
        return end_dt - timedelta(days=365 * 3 + 1)
    if timeframe == "5Y":
        return end_dt - timedelta(days=365 * 5 + 2)
    return None


def _lookup_prior(sorted_dates: list[str], values: list[float], target_date: str) -> float | None:
    """Return value at the latest date <= target_date (carry-forward), or None if target precedes series."""
    if not sorted_dates:
        return None
    idx = bisect_right(sorted_dates, target_date) - 1
    if idx < 0:
        return None
    return values[idx]


def _lookup_nearest_fx(fx_dates: list[str], fx_vals: list[float], target_date: str, fallback: float) -> float:
    val = _lookup_prior(fx_dates, fx_vals, target_date)
    if val is not None and val > 0:
        return val
    if fx_vals and fx_vals[0] > 0:
        return fx_vals[0]
    return fallback if fallback > 0 else DEFAULT_FX_USD_PER_EUR


def _load_benchmark_series_on_dates(
    repo: LedgerRepository,
    symbol: str,
    target_dates: list[str],
    *,
    display_currency: str,
    fx_dates: list[str],
    fx_vals: list[float],
    fallback_fx: float,
    custom_weights: dict[str, float] | None = None,
) -> tuple[list[float | None] | None, str | None]:
    """Align a single or blended benchmark series onto `target_dates`.

    Supports partial-window overlap gracefully (leading `None` entries when benchmark
    history starts after `target_dates[0]`, provided at least 2 overlapping dates exist).
    """
    if symbol == "60/40":
        weights = {"^GSPC": 0.60, "AGG": 0.40}
    elif custom_weights:
        weights = custom_weights
    else:
        weights = None

    if weights is not None:
        for k, w in weights.items():
            if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(float(w)) or float(w) <= 0.0:
                return None, f"Benchmark '{symbol}' component weight for '{k}' must be a finite positive number."
        total_w = sum(float(w) for w in weights.values())
        if not math.isfinite(total_w) or total_w <= 0:
            return None, f"Benchmark '{symbol}' has non-positive component weights."
        norm_w = {k: v / total_w for k, v in weights.items()}
        component_raw: dict[str, list[float | None]] = {}
        for comp_sym in norm_w:
            vals, warn = _load_benchmark_series_on_dates(
                repo,
                comp_sym,
                target_dates,
                display_currency=display_currency,
                fx_dates=fx_dates,
                fx_vals=fx_vals,
                fallback_fx=fallback_fx,
            )
            if vals is None:
                return None, f"Blended benchmark '{symbol}' unavailable: missing component '{comp_sym}' ({warn or 'no data'})."
            component_raw[comp_sym] = vals

        first_valid = next(
            (
                idx
                for idx in range(len(target_dates))
                if all(component_raw[c][idx] is not None for c in norm_w)
            ),
            None,
        )
        if first_valid is None or len(target_dates) - first_valid < 2:
            return None, f"Blended benchmark '{symbol}' has fewer than 2 overlapping valuation points."

        composite: list[float | None] = [None] * first_valid + [1.0]
        for i in range(first_valid + 1, len(target_dates)):
            period_ret = 0.0
            for comp_sym, w in norm_w.items():
                prev_v = component_raw[comp_sym][i - 1]
                curr_v = component_raw[comp_sym][i]
                if prev_v is None or curr_v is None or prev_v <= 0:
                    return None, f"Blended benchmark '{symbol}' has missing data at {target_dates[i]}."
                period_ret += w * ((curr_v / prev_v) - 1.0)
            composite.append((composite[-1] or 1.0) * (1.0 + period_ret))

        note = (
            f"Aligned from {target_dates[first_valid]} (benchmark history begins after window start)."
            if first_valid > 0
            else None
        )
        return composite, note

    rows = repo.list_benchmark_prices(symbol)
    if len(rows) < 2:
        return None, f"No cached historical prices for '{symbol}'. Run GLOBAL market sync first."

    b_dates = [str(r["as_of_date"]) for r in rows]
    b_prices = [float(r["adj_close"]) for r in rows]
    b_ccy = str(rows[-1].get("currency") or "USD").upper()

    b_fx_dates: list[str] = []
    b_fx_vals: list[float] = []
    b_fx_fallback = 1.0
    if b_ccy != display_currency and b_ccy != "USD":
        b_fx_rows = repo.list_fx_rates_to_usd(b_ccy)
        b_fx_dates = [str(r["as_of_date"]) for r in b_fx_rows]
        b_fx_vals = [float(r["rate"]) for r in b_fx_rows]
        b_fx_latest, _ = repo.get_latest_fx_rate(b_ccy, "USD")
        b_fx_fallback = b_fx_latest if (math.isfinite(b_fx_latest) and b_fx_latest > 0.0) else 1.0

    aligned: list[float | None] = []
    valid_count = 0
    first_valid_idx: int | None = None
    for idx, dt in enumerate(target_dates):
        px = _lookup_prior(b_dates, b_prices, dt)
        if px is None or px <= 0:
            aligned.append(None)
            continue
        if b_ccy != display_currency:
            if b_ccy == "USD":
                fx = _lookup_nearest_fx(fx_dates, fx_vals, dt, fallback_fx)
                px = px / fx
            elif display_currency == "USD":
                b_fx = _lookup_nearest_fx(b_fx_dates, b_fx_vals, dt, b_fx_fallback)
                px = px * b_fx
            else:
                b_fx = _lookup_nearest_fx(b_fx_dates, b_fx_vals, dt, b_fx_fallback)
                disp_fx = _lookup_nearest_fx(fx_dates, fx_vals, dt, fallback_fx)
                px = (px * b_fx) / disp_fx
        aligned.append(px)
        valid_count += 1
        if first_valid_idx is None:
            first_valid_idx = idx

    if valid_count < 2 or first_valid_idx is None:
        return None, f"Benchmark '{symbol}' starts on {b_dates[0]}, with fewer than 2 overlapping points."

    note = (
        f"Aligned from {target_dates[first_valid_idx]} (benchmark history starts on {b_dates[0]})."
        if first_valid_idx > 0
        else None
    )
    return aligned, note


def _compute_portfolio_xray(
    repo: LedgerRepository,
    *,
    fx_usd_per_eur: float,
    single_stock_limit_pct: float = 10.0,
) -> tuple[dict[str, Any], list[str]]:
    """Compute weighted MER, yield, currency/geo/sector breakdown, concentration & top holdings."""
    holdings = repo.list_latest_holdings(primary_only=True)
    fx_warnings: set[str] = set()

    total_usd = 0.0
    mer_num = 0.0
    mer_covered_usd = 0.0
    yield_num = 0.0
    yield_covered_usd = 0.0

    by_currency: dict[str, float] = {}
    by_geography: dict[str, float] = {}
    by_sector: dict[str, float] = {}
    by_category: dict[str, float] = {}
    aggregated: dict[str, dict[str, Any]] = {}

    for h in holdings:
        ccy = str(h.get("currency") or "USD").upper()
        mv_local = float(h.get("market_value_local") or 0.0)
        if mv_local != 0.0:
            mv_usd, warn = repo.convert_to_usd(mv_local, ccy)
            if warn:
                fx_warnings.add(warn)
        else:
            mv_usd = float(h.get("market_value_usd") or 0.0)

        if mv_usd <= 0.0:
            continue

        cost_local = float(h.get("cost_basis_local") or 0.0)
        cost_usd, c_warn = repo.convert_to_usd(cost_local, ccy) if cost_local > 0 else (0.0, None)
        if c_warn:
            fx_warnings.add(c_warn)

        total_usd += mv_usd
        mer = h.get("expense_ratio_bps")
        if mer is not None:
            mer_num += mv_usd * float(mer)
            mer_covered_usd += mv_usd
        dy = h.get("dividend_yield_pct")
        if dy is not None:
            yield_num += mv_usd * float(dy)
            yield_covered_usd += mv_usd

        geo = str(h.get("geography") or "Unclassified")
        sec = str(h.get("sector") or "Unclassified")
        cat = str(h.get("asset_category") or "Uncategorized")
        by_currency[ccy] = by_currency.get(ccy, 0.0) + mv_usd
        by_geography[geo] = by_geography.get(geo, 0.0) + mv_usd
        by_sector[sec] = by_sector.get(sec, 0.0) + mv_usd
        by_category[cat] = by_category.get(cat, 0.0) + mv_usd

        norm = str(h["normalized_ticker"])
        entry = aggregated.setdefault(
            norm,
            {
                "ticker": norm,
                "name": h.get("name") or norm,
                "category": cat,
                "currency": ccy,
                "quantity": 0.0,
                "value_usd": 0.0,
                "cost_basis_usd": 0.0,
                "has_missing_basis": False,
                "expense_ratio_bps": mer,
                "dividend_yield_pct": dy,
                "geography": geo,
                "sector": sec,
            },
        )
        entry["quantity"] += float(h.get("quantity") or 0.0)
        entry["value_usd"] += mv_usd
        if cost_local > 0:
            entry["cost_basis_usd"] += cost_usd
        else:
            entry["has_missing_basis"] = True
        if entry["expense_ratio_bps"] is None and mer is not None:
            entry["expense_ratio_bps"] = mer
        if entry["dividend_yield_pct"] is None and dy is not None:
            entry["dividend_yield_pct"] = dy

    weighted_mer_bps = (mer_num / mer_covered_usd) if mer_covered_usd > 0 else 0.0
    mer_coverage_pct = (mer_covered_usd / total_usd * 100.0) if total_usd > 0 else 0.0
    # Compute annual fee/dividend estimates strictly on metadata-covered holdings (no blind extrapolation)
    est_annual_fee_usd = mer_num / 10000.0
    weighted_yield_pct = (yield_num / yield_covered_usd) if yield_covered_usd > 0 else 0.0
    yield_coverage_pct = (yield_covered_usd / total_usd * 100.0) if total_usd > 0 else 0.0
    est_annual_div_usd = yield_num / 100.0

    def _to_breakdown(mapping: dict[str, float]) -> list[dict[str, Any]]:
        return [
            {
                "name": k,
                "value_usd": round(v, 2),
                "weight_pct": round((v / total_usd * 100.0) if total_usd > 0 else 0.0, 2),
            }
            for k, v in sorted(mapping.items(), key=lambda kv: kv[1], reverse=True)
        ]

    top_holdings: list[dict[str, Any]] = []
    concentration_alerts: list[dict[str, Any]] = []
    for item in sorted(aggregated.values(), key=lambda x: x["value_usd"], reverse=True):
        w_pct = (item["value_usd"] / total_usd * 100.0) if total_usd > 0 else 0.0
        basis = item["cost_basis_usd"]
        unrl_usd = (item["value_usd"] - basis) if (basis > 0 and not item["has_missing_basis"]) else None
        unrl_pct = ((unrl_usd / basis) * 100.0) if (unrl_usd is not None and basis > 0) else None
        top_holdings.append(
            {
                "ticker": item["ticker"],
                "name": item["name"],
                "category": item["category"],
                "currency": item["currency"],
                "quantity": round(item["quantity"], 4),
                "value_usd": round(item["value_usd"], 2),
                "weight_pct": round(w_pct, 2),
                "unrealized_gain_usd": round(unrl_usd, 2) if unrl_usd is not None else None,
                "unrealized_gain_pct": round(unrl_pct, 2) if unrl_pct is not None else None,
                "expense_ratio_bps": item["expense_ratio_bps"],
                "dividend_yield_pct": item["dividend_yield_pct"],
                "geography": item["geography"],
                "sector": item["sector"],
            }
        )

        mer = item["expense_ratio_bps"]
        t_up = str(item["ticker"]).upper()
        is_single = (mer == 0.0) or (
            mer is None
            and t_up not in BROAD_FUND_TICKERS
            and not t_up.startswith(("CASH:", "MANUAL:", "TR-"))
        )
        if is_single and w_pct >= single_stock_limit_pct:
            concentration_alerts.append(
                {
                    "ticker": item["ticker"],
                    "name": item["name"],
                    "value_usd": round(item["value_usd"], 2),
                    "weight_pct": round(w_pct, 2),
                    "limit_pct": single_stock_limit_pct,
                    "note": f"Single-stock weight ({w_pct:.1f}%) exceeds {single_stock_limit_pct:.1f}% threshold.",
                }
            )

    xray = {
        "total_investable_usd": round(total_usd, 2),
        "total_investable_eur": round(total_usd / fx_usd_per_eur if fx_usd_per_eur > 0 else total_usd, 2),
        "holdings_count": len(aggregated),
        "weighted_expense_ratio_bps": round(weighted_mer_bps, 2),
        "mer_coverage_pct": round(mer_coverage_pct, 1),
        "estimated_annual_fee_usd": round(est_annual_fee_usd, 2),
        "weighted_dividend_yield_pct": round(weighted_yield_pct, 2),
        "yield_coverage_pct": round(yield_coverage_pct, 1),
        "estimated_annual_dividends_usd": round(est_annual_div_usd, 2),
        "currency_breakdown": _to_breakdown(by_currency),
        "geography_breakdown": _to_breakdown(by_geography),
        "sector_breakdown": _to_breakdown(by_sector),
        "asset_category_breakdown": _to_breakdown(by_category),
        "concentration_alerts": concentration_alerts,
        "top_holdings": top_holdings[:15],
    }
    return xray, sorted(fx_warnings)


def analyze_portfolio_performance(
    repo: LedgerRepository,
    *,
    timeframe: Literal["1M", "3M", "YTD", "1Y", "3Y", "5Y", "ALL"] = "1Y",
    benchmarks: list[str] | None = None,
    currency: str = "USD",
    risk_free_rate: float = 0.04,
    custom_benchmark: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Compute portfolio TWR, XIRR, risk/return metrics, benchmark comparisons, and X-Ray."""
    tf = timeframe.upper()
    if tf not in VALID_TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Expected one of {sorted(VALID_TIMEFRAMES)}.")
    risk_free_rate = validate_finite("risk_free_rate", risk_free_rate, min_val=-0.5, max_val=1.0)
    if custom_benchmark is not None:
        for bm_k, bm_w in custom_benchmark.items():
            validate_finite(f"custom_benchmark[{bm_k!r}]", bm_w)

    display_ccy = resolve_display_currency(currency)
    fx_rates_usd, fx_as_of_by_ccy = repo.get_display_fx_rates()
    fx_rate, fx_as_of = repo.get_latest_fx_rate("EUR", "USD")
    display_fx_as_of = fx_as_of if display_ccy == "USD" else fx_as_of_by_ccy.get(display_ccy, fx_as_of)
    disp_fx_latest = fx_rates_usd.get(display_ccy, 1.0)
    disp_fx_rows = repo.list_fx_rates_to_usd(display_ccy) if display_ccy != "USD" else []
    fx_dates = [str(r["as_of_date"]) for r in disp_fx_rows]
    fx_vals = [float(r["rate"]) for r in disp_fx_rows]
    eur_fx_rows = disp_fx_rows if display_ccy == "EUR" else repo.list_fx_rates_to_usd("EUR")
    eur_fx_dates = [str(r["as_of_date"]) for r in eur_fx_rows]
    eur_fx_vals = [float(r["rate"]) for r in eur_fx_rows]

    req_benchmarks = list(dict.fromkeys(benchmarks if benchmarks is not None else ["^GSPC", "^NDX"]))
    if custom_benchmark and "CUSTOM" not in req_benchmarks:
        req_benchmarks.append("CUSTOM")

    # 1. Build investable portfolio valuation history from net_worth_snapshots + live computed today
    nw = compute_net_worth_summary(repo, currency=display_ccy)
    raw_snaps = [
        s
        for s in nw.get("history", [])
        if (float(s.get("brokers_usd") or 0.0) + float(s.get("retirement_usd") or 0.0)) > 0.0
    ]

    warnings: list[str] = list(nw.get("fx_warnings") or [])
    xray, xray_fx_warns = _compute_portfolio_xray(repo, fx_usd_per_eur=fx_rate)
    for w in xray_fx_warns:
        if w not in warnings:
            warnings.append(w)

    available_benchmarks = sorted(set(repo.list_available_benchmarks()) | {"60/40"})

    if len(raw_snaps) < 2:
        warnings.append(
            "Fewer than 2 historical broker snapshots exist in the local ledger; "
            "performance ratios require at least 2 dated valuation points."
        )
        return {
            "timeframe": tf,
            "currency": display_ccy,
            "fx_usd_per_eur": round(fx_rate, 6),
            "fx_rates_usd": fx_rates_usd,
            "fx_as_of": display_fx_as_of,
            "start_date": raw_snaps[0]["as_of_date"] if raw_snaps else None,
            "end_date": raw_snaps[-1]["as_of_date"] if raw_snaps else None,
            "data_points": len(raw_snaps),
            "series_frequency": "insufficient",
            "risk_free_rate_pct": round(risk_free_rate * 100.0, 2),
            "metrics": {
                "twr_pct": None,
                "xirr_pct": None,
                "cagr_pct": None,
                "volatility_pct": None,
                "sharpe_ratio": None,
                "sortino_ratio": None,
                "max_drawdown_pct": None,
                "drawdown_detail": None,
            },
            "benchmarks": [],
            "available_benchmarks": available_benchmarks,
            "growth_series": [],
            "underwater_series": [],
            "correlation_matrix": {},
            "xray": xray,
            "warnings": warnings,
            "advisory_disclaimer": (
                "Analytical performance estimates based on local SQLite snapshots and cached market data. "
                "Verify official tax-lot and brokerage statements before making investment decisions."
            ),
        }

    # 2. Slice snapshots to requested timeframe, keeping 1 anchor snapshot prior to cutoff if needed
    latest_dt = _to_date(raw_snaps[-1]["as_of_date"])
    cutoff = _timeframe_start(latest_dt, tf)
    if cutoff is not None:
        cutoff_str = cutoff.isoformat()
        in_window = [s for s in raw_snaps if s["as_of_date"] >= cutoff_str]
        prior = [s for s in raw_snaps if s["as_of_date"] < cutoff_str]
        if prior and (len(in_window) < 2 or in_window[0]["as_of_date"] > cutoff_str):
            window_snaps = [prior[-1], *in_window]
        else:
            window_snaps = in_window
    else:
        window_snaps = raw_snaps

    if len(window_snaps) < 2:
        window_snaps = raw_snaps[-2:]

    dates = [str(s["as_of_date"]) for s in window_snaps]
    # Load per-account broker valuation maps from raw net_worth_snapshots.coverage_json for same-store returns.
    # For an unpersisted synthetic today row, synthesize live per-account broker values so same-store holds on the final step.
    raw_db_snaps_by_date = {str(r["as_of_date"]): r for r in repo.list_net_worth_snapshots()}
    live_today_str = str(nw.get("as_of_date") or "")[:10]
    live_broker_map: dict[str, float] | None = None
    if live_today_str and live_today_str not in raw_db_snaps_by_date:
        live_broker_map = {}
        live_holdings_by_acct: dict[str, float] = {}
        for h in repo.list_latest_holdings(primary_only=True):
            aid = str(h["account_id"])
            live_holdings_by_acct[aid] = live_holdings_by_acct.get(aid, 0.0) + float(h.get("market_value_usd") or 0.0)
        for acc in repo.list_accounts(active_only=True):
            if not (acc["include_in_net_worth"] and acc["is_dedup_primary"]):
                continue
            if classify_account_group(acc.get("account_type"), tax_bucket=acc.get("tax_bucket")) not in {
                AccountGroup.BROKER,
                AccountGroup.RETIREMENT,
            }:
                continue
            aid = str(acc["id"])
            cash_u, _ = repo.convert_to_usd(float(acc.get("balance_local") or 0.0), str(acc.get("currency") or "USD"))
            live_broker_map[aid] = round(live_holdings_by_acct.get(aid, 0.0) + cash_u, 2)

    acct_maps_by_idx: list[dict[str, float] | None] = []
    snap_fx_by_idx: list[float] = []
    port_values: list[float] = []
    for s in window_snaps:
        dt_s = str(s["as_of_date"])
        v_usd = float(s.get("brokers_usd") or 0.0) + float(s.get("retirement_usd") or 0.0)
        if display_ccy == "USD":
            s_fx = 1.0
        elif display_ccy == "EUR":
            s_fx = float(s.get("fx_usd_per_eur") or 0.0)
            if s_fx <= 0.0:
                s_fx = _lookup_nearest_fx(fx_dates, fx_vals, dt_s, disp_fx_latest)
        else:
            s_fx = float(s.get("fx_usd_per_display") or 0.0)
            if s_fx <= 0.0:
                s_fx = _lookup_nearest_fx(fx_dates, fx_vals, dt_s, disp_fx_latest)
        snap_fx_by_idx.append(s_fx)
        port_values.append(v_usd / s_fx)

        acct_map: dict[str, float] | None = None
        db_row = raw_db_snaps_by_date.get(dt_s)
        raw_cov = db_row.get("coverage_json") if db_row else None
        if isinstance(raw_cov, str) and raw_cov.strip():
            try:
                parsed_cov = json.loads(raw_cov)
                if isinstance(parsed_cov, dict) and isinstance(parsed_cov.get("broker_values_by_account_usd"), dict):
                    acct_map = {
                        str(k): float(v)
                        for k, v in parsed_cov["broker_values_by_account_usd"].items()
                        if math.isfinite(float(v))
                    }
            except (json.JSONDecodeError, TypeError, ValueError):
                acct_map = None
        elif db_row is None and dt_s == live_today_str and live_broker_map is not None:
            acct_map = live_broker_map
        acct_maps_by_idx.append(acct_map)

    # 3. Gather external brokerage deposits/withdrawals inside [dates[0], dates[-1]]
    broker_account_ids = [
        a["id"]
        for a in repo.list_accounts(active_only=True)
        if classify_account_group(a.get("account_type"), tax_bucket=a.get("tax_bucket"))
        in {AccountGroup.BROKER, AccountGroup.RETIREMENT}
        and a["is_dedup_primary"]
        and a["include_in_net_worth"]
    ]
    ext_txs = (
        repo.list_transactions(
            start_date=dates[0],
            end_date=dates[-1],
            account_ids=broker_account_ids,
            tx_types=["deposit", "withdrawal"],
            exclude_internal=True,
        )
        if broker_account_ids
        else []
    )

    # Convert external cashflows into display_currency (+ = contribution into portfolio, - = withdrawal)
    # Use native local amount when transaction currency already matches display_currency, else historical FX!
    dated_cfs: list[tuple[date, float, str]] = []
    for tx in ext_txs:
        tx_dt = _to_date(tx["booking_date"])
        if tx_dt <= _to_date(dates[0]) or tx_dt > _to_date(dates[-1]):
            continue
        tx_ccy = str(tx.get("currency") or "USD").upper()
        amt_local = float(tx["amount_local"])
        if tx_ccy == display_ccy:
            amt_val = amt_local
        elif tx_ccy == "EUR" and display_ccy == "USD":
            tx_fx = _lookup_nearest_fx(eur_fx_dates, eur_fx_vals, tx["booking_date"], fx_rate)
            amt_val = float(tx["amount_usd"]) if tx.get("amount_usd") is not None else (amt_local * tx_fx)
        elif tx_ccy == "USD" and display_ccy == "EUR":
            tx_fx = _lookup_nearest_fx(eur_fx_dates, eur_fx_vals, tx["booking_date"], fx_rate)
            amt_val = float(tx["amount_eur"]) if tx.get("amount_eur") is not None else (amt_local / tx_fx)
        else:
            amt_usd = tx.get("amount_usd")
            if amt_usd is None:
                amt_usd, _ = repo.convert_to_usd(amt_local, tx_ccy)
            if display_ccy == "USD":
                amt_val = float(amt_usd)
            else:
                tx_disp_fx = _lookup_nearest_fx(fx_dates, fx_vals, tx["booking_date"], disp_fx_latest)
                amt_val = float(amt_usd) / tx_disp_fx

        if tx["tx_type"] == "withdrawal" and amt_val > 0:
            amt_val = -amt_val
        elif tx["tx_type"] == "deposit" and amt_val < 0:
            amt_val = abs(amt_val)
        dated_cfs.append((tx_dt, amt_val, str(tx["account_id"])))

    # 4. Build Modified Dietz sub-period returns & consistent TWR wealth index (single source of truth)
    aligned_port_returns: list[float | None] = []
    port_wealth: list[float] = [10000.0]
    twr_growth = 1.0
    valid_return_periods = 0
    used_same_store = False
    # Contributions (+) and withdrawals (-) as the investor sees them, including accounts entering/leaving coverage
    investor_cfs: list[tuple[date, float]] = []

    for i in range(1, len(dates)):
        d_prev = _to_date(dates[i - 1])
        d_curr = _to_date(dates[i])
        span = max(1, (d_curr - d_prev).days)

        prev_map = acct_maps_by_idx[i - 1]
        curr_map = acct_maps_by_idx[i]
        common_accts: set[str] | None = None
        if prev_map is not None and curr_map is not None and set(prev_map.keys()) != set(curr_map.keys()):
            shared = set(prev_map.keys()) & set(curr_map.keys())
            used_same_store = True
            entered_usd = sum(v for a, v in curr_map.items() if a not in shared)
            left_usd = sum(v for a, v in prev_map.items() if a not in shared)
            investor_cfs.append((d_curr, entered_usd / snap_fx_by_idx[i]))
            investor_cfs.append((d_prev, -(left_usd / snap_fx_by_idx[i - 1])))
            if not shared:
                # Zero overlapping broker accounts across this coverage transition -> skip sub-period cleanly
                aligned_port_returns.append(None)
                port_wealth.append(port_wealth[-1])
                continue
            common_accts = shared

        if common_accts is not None and prev_map is not None and curr_map is not None:
            v_start_usd = sum(prev_map[a] for a in common_accts)
            v_end_usd = sum(curr_map[a] for a in common_accts)
            v_start = v_start_usd / snap_fx_by_idx[i - 1]
            v_end = v_end_usd / snap_fx_by_idx[i]
            period_cfs = [(d, cf) for d, cf, aid in dated_cfs if d_prev < d <= d_curr and aid in common_accts]
        else:
            v_start = port_values[i - 1]
            v_end = port_values[i]
            period_cfs = [(d, cf) for d, cf, _ in dated_cfs if d_prev < d <= d_curr]

        investor_cfs.extend(period_cfs)
        net_cf = sum(cf for _, cf in period_cfs)
        weighted_cf = sum(((d_curr - d).days / float(span)) * cf for d, cf in period_cfs)

        denom = v_start + weighted_cf
        if denom > 0.0:
            r_i = max(-1.0, (v_end - v_start - net_cf) / denom)
            aligned_port_returns.append(r_i)
            twr_growth *= 1.0 + r_i
            valid_return_periods += 1
            port_wealth.append(max(0.0, port_wealth[-1] * (1.0 + r_i)))
        else:
            # Preserve 1:1 index alignment with `dates[1:]` while excluding invalid period from ratios
            aligned_port_returns.append(None)
            port_wealth.append(port_wealth[-1])

    if used_same_store:
        warnings.append(
            "Same-store sub-period returns were applied across partial-coverage reconstructed months "
            "so newly entering broker accounts do not distort TWR or risk metrics."
        )

    port_returns: list[float] = [r for r in aligned_port_returns if r is not None]

    # 5. Compute core portfolio return & risk metrics
    periods_per_year, freq_label = _infer_periods_per_year(dates)
    total_days = (_to_date(dates[-1]) - _to_date(dates[0])).days

    twr = (twr_growth - 1.0) if valid_return_periods > 0 else None
    cagr = compute_cagr(twr, total_days)
    vol = compute_volatility(port_returns, periods_per_year)
    sharpe = compute_sharpe(port_returns, periods_per_year, risk_free_rate=risk_free_rate)
    sortino = compute_sortino(port_returns, periods_per_year, risk_free_rate=risk_free_rate)
    underwater_series, max_dd, dd_detail = compute_drawdown_series(dates, port_wealth)

    # XIRR investor cashflows: initial value as outflow (-V0), deposits as outflow (-cf), ending value as inflow (+Vn)
    xirr_cfs: list[tuple[date, float]] = [(_to_date(dates[0]), -port_values[0])]
    for d, cf in investor_cfs:
        if cf != 0.0:
            xirr_cfs.append((d, -cf))
    xirr_cfs.append((_to_date(dates[-1]), port_values[-1]))
    xirr = compute_xirr(xirr_cfs)

    # 6. Align Benchmarks & Compute Relative Risk Metrics
    growth_rows: list[dict[str, Any]] = [
        {"date": dt, "portfolio": round(w, 2)} for dt, w in zip(dates, port_wealth, strict=True)
    ]
    benchmark_results: list[dict[str, Any]] = []
    returns_map: dict[str, list[float]] = {"Portfolio": port_returns}

    for sym in req_benchmarks:
        label = BENCHMARK_LABELS.get(sym, "Custom Blend" if sym == "CUSTOM" else sym)
        aligned_vals, b_warn = _load_benchmark_series_on_dates(
            repo,
            sym,
            dates,
            display_currency=display_ccy,
            fx_dates=fx_dates,
            fx_vals=fx_vals,
            fallback_fx=disp_fx_latest,
            custom_weights=custom_benchmark if sym == "CUSTOM" else None,
        )
        if aligned_vals is None:
            if b_warn:
                warnings.append(b_warn)
            benchmark_results.append(
                {
                    "symbol": sym,
                    "label": label,
                    "available": False,
                    "total_return_pct": None,
                    "cagr_pct": None,
                    "volatility_pct": None,
                    "sharpe_ratio": None,
                    "max_drawdown_pct": None,
                    "beta": None,
                    "alpha_ann_pct": None,
                    "correlation": None,
                    "excess_return_pct": None,
                    "note": b_warn,
                }
            )
            continue

        first_idx = next(idx for idx, v in enumerate(aligned_vals) if v is not None)
        overlap_vals = [float(v) for v in aligned_vals[first_idx:] if v is not None]
        overlap_dates = dates[first_idx:]
        overlap_port_aligned = aligned_port_returns[first_idx:]
        overlap_days = (_to_date(overlap_dates[-1]) - _to_date(overlap_dates[0])).days

        # Anchor benchmark to portfolio wealth at first_idx (10,000 when aligned from start)
        anchor_wealth = port_wealth[first_idx]
        base = overlap_vals[0]
        b_wealth = [anchor_wealth * (v / base) for v in overlap_vals]
        b_returns = [(overlap_vals[i] / overlap_vals[i - 1]) - 1.0 for i in range(1, len(overlap_vals))]
        paired = [
            (pr, br)
            for pr, br in zip(overlap_port_aligned, b_returns, strict=True)
            if pr is not None
        ]
        paired_p = [p for p, _ in paired]
        paired_b = [b for _, b in paired]
        if first_idx == 0 and len(paired_b) == len(port_returns):
            returns_map[sym] = paired_b

        for offset, bw in enumerate(b_wealth):
            growth_rows[first_idx + offset][sym] = round(bw, 2)

        b_twr = (overlap_vals[-1] / overlap_vals[0]) - 1.0
        b_cagr = compute_cagr(b_twr, overlap_days)
        b_vol = compute_volatility(b_returns, periods_per_year)
        b_sharpe = compute_sharpe(b_returns, periods_per_year, risk_free_rate=risk_free_rate)
        _, b_max_dd, _ = compute_drawdown_series(overlap_dates, b_wealth)
        alpha_ann, beta, corr = compute_alpha_beta(
            paired_p, paired_b, periods_per_year, risk_free_rate=risk_free_rate
        )
        overlap_port_twr = (port_wealth[-1] / port_wealth[first_idx]) - 1.0 if port_wealth[first_idx] > 0 else None
        excess = ((overlap_port_twr - b_twr) * 100.0) if overlap_port_twr is not None else None

        if b_warn:
            warnings.append(f"{label}: {b_warn}")

        benchmark_results.append(
            {
                "symbol": sym,
                "label": label,
                "available": True,
                "total_return_pct": round(b_twr * 100.0, 2),
                "cagr_pct": round(b_cagr * 100.0, 2) if b_cagr is not None else None,
                "volatility_pct": round(b_vol * 100.0, 2) if b_vol is not None else None,
                "sharpe_ratio": round(b_sharpe, 2) if b_sharpe is not None else None,
                "max_drawdown_pct": round(b_max_dd * 100.0, 2),
                "beta": round(beta, 2) if beta is not None else None,
                "alpha_ann_pct": round(alpha_ann * 100.0, 2) if alpha_ann is not None else None,
                "correlation": round(corr, 3) if corr is not None else None,
                "excess_return_pct": round(excess, 2) if excess is not None else None,
                "note": b_warn,
            }
        )

    # 7. Pairwise Correlation Matrix across Portfolio + available benchmarks
    corr_matrix: dict[str, dict[str, float | None]] = {}
    keys = list(returns_map.keys())
    for k1 in keys:
        corr_matrix[k1] = {}
        for k2 in keys:
            if k1 == k2:
                corr_matrix[k1][k2] = 1.0
            else:
                _, _, c_val = compute_alpha_beta(returns_map[k1], returns_map[k2], periods_per_year, risk_free_rate)
                corr_matrix[k1][k2] = round(c_val, 3) if c_val is not None else None

    if total_days < 30:
        warnings.append(f"Selected window spans {total_days} days (< 30d); CAGR is omitted.")

    return {
        "timeframe": tf,
        "currency": display_ccy,
        "fx_usd_per_eur": round(fx_rate, 6),
        "fx_rates_usd": fx_rates_usd,
        "fx_as_of": display_fx_as_of,
        "start_date": dates[0],
        "end_date": dates[-1],
        "data_points": len(dates),
        "series_frequency": freq_label,
        "risk_free_rate_pct": round(risk_free_rate * 100.0, 2),
        "metrics": {
            "twr_pct": round(twr * 100.0, 2) if twr is not None else None,
            "xirr_pct": round(xirr * 100.0, 2) if xirr is not None else None,
            "cagr_pct": round(cagr * 100.0, 2) if cagr is not None else None,
            "volatility_pct": round(vol * 100.0, 2) if vol is not None else None,
            "sharpe_ratio": round(sharpe, 2) if sharpe is not None else None,
            "sortino_ratio": round(sortino, 2) if sortino is not None else None,
            "max_drawdown_pct": round(max_dd * 100.0, 2),
            "drawdown_detail": dd_detail,
        },
        "benchmarks": benchmark_results,
        "available_benchmarks": available_benchmarks,
        "growth_series": growth_rows,
        "underwater_series": underwater_series,
        "correlation_matrix": corr_matrix,
        "xray": xray,
        "warnings": warnings,
        "advisory_disclaimer": (
            "Analytical performance estimates based on local SQLite snapshots and cached market data. "
            "Verify official tax-lot and brokerage statements before making investment decisions."
        ),
    }
