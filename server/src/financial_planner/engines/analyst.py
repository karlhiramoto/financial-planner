"""Deterministic Portfolio Analyst & Benchmark Comparison Engine.

Implements exact mathematical formulas from `design/04-financial-engines.md#2`:
- Chain-linked Time-Weighted Return (TWR) with Modified Dietz cashflow weighting
- Money-Weighted Return (XIRR) via bracketed Illinois regula-falsi / bisection solver
- Uniform-frequency month-end resampling for mixed daily/monthly windows (>= 180d)
- CAGR, Volatility, Sharpe, Sortino, Calmar, Ulcer Index / UPI, Omega Ratio
- Period Return Distribution, Skewness, and sample-gated Historical VaR/CVaR (95%)
- Max Drawdown, Recovery Duration, Underwater Drawdown series with benchmark overlays
- Full OLS Regression & Active Risk vs. benchmarks (^GSPC, ^NDX, VT, VGK, AGG, 60/40, custom):
  Beta, Jensen's Alpha, R², Alpha t-stat, Tracking Error, Information Ratio, Treynor,
  Geometric Up/Down Capture, Capture Ratio, Batting Average, Excess Return
- Tear Sheet series: Growth-of-10k, Calendar-Year & Monthly Returns, Rolling Analytics,
  Pairwise Correlation Matrix, FX Return Attribution, and XIRR-vs-CAGR Timing Gap
- Portfolio X-Ray: Weighted MER, yield, currency/geo/sector, HHI & Effective Holdings (N_eff),
  single-stock concentration, and Current-Mix Holdings-Weighted Risk from cached security prices
"""

from __future__ import annotations

import calendar
import json
import math
import statistics
from datetime import date, timedelta
from typing import Any, Literal

from ..connectors.market_data import normalize_ticker_for_yahoo
from ..constants import MAX_ANALYST_BENCHMARKS, RESERVED_ANALYST_SERIES_KEYS
from ..db.enums import AccountGroup, classify_account_group
from ..db.repository import LedgerRepository
from ..util.currency import (
    DEFAULT_FX_USD_PER_EUR,
    SUPPORTED_DISPLAY_CURRENCIES,
    resolve_display_currency,
)
from ..util.dates import utc_today
from ..util.numbers import validate_finite
from ._analyst_metrics import (
    _round_clean,
    _to_date,
    compute_alpha_beta,
    compute_benchmark_regression,
    compute_cagr,
    compute_calmar,
    compute_capture_ratios,
    compute_concentration_metrics,
    compute_drawdown_series,
    compute_omega_ratio,
    compute_percentile_linear,
    compute_return_distribution,
    compute_sharpe,
    compute_sortino,
    compute_twr,
    compute_ulcer_metrics,
    compute_volatility,
    compute_xirr,
)
from ._fx import lookup_nearest_fx as _lookup_nearest_fx_shared
from ._fx import lookup_prior as _lookup_prior
from ._valuation import is_single_stock_holding
from .net_worth import compute_net_worth_summary

__all__ = [
    "BENCHMARK_LABELS",
    "VALID_CURRENCIES",
    "VALID_TIMEFRAMES",
    "analyze_portfolio_performance",
    "compute_alpha_beta",
    "compute_benchmark_regression",
    "compute_cagr",
    "compute_calmar",
    "compute_capture_ratios",
    "compute_concentration_metrics",
    "compute_drawdown_series",
    "compute_omega_ratio",
    "compute_percentile_linear",
    "compute_return_distribution",
    "compute_sharpe",
    "compute_sortino",
    "compute_twr",
    "compute_ulcer_metrics",
    "compute_volatility",
    "compute_xirr",
]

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

MAX_MONTHLY_RETURN_ROWS = 120
MAX_ROLLING_SERIES_POINTS = 120
MAX_CHART_SERIES_POINTS = 400
MIN_MONTH_END_STATS_DAYS = 180
HOLDINGS_RISK_MIN_MONTHS = 6
HOLDINGS_RISK_MIN_COVERAGE_PCT = 50.0
# An account worth less than this is treated as absent from a snapshot, so emptying or funding it (e.g. a transfer
# between brokers) is an account leaving or entering coverage, never a -100% loss or an infinite gain
EMPTY_ACCOUNT_EPS_USD = 1.0


def _downsample_chart_series(
    rows: list[dict[str, Any]],
    *,
    max_points: int = MAX_CHART_SERIES_POINTS,
    anchor_indices: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Bound emitted chart series length while preserving start, end, and key peak/trough indices."""
    n = len(rows)
    if n <= max_points or max_points < 2:
        return rows
    anchors = {idx for idx in (anchor_indices or set()) if 0 <= idx < n}
    anchors.add(0)
    anchors.add(n - 1)
    step = (n - 1) / float(max_points - 1)
    picked = {round(i * step) for i in range(max_points)} | anchors
    ordered = sorted(picked)
    if len(ordered) > max_points:
        # Drop non-anchor points evenly if anchors pushed count slightly over max_points
        removable = [idx for idx in ordered if idx not in anchors]
        excess = len(ordered) - max_points
        if excess > 0 and removable:
            drop_step = len(removable) / float(excess)
            to_drop = {removable[int(i * drop_step)] for i in range(excess)}
            ordered = [idx for idx in ordered if idx not in to_drop]
    return [rows[idx] for idx in ordered]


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


def _lookup_nearest_fx(fx_dates: list[str], fx_vals: list[float], target_date: str, fallback: float) -> float:
    return _lookup_nearest_fx_shared(
        fx_dates, fx_vals, target_date, fallback, default_fallback=DEFAULT_FX_USD_PER_EUR
    )


def _month_end_sample(
    dates: list[str],
    port_wealth: list[float],
    aligned_port_returns: list[float | None],
) -> tuple[list[int], list[str], list[float | None]] | None:
    """Collapse a series to the latest observation per calendar month with chained returns (`None` when < 3 months)."""
    month_indices: list[int] = []
    for idx, dt_s in enumerate(dates):
        ym = dt_s[:7]
        if month_indices and dates[month_indices[-1]][:7] == ym:
            month_indices[-1] = idx
        else:
            month_indices.append(idx)

    # Drop a tiny trailing partial-month stub (< 15 days) from the statistical sample when >= 2 full months remain
    if len(month_indices) >= 4:
        tail_gap = (_to_date(dates[month_indices[-1]]) - _to_date(dates[month_indices[-2]])).days
        if tail_gap < 15:
            month_indices.pop()

    if len(month_indices) < 3:
        return None

    returns: list[float | None] = []
    for prev_idx, curr_idx in zip(month_indices, month_indices[1:], strict=False):
        if _ym_diff(dates[prev_idx][:7], dates[curr_idx][:7]) != 1:
            returns.append(None)
            continue
        sub_slice = aligned_port_returns[prev_idx:curr_idx]
        if any(r is not None for r in sub_slice) and port_wealth[prev_idx] > 0.0:
            returns.append(max(-1.0, (port_wealth[curr_idx] / port_wealth[prev_idx]) - 1.0))
        else:
            returns.append(None)
    return month_indices, [dates[idx] for idx in month_indices], returns


def _resample_for_statistics(
    dates: list[str],
    port_wealth: list[float],
    aligned_port_returns: list[float | None],
    *,
    raw_periods_per_year: float,
    raw_freq_label: str,
) -> tuple[list[int], list[str], list[float | None], float, str, bool]:
    """Normalize mixed daily + monthly/quarterly histories (>= 180d) to month-end intervals.

    Keeps short windows (< 180d) and uniform-cadence histories untouched so annualized
    volatility, Sharpe, Sortino, Beta, Alpha, and R² are not skewed by mixed spacing.
    """
    n = len(dates)
    native_indices = list(range(n))
    if n < 3:
        return native_indices, list(dates), list(aligned_port_returns), raw_periods_per_year, raw_freq_label, False

    total_days = (_to_date(dates[-1]) - _to_date(dates[0])).days
    gaps = [(_to_date(dates[i]) - _to_date(dates[i - 1])).days for i in range(1, n)]
    short_gaps = sum(1 for g in gaps if 0 < g <= 7)
    long_gaps = sum(1 for g in gaps if g >= 20)

    if total_days < MIN_MONTH_END_STATS_DAYS or short_gaps < 2 or long_gaps < 2:
        return native_indices, list(dates), list(aligned_port_returns), raw_periods_per_year, raw_freq_label, False

    sample = _month_end_sample(dates, port_wealth, aligned_port_returns)
    if sample is None:
        return native_indices, list(dates), list(aligned_port_returns), raw_periods_per_year, raw_freq_label, False

    month_indices, stat_dates, stat_returns = sample
    stat_ppy, stat_freq = _infer_periods_per_year(stat_dates)
    return month_indices, stat_dates, stat_returns, stat_ppy, stat_freq, True


def _last_day_of_month(ym: str) -> str:
    """Return the ISO calendar month-end date (`YYYY-MM-DD`) for `YYYY-MM`."""
    yr, mo = int(ym[:4]), int(ym[5:7])
    last_day = calendar.monthrange(yr, mo)[1]
    return date(yr, mo, last_day).isoformat()


def _good_friday(year: int) -> date:
    """Return Gregorian Good Friday for `year` (anonymous Meeus/Jones/Butcher Easter algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_val = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_val) // 451
    month, day_rem = divmod(h + l_val - 7 * m + 114, 31)
    return date(year, month, day_rem + 1) - timedelta(days=2)


def _last_weekday_of_month(ym: str) -> str:
    """Return the last non-Good-Friday/Memorial-Day weekday (`Mon`–`Fri`) of `YYYY-MM` as ISO `YYYY-MM-DD`."""
    yr, mo = int(ym[:4]), int(ym[5:7])
    dt = date(yr, mo, calendar.monthrange(yr, mo)[1])
    while (
        dt.weekday() >= 5
        or (mo == 3 and dt == _good_friday(yr))
        or (mo == 5 and dt.day == 31 and dt.weekday() == 0)
    ):
        dt -= timedelta(days=1)
    return dt.isoformat()


def _normalize_yfinance_monthly_bar_dates(rows: list[dict[str, Any]]) -> tuple[list[str], list[float]]:
    """Map day-01 `yfinance` monthly bars onto month-end trading days to prevent mid-month lookahead.

    Yahoo Finance `interval="1mo"` bars are stamped on `YYYY-MM-01` while holding the month-end close.
    Determines whether each `yfinance` day-01 bar is monthly using local spacing (no other bar in the
    same `YYYY-MM` and adjacent gaps `>= 20` days when neighbors exist) so mixed monthly+daily histories
    still normalize their monthly segment. Returns `(sorted_dates, prices)` with any same-date collisions
    deterministically deduplicated so `_lookup_prior` (`bisect_right`) always receives a strictly sorted axis.
    """
    raw_dates = [str(r["as_of_date"])[:10] for r in rows]
    raw_prices = [float(r["adj_close"]) for r in rows]
    if len(raw_dates) < 2:
        return raw_dates, raw_prices
    ym_counts: dict[str, int] = {}
    for dt_s in raw_dates:
        ym = dt_s[:7]
        ym_counts[ym] = ym_counts.get(ym, 0) + 1
    parsed_dts = [_to_date(d) for d in raw_dates]
    by_date: dict[str, float] = {}
    for idx, (row, dt_s, px) in enumerate(zip(rows, raw_dates, raw_prices, strict=True)):
        is_yf_first = str(row.get("source") or "").startswith("yfinance") and dt_s[8:10] == "01"
        if is_yf_first and ym_counts[dt_s[:7]] == 1:
            prev_gap = (parsed_dts[idx] - parsed_dts[idx - 1]).days if idx > 0 else 30
            next_gap = (parsed_dts[idx + 1] - parsed_dts[idx]).days if idx + 1 < len(parsed_dts) else 30
            norm_dt = _last_weekday_of_month(dt_s[:7]) if (prev_gap >= 20 and next_gap >= 20) else dt_s
        else:
            norm_dt = dt_s
        by_date[norm_dt] = px
    sorted_items = sorted(by_date.items())
    return [d for d, _ in sorted_items], [p for _, p in sorted_items]


def _benchmark_component_symbols(symbol: str, custom_weights: dict[str, float] | None) -> list[str]:
    """Return the cached price symbols behind a single or blended benchmark."""
    if symbol == "60/40":
        return ["^GSPC", "AGG"]
    if symbol == "CUSTOM" and custom_weights:
        return list(custom_weights)
    return [symbol]


def _benchmark_effective_ppy(
    repo: LedgerRepository,
    symbol: str,
    custom_weights: dict[str, float] | None,
    *,
    start: str,
    end: str,
) -> float:
    """Estimate the effective update cadence (periods/year) of a benchmark across `[start, end]`.

    Filters invalid/non-positive prices identically to `_load_benchmark_series_on_dates` and
    guards against bursty or trailing-stale bars (e.g., 21 daily bars in January + 1 bar in December,
    or daily bars stopping mid-year) using both density and max-gap checks from effective inception
    through `end` without penalizing late-starting benchmarks for pre-inception window length.
    """
    end_dt = _to_date(end)
    min_ppy = 252.0
    for comp in _benchmark_component_symbols(symbol, custom_weights):
        valid_rows = [
            r
            for r in repo.list_benchmark_prices(comp)
            if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 0.0
        ]
        bar_dates, _ = _normalize_yfinance_monthly_bar_dates(valid_rows)
        prior = [d for d in bar_dates if d <= start][-1:]
        window_dates = prior + [d for d in bar_dates if start < d <= end]
        if len(window_dates) < 2:
            return 0.0
        bar_ppy, _ = _infer_periods_per_year(window_dates)
        if len(window_dates) >= 2:
            # Measure span from effective inception (avoid penalizing late-starting benchmarks)
            start_dt = _to_date(start)
            eff_start_dt = start_dt if prior else _to_date(window_dates[0])
            eff_span_days = max(0, (end_dt - eff_start_dt).days)
            interior_gaps = [
                (_to_date(window_dates[i]) - max(_to_date(window_dates[i - 1]), eff_start_dt)).days
                for i in range(1, len(window_dates))
            ]
            trailing_gap = max(0, (end_dt - _to_date(window_dates[-1])).days)
            all_gaps = interior_gaps + ([trailing_gap] if trailing_gap > 0 else [])
            max_gap = max(all_gaps) if all_gaps else 0
            wide_interior_gaps = sum(1 for g in interior_gaps if g > 65)
            max_interior_gap = max(interior_gaps) if interior_gaps else 0
            if eff_span_days >= 60:
                obs_intervals = len(window_dates) - 1
                if (
                    trailing_gap > 65
                    or obs_intervals < eff_span_days / 45.0
                    or wide_interior_gaps >= 2
                    or max_interior_gap > 95
                ):
                    bar_ppy = min(bar_ppy, 4.0)
                elif max_gap > 14 or obs_intervals < eff_span_days / 20.0:
                    bar_ppy = min(bar_ppy, 12.0)
        min_ppy = min(min_ppy, bar_ppy)
    return min_ppy


def _benchmark_last_settled_date(
    repo: LedgerRepository,
    symbol: str,
    custom_weights: dict[str, float] | None,
    *,
    end: str,
) -> str | None:
    """Return the earliest last-settled normalized bar date `<= end` across all components of `symbol`."""
    settled_dates: list[str] = []
    for comp in _benchmark_component_symbols(symbol, custom_weights):
        valid_rows = [
            r
            for r in repo.list_benchmark_prices(comp)
            if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 0.0
        ]
        bar_dates, _ = _normalize_yfinance_monthly_bar_dates(valid_rows)
        in_range = [d for d in bar_dates if d <= end]
        if not in_range:
            return None
        settled_dates.append(in_range[-1])
    return min(settled_dates) if settled_dates else None


def _paired_benchmark_returns(
    stat_dates: list[str],
    port_returns: list[float | None],
    bench_vals: list[float | None],
    *,
    require_consecutive_months: bool = False,
    skip_multi_month_gaps: bool = False,
    last_settled_date: str | None = None,
) -> tuple[dict[str, float], list[float], list[float]]:
    """Return benchmark returns by period-end date plus the paired portfolio/benchmark return lists."""
    by_date: dict[str, float] = {}
    paired_p: list[float] = []
    paired_b: list[float] = []
    for k in range(1, len(stat_dates)):
        if last_settled_date is not None and stat_dates[k - 1] >= last_settled_date:
            continue
        if require_consecutive_months and _ym_diff(stat_dates[k - 1][:7], stat_dates[k][:7]) != 1:
            continue
        if skip_multi_month_gaps and _ym_diff(stat_dates[k - 1][:7], stat_dates[k][:7]) > 1:
            continue
        v0 = bench_vals[k - 1]
        v1 = bench_vals[k]
        if v0 is None or v1 is None or v0 <= 0.0:
            continue
        br = (v1 / v0) - 1.0
        by_date[stat_dates[k]] = br
        pr = port_returns[k - 1]
        if pr is not None:
            paired_p.append(pr)
            paired_b.append(br)
    return by_date, paired_p, paired_b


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

    rows = [
        r
        for r in repo.list_benchmark_prices(symbol)
        if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 0.0
    ]
    if len(rows) < 2:
        return None, f"No cached historical prices for '{symbol}'. Run GLOBAL market sync first."

    b_dates, b_prices = _normalize_yfinance_monthly_bar_dates(rows)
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
        if px is None or not math.isfinite(px) or px <= 0:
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


def _ym_diff(ym_a: str, ym_b: str) -> int:
    """Return signed month difference `ym_b - ym_a` for `YYYY-MM` strings."""
    ya, ma = int(ym_a[:4]), int(ym_a[5:7])
    yb, mb = int(ym_b[:4]), int(ym_b[5:7])
    return (yb - ya) * 12 + (mb - ma)


def _build_calendar_and_monthly_returns(
    dates: list[str],
    port_wealth: list[float],
    aligned_port_returns: list[float | None],
    benchmark_aligned_vals: dict[str, list[float | None]],
    *,
    stats_frequency: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Build Calendar-Year comparison rows and (for monthly+ series) Monthly Heatmap cells."""
    if len(dates) < 2:
        return [], []

    # 1. Calendar-year returns (chained from prior year's final observation when present)
    year_bounds: dict[int, tuple[int, int]] = {}
    for idx, dt_s in enumerate(dates):
        yr = int(dt_s[:4])
        if yr not in year_bounds:
            year_bounds[yr] = (idx, idx)
        else:
            year_bounds[yr] = (year_bounds[yr][0], idx)

    last_dt = _to_date(dates[-1])
    calendar_rows: list[dict[str, Any]] = []
    sorted_years = sorted(year_bounds.keys())
    for yr in sorted_years:
        first_idx, end_idx = year_bounds[yr]
        # A row covers its year only when it starts near Jan 1 and, for past years, ends near Dec 31.
        # Never chain across a stale prior-year observation (< Dec 1); anchor on this year's first snapshot instead.
        prev_year_bounds = year_bounds.get(yr - 1)
        starts_in_january = _to_date(dates[first_idx]) <= date(yr, 1, 15)
        has_fresh_prior = (
            prev_year_bounds is not None
            and _to_date(dates[prev_year_bounds[1]]) >= date(yr - 1, 12, 1)
        )
        if has_fresh_prior and prev_year_bounds is not None:
            anchor_idx = prev_year_bounds[1]
            starts_near_boundary = True
        else:
            anchor_idx = first_idx
            starts_near_boundary = starts_in_january
        ends_early = yr < last_dt.year and _to_date(dates[end_idx]) < date(yr, 12, 1)
        is_partial = ends_early or not starts_near_boundary

        if anchor_idx >= end_idx:
            continue

        is_ytd = (not is_partial) and yr == last_dt.year and last_dt < date(yr, 12, 28)
        sub_slice = aligned_port_returns[anchor_idx:end_idx]
        if any(r is not None for r in sub_slice) and port_wealth[anchor_idx] > 0.0:
            port_ret_pct: float | None = _round_clean(
                ((port_wealth[end_idx] / port_wealth[anchor_idx]) - 1.0) * 100.0, 2
            )
        else:
            port_ret_pct = None

        bm_map: dict[str, float | None] = {}
        for sym, b_vals in benchmark_aligned_vals.items():
            v0 = b_vals[anchor_idx]
            v1 = b_vals[end_idx]
            if v0 is not None and v1 is not None and v0 > 0.0:
                bm_map[sym] = _round_clean(((v1 / v0) - 1.0) * 100.0, 2)
            else:
                bm_map[sym] = None

        calendar_rows.append(
            {
                "year": yr,
                "is_partial": is_partial,
                "is_ytd": is_ytd,
                "portfolio_pct": port_ret_pct,
                "benchmarks": bm_map,
            }
        )

    # 2. Monthly returns grid (only meaningful when snapshot resolution is monthly or finer)
    monthly_rows: list[dict[str, Any]] = []
    if stats_frequency in {"monthly", "weekly", "daily"}:
        month_last_idx: list[tuple[str, int]] = []
        for idx, dt_s in enumerate(dates):
            ym = dt_s[:7]
            if month_last_idx and month_last_idx[-1][0] == ym:
                month_last_idx[-1] = (ym, idx)
            else:
                month_last_idx.append((ym, idx))

        for k in range(1, len(month_last_idx)):
            prev_ym, prev_idx = month_last_idx[k - 1]
            curr_ym, curr_idx = month_last_idx[k]
            if _ym_diff(prev_ym, curr_ym) != 1:
                continue
            sub_slice = aligned_port_returns[prev_idx:curr_idx]
            if any(r is not None for r in sub_slice) and port_wealth[prev_idx] > 0.0:
                ret_pct = _round_clean(((port_wealth[curr_idx] / port_wealth[prev_idx]) - 1.0) * 100.0, 2)
                monthly_rows.append(
                    {
                        "year": int(curr_ym[:4]),
                        "month": int(curr_ym[5:7]),
                        "return_pct": ret_pct,
                    }
                )
        if len(monthly_rows) > MAX_MONTHLY_RETURN_ROWS:
            monthly_rows = monthly_rows[-MAX_MONTHLY_RETURN_ROWS:]

    return calendar_rows, monthly_rows


def _build_rolling_series(
    stat_dates: list[str],
    stat_aligned_returns: list[float | None],
    primary_bench_returns: dict[str, float] | None,
    *,
    stat_periods_per_year: float,
    stats_frequency: str,
    risk_free_rate: float,
) -> tuple[list[dict[str, Any]], str | None]:
    """Compute rolling Volatility, Sharpe, Beta, Alpha, and R² over an adaptive cadence window."""
    valid_entries: list[tuple[str, float, float | None]] = []
    for dt_s, r_p in zip(stat_dates[1:], stat_aligned_returns, strict=True):
        if r_p is None:
            continue
        r_b = primary_bench_returns.get(dt_s) if primary_bench_returns is not None else None
        valid_entries.append((dt_s, r_p, r_b))

    n = len(valid_entries)
    if stats_frequency == "monthly":
        roll_w, label = 12, "12M"
    elif stats_frequency == "quarterly":
        roll_w, label = 4, "4Q (1Y)"
    elif stats_frequency == "weekly":
        roll_w, label = 26, "26W"
    elif stats_frequency == "daily":
        roll_w, label = (252, "252D (1Y)") if n >= 300 else (63, "63D (3M)")
    else:
        return [], None

    if n < roll_w + 2:
        return [], label

    rows: list[dict[str, Any]] = []
    for end_i in range(roll_w, n + 1):
        window = valid_entries[end_i - roll_w : end_i]
        win_p = [e[1] for e in window]
        vol = compute_volatility(win_p, stat_periods_per_year)
        sharpe = compute_sharpe(win_p, stat_periods_per_year, risk_free_rate=risk_free_rate)

        beta_val: float | None = None
        alpha_pct: float | None = None
        r2_pct: float | None = None
        if all(e[2] is not None for e in window):
            win_b = [float(e[2]) for e in window if e[2] is not None]
            reg = compute_benchmark_regression(win_p, win_b, stat_periods_per_year, risk_free_rate=risk_free_rate)
            beta_val = _round_clean(reg["beta"], 2) if reg["beta"] is not None else None
            alpha_pct = _round_clean(reg["alpha_ann"] * 100.0, 2) if reg["alpha_ann"] is not None else None
            r2_pct = _round_clean(reg["r_squared"] * 100.0, 1) if reg["r_squared"] is not None else None

        rows.append(
            {
                "date": window[-1][0],
                "volatility_pct": _round_clean(vol * 100.0, 2) if vol is not None else None,
                "sharpe_ratio": _round_clean(sharpe, 2) if sharpe is not None else None,
                "beta": beta_val,
                "alpha_ann_pct": alpha_pct,
                "r_squared_pct": r2_pct,
            }
        )

    if len(rows) > MAX_ROLLING_SERIES_POINTS:
        step = (len(rows) - 1) / float(MAX_ROLLING_SERIES_POINTS - 1)
        picked_indices = sorted({round(i * step) for i in range(MAX_ROLLING_SERIES_POINTS)})
        rows = [rows[idx] for idx in picked_indices]

    return rows, label


def _build_fx_lookup_maps(repo: LedgerRepository) -> tuple[dict[str, tuple[list[str], list[float]]], dict[str, float]]:
    """Preload all historical FX curves to USD once for batch security-price conversion.

    Deduplicates per `(ccy, as_of_date)` giving direct `(ccy, USD)` rows precedence over
    inverted `(USD, ccy)` rows, matching `LedgerRepository.list_fx_rates_to_usd()`.
    """
    direct_by_ccy: dict[str, dict[str, float]] = {}
    inverse_by_ccy: dict[str, dict[str, float]] = {}
    for row in repo.list_all_fx_rates():
        base = str(row["base_currency"]).upper()
        quote = str(row["quote_currency"]).upper()
        if base == "USD" and quote == "USD":
            continue
        rate = float(row["rate"])
        if not math.isfinite(rate) or rate <= 1e-9:
            continue
        dt_s = str(row["as_of_date"])[:10]
        if quote == "USD":
            direct_by_ccy.setdefault(base, {})[dt_s] = rate
        elif base == "USD":
            inverse_by_ccy.setdefault(quote, {})[dt_s] = 1.0 / rate

    series_map: dict[str, tuple[list[str], list[float]]] = {}
    latest_map: dict[str, float] = {"USD": 1.0}
    for ccy in set(direct_by_ccy) | set(inverse_by_ccy):
        merged = dict(inverse_by_ccy.get(ccy, {}))
        merged.update(direct_by_ccy.get(ccy, {}))
        pts = sorted(merged.items(), key=lambda x: x[0])
        if pts:
            series_map[ccy] = ([p[0] for p in pts], [p[1] for p in pts])
            latest_map[ccy] = pts[-1][1]
    return series_map, latest_map


def _unsettled_month(rows: list[dict[str, Any]]) -> str | None:
    """Return the `YYYY-MM` of the newest Yahoo monthly bar, whose real price date is unknown.

    A monthly bar is stamped on the 1st but holds the price from whenever it was fetched. Securities and benchmarks
    are refreshed by different actions, so their newest bars can cover different parts of the same month.
    """
    if not rows:
        return None
    newest = max(rows, key=lambda r: str(r.get("as_of_date") or ""))
    if not str(newest.get("source") or "").startswith("yfinance"):
        return None
    return str(newest["as_of_date"])[:7]


def _compute_holdings_risk(
    repo: LedgerRepository,
    aggregated: dict[str, dict[str, Any]],
    *,
    total_usd: float,
    display_currency: str,
    fx_dates: list[str],
    fx_vals: list[float],
    disp_fx_latest: float,
    risk_bench_symbol: str,
    risk_bench_label: str,
    custom_benchmark: dict[str, float] | None,
    risk_free_rate: float,
    as_of_date: str | None,
) -> tuple[dict[str, Any], dict[str, dict[str, float | None]]]:
    """Compute Current-Mix Holdings-Weighted Risk & per-holding Beta/Vol/R² from cached prices."""
    empty_risk: dict[str, Any] = {
        "available": False,
        "benchmark_symbol": risk_bench_symbol,
        "benchmark_label": risk_bench_label,
        "coverage_pct": 0.0,
        "covered_holdings_count": 0,
        "total_holdings_count": len(aggregated),
        "observations": 0,
        "lookback_start": None,
        "lookback_end": None,
        "volatility_pct": None,
        "weighted_avg_holding_vol_pct": None,
        "diversification_benefit_pct": None,
        "beta": None,
        "r_squared_pct": None,
        "correlation": None,
        "note": (
            "Cached security price history covers fewer than 50% of investable holdings. "
            "Run Rebuild History with market prices to enable current-mix holdings risk."
        ),
    }
    if not aggregated or total_usd <= 1e-9:
        return empty_risk, {}

    ref_dt = _to_date(as_of_date) if as_of_date else utc_today()
    lookback_start = (ref_dt - timedelta(days=366 * 3 + 45)).isoformat()

    # Single batch read of cached security_prices (zero N+1 queries, zero network)
    sec_rows = repo.list_security_prices(start_date=lookback_start)
    valid_sec_rows: list[tuple[str, str, float, str]] = []
    rows_by_sym: dict[str, list[dict[str, Any]]] = {}
    for row in sec_rows:
        adj = row.get("adj_close")
        px = float(adj) if (adj is not None and math.isfinite(float(adj)) and float(adj) > 1e-9) else float(row["close_price"])
        if not math.isfinite(px) or px <= 1e-9:
            continue
        sym = str(row["symbol"]).strip().upper()
        rows_by_sym.setdefault(sym, []).append(row)
        valid_sec_rows.append((sym, str(row["as_of_date"])[:10], px, str(row.get("currency") or "USD").upper()))
    unsettled_by_sym = {key: _unsettled_month(sym_rows) for key, sym_rows in rows_by_sym.items()}
    prices_by_sym: dict[str, list[tuple[str, float, str]]] = {}
    for sym, dt_s, px, px_ccy in valid_sec_rows:
        if dt_s[:7] == unsettled_by_sym[sym]:
            continue
        prices_by_sym.setdefault(sym, []).append((dt_s, px, px_ccy))

    fx_series_map, fx_latest_map = _build_fx_lookup_maps(repo)

    def _convert_price_to_display(px: float, px_ccy: str, dt_s: str) -> float:
        if px_ccy == display_currency:
            return px
        if px_ccy == "USD":
            disp_fx = _lookup_nearest_fx(fx_dates, fx_vals, dt_s, disp_fx_latest)
            return px / disp_fx
        src_pair = fx_series_map.get(px_ccy)
        src_fx = (
            _lookup_nearest_fx(src_pair[0], src_pair[1], dt_s, fx_latest_map.get(px_ccy, 1.0))
            if src_pair is not None
            else fx_latest_map.get(px_ccy, 1.0)
        )
        usd_px = px * src_fx
        if display_currency == "USD":
            return usd_px
        disp_fx = _lookup_nearest_fx(fx_dates, fx_vals, dt_s, disp_fx_latest)
        return usd_px / disp_fx

    def _distinct_months(series: list[tuple[str, float, str]] | None) -> int:
        if not series:
            return 0
        return len({p[0][:7] for p in series})

    # Extract month-end returns per holding
    holding_monthly_rets: dict[str, dict[str, float]] = {}
    holding_month_dates: dict[str, str] = {}
    for ticker in aggregated:
        raw_upper = ticker.strip().upper()
        yahoo_sym = (normalize_ticker_for_yahoo(raw_upper) or raw_upper).upper()
        raw_pts = prices_by_sym.get(raw_upper)
        yahoo_pts = prices_by_sym.get(yahoo_sym) if yahoo_sym != raw_upper else None
        pts = yahoo_pts if _distinct_months(yahoo_pts) > _distinct_months(raw_pts) else raw_pts
        if _distinct_months(pts) < HOLDINGS_RISK_MIN_MONTHS + 1:
            # Fallback to cached benchmark_prices for directly held ETFs (e.g., VT, VGK, AGG) when security_prices lacks monthly depth
            bm_candidates = [repo.list_benchmark_prices(raw_upper, start_date=lookback_start)]
            if yahoo_sym != raw_upper:
                bm_candidates.append(repo.list_benchmark_prices(yahoo_sym, start_date=lookback_start))
            for bm_fallback in bm_candidates:
                if not bm_fallback:
                    continue
                valid_bm = [
                    r
                    for r in bm_fallback
                    if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 1e-9
                ]
                unsettled = _unsettled_month(valid_bm)
                bm_pts = [
                    (str(r["as_of_date"])[:10], float(r["adj_close"]), str(r.get("currency") or "USD").upper())
                    for r in valid_bm
                    if str(r["as_of_date"])[:7] != unsettled
                ]
                if _distinct_months(bm_pts) > _distinct_months(pts):
                    pts = bm_pts
        if not pts or len(pts) < 2:
            continue

        # Collapse to month-end prices in display currency
        month_end: dict[str, tuple[str, float]] = {}
        for dt_s, px, px_ccy in pts:
            ym = dt_s[:7]
            prev = month_end.get(ym)
            if prev is None or dt_s >= prev[0]:
                month_end[ym] = (dt_s, _convert_price_to_display(px, px_ccy, dt_s))

        sorted_yms = sorted(month_end.keys())
        rets: dict[str, float] = {}
        for k in range(1, len(sorted_yms)):
            prev_ym = sorted_yms[k - 1]
            curr_ym = sorted_yms[k]
            if _ym_diff(prev_ym, curr_ym) != 1:
                continue
            p0 = month_end[prev_ym][1]
            p1 = month_end[curr_ym][1]
            if p0 > 1e-9 and p1 > 1e-9:
                rets[curr_ym] = (p1 / p0) - 1.0
                if curr_ym not in holding_month_dates or month_end[curr_ym][0] > holding_month_dates[curr_ym]:
                    holding_month_dates[curr_ym] = month_end[curr_ym][0]
            if prev_ym not in holding_month_dates or month_end[prev_ym][0] > holding_month_dates[prev_ym]:
                holding_month_dates[prev_ym] = month_end[prev_ym][0]

        if len(rets) >= HOLDINGS_RISK_MIN_MONTHS:
            holding_monthly_rets[ticker] = rets

    # Build aligned benchmark monthly return map across all observed holding months
    bench_monthly_rets: dict[str, float] = {}
    if holding_month_dates:
        all_yms = sorted(holding_month_dates.keys())
        bm_target_dates = [_last_day_of_month(ym) for ym in all_yms]
        bm_vals, _ = _load_benchmark_series_on_dates(
            repo,
            risk_bench_symbol,
            bm_target_dates,
            display_currency=display_currency,
            fx_dates=fx_dates,
            fx_vals=fx_vals,
            fallback_fx=disp_fx_latest,
            custom_weights=custom_benchmark if risk_bench_symbol == "CUSTOM" else None,
        )
        if bm_vals is not None:
            # Query full component history (without lookback_start), filtering valid prices, so frozen pre-lookback bars are caught
            bench_unsettled = []
            for comp in _benchmark_component_symbols(risk_bench_symbol, custom_benchmark):
                comp_valid = [
                    r
                    for r in repo.list_benchmark_prices(comp)
                    if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 0.0
                ]
                newest = _unsettled_month(comp_valid)
                if newest is not None:
                    bench_unsettled.append(newest)
            first_unsettled = min(bench_unsettled) if bench_unsettled else None
            for k in range(1, len(all_yms)):
                if first_unsettled is not None and all_yms[k] >= first_unsettled:
                    continue
                if _ym_diff(all_yms[k - 1], all_yms[k]) != 1:
                    continue
                v0 = bm_vals[k - 1]
                v1 = bm_vals[k]
                if v0 is not None and v1 is not None and v0 > 1e-9 and v1 > 1e-9:
                    bench_monthly_rets[all_yms[k]] = (v1 / v0) - 1.0

    # Per-holding trailing volatility, beta, and R²
    per_holding_stats: dict[str, dict[str, float | None]] = {}
    for ticker, rets in holding_monthly_rets.items():
        ordered_yms = sorted(rets.keys())
        h_series = [rets[ym] for ym in ordered_yms]
        h_vol = compute_volatility(h_series, 12.0)

        h_beta: float | None = None
        h_r2_pct: float | None = None
        common_bm_yms = [ym for ym in ordered_yms if ym in bench_monthly_rets]
        if len(common_bm_yms) >= HOLDINGS_RISK_MIN_MONTHS:
            reg = compute_benchmark_regression(
                [rets[ym] for ym in common_bm_yms],
                [bench_monthly_rets[ym] for ym in common_bm_yms],
                12.0,
                risk_free_rate=risk_free_rate,
            )
            h_beta = _round_clean(reg["beta"], 2) if reg["beta"] is not None else None
            h_r2_pct = _round_clean(reg["r_squared"] * 100.0, 1) if reg["r_squared"] is not None else None

        per_holding_stats[ticker] = {
            "trailing_volatility_pct": _round_clean(h_vol * 100.0, 2) if h_vol is not None else None,
            "trailing_beta": h_beta,
            "trailing_r_squared_pct": h_r2_pct,
        }

    # Greedy weight-descending intersection so a tiny newly-listed position never collapses history
    candidates = sorted(
        holding_monthly_rets.keys(),
        key=lambda t: aggregated[t]["value_usd"],
        reverse=True,
    )
    selected_tickers: list[str] = []
    common_yms_set: set[str] | None = None
    for ticker in candidates:
        t_yms = set(holding_monthly_rets[ticker].keys())
        if common_yms_set is None:
            common_yms_set = t_yms
            selected_tickers.append(ticker)
        else:
            inter = common_yms_set & t_yms
            if len(inter) >= HOLDINGS_RISK_MIN_MONTHS:
                common_yms_set = inter
                selected_tickers.append(ticker)

    covered_usd = sum(aggregated[t]["value_usd"] for t in selected_tickers)
    coverage_pct = (covered_usd / total_usd) * 100.0 if total_usd > 0 else 0.0
    common_yms = sorted(common_yms_set) if common_yms_set else []

    if coverage_pct < HOLDINGS_RISK_MIN_COVERAGE_PCT or len(common_yms) < HOLDINGS_RISK_MIN_MONTHS or covered_usd <= 1e-9:
        empty_risk["coverage_pct"] = round(coverage_pct, 1)
        empty_risk["covered_holdings_count"] = len(selected_tickers)
        empty_risk["observations"] = len(common_yms)
        return empty_risk, per_holding_stats

    norm_weights = {t: aggregated[t]["value_usd"] / covered_usd for t in selected_tickers}
    mix_returns = [
        sum(norm_weights[t] * holding_monthly_rets[t][ym] for t in selected_tickers)
        for ym in common_yms
    ]
    mix_vol = compute_volatility(mix_returns, 12.0)

    weighted_avg_vol = 0.0
    vol_weight_sum = 0.0
    for t in selected_tickers:
        t_vol = compute_volatility([holding_monthly_rets[t][ym] for ym in common_yms], 12.0)
        if t_vol is not None:
            weighted_avg_vol += norm_weights[t] * t_vol
            vol_weight_sum += norm_weights[t]
    weighted_avg_vol_val = (weighted_avg_vol / vol_weight_sum) if vol_weight_sum > 1e-9 else None
    div_benefit = (
        max(0.0, weighted_avg_vol_val - mix_vol)
        if (weighted_avg_vol_val is not None and mix_vol is not None)
        else None
    )

    mix_beta: float | None = None
    mix_r2_pct: float | None = None
    mix_corr: float | None = None
    bm_common = [ym for ym in common_yms if ym in bench_monthly_rets]
    if len(bm_common) >= HOLDINGS_RISK_MIN_MONTHS:
        ym_to_mix = dict(zip(common_yms, mix_returns, strict=True))
        mix_reg = compute_benchmark_regression(
            [ym_to_mix[ym] for ym in bm_common],
            [bench_monthly_rets[ym] for ym in bm_common],
            12.0,
            risk_free_rate=risk_free_rate,
        )
        mix_beta = _round_clean(mix_reg["beta"], 2) if mix_reg["beta"] is not None else None
        mix_r2_pct = _round_clean(mix_reg["r_squared"] * 100.0, 1) if mix_reg["r_squared"] is not None else None
        mix_corr = _round_clean(mix_reg["correlation"], 3) if mix_reg["correlation"] is not None else None

    hr_note: str | None = None
    if mix_beta is not None and len(bm_common) < len(common_yms):
        hr_note = (
            f"Benchmark regression uses {len(bm_common)} of {len(common_yms)} months "
            f"({bm_common[0]} to {bm_common[-1]}) due to shorter settled benchmark history."
        )
    elif mix_beta is None and len(bm_common) < HOLDINGS_RISK_MIN_MONTHS:
        hr_note = (
            f"Holdings beta unavailable vs. {risk_bench_label}: only {len(bm_common)} of {len(common_yms)} "
            f"settled months overlap (requires ≥ {HOLDINGS_RISK_MIN_MONTHS})."
        )

    holdings_risk: dict[str, Any] = {
        "available": True,
        "benchmark_symbol": risk_bench_symbol,
        "benchmark_label": risk_bench_label,
        "coverage_pct": _round_clean(coverage_pct, 1),
        "covered_holdings_count": len(selected_tickers),
        "total_holdings_count": len(aggregated),
        "observations": len(common_yms),
        "lookback_start": holding_month_dates.get(common_yms[0], common_yms[0]),
        "lookback_end": holding_month_dates.get(common_yms[-1], common_yms[-1]),
        "volatility_pct": _round_clean(mix_vol * 100.0, 2) if mix_vol is not None else None,
        "weighted_avg_holding_vol_pct": _round_clean(weighted_avg_vol_val * 100.0, 2) if weighted_avg_vol_val is not None else None,
        "diversification_benefit_pct": _round_clean(div_benefit * 100.0, 2) if div_benefit is not None else None,
        "beta": mix_beta,
        "r_squared_pct": mix_r2_pct,
        "correlation": mix_corr,
        "note": hr_note,
    }
    return holdings_risk, per_holding_stats


def _compute_portfolio_xray(
    repo: LedgerRepository,
    *,
    fx_usd_per_eur: float,
    single_stock_limit_pct: float = 10.0,
    display_currency: str = "USD",
    fx_dates: list[str] | None = None,
    fx_vals: list[float] | None = None,
    disp_fx_latest: float = 1.0,
    risk_bench_symbol: str = "^GSPC",
    risk_bench_label: str = "S&P 500",
    custom_benchmark: dict[str, float] | None = None,
    risk_free_rate: float = 0.04,
    as_of_date: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Compute weighted MER, yield, currency/geo/sector breakdown, concentration & holdings risk."""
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

    concentration = compute_concentration_metrics([item["value_usd"] for item in aggregated.values()])
    holdings_risk, per_holding_stats = _compute_holdings_risk(
        repo,
        aggregated,
        total_usd=total_usd,
        display_currency=display_currency,
        fx_dates=fx_dates or [],
        fx_vals=fx_vals or [],
        disp_fx_latest=disp_fx_latest,
        risk_bench_symbol=risk_bench_symbol,
        risk_bench_label=risk_bench_label,
        custom_benchmark=custom_benchmark,
        risk_free_rate=risk_free_rate,
        as_of_date=as_of_date,
    )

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
        h_stats = per_holding_stats.get(item["ticker"], {})
        top_holdings.append(
            {
                "ticker": item["ticker"],
                "name": item["name"],
                "category": item["category"],
                "currency": item["currency"],
                "quantity": round(item["quantity"], 4),
                "value_usd": round(item["value_usd"], 2),
                "weight_pct": round(w_pct, 2),
                "unrealized_gain_usd": _round_clean(unrl_usd, 2) if unrl_usd is not None else None,
                "unrealized_gain_pct": _round_clean(unrl_pct, 2) if unrl_pct is not None else None,
                "expense_ratio_bps": item["expense_ratio_bps"],
                "dividend_yield_pct": item["dividend_yield_pct"],
                "geography": item["geography"],
                "sector": item["sector"],
                "trailing_beta": h_stats.get("trailing_beta"),
                "trailing_volatility_pct": h_stats.get("trailing_volatility_pct"),
                "trailing_r_squared_pct": h_stats.get("trailing_r_squared_pct"),
            }
        )

        if is_single_stock_holding(item["ticker"], item["expense_ratio_bps"]) and w_pct >= single_stock_limit_pct:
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
        "concentration": concentration,
        "holdings_risk": holdings_risk,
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
    primary_benchmark: str | None = None,
) -> dict[str, Any]:
    """Compute portfolio TWR, XIRR, risk/return metrics, benchmark comparisons, Tear Sheet, and X-Ray."""
    tf = timeframe.upper()
    if tf not in VALID_TIMEFRAMES:
        raise ValueError(f"Unsupported timeframe '{timeframe}'. Expected one of {sorted(VALID_TIMEFRAMES)}.")
    risk_free_rate = validate_finite("risk_free_rate", risk_free_rate, min_val=-0.5, max_val=1.0)
    if custom_benchmark is not None:
        canonical_custom: dict[str, float] = {}
        for bm_k, bm_w in custom_benchmark.items():
            clean_k = str(bm_k).strip().upper()
            if clean_k.lower() in RESERVED_ANALYST_SERIES_KEYS:
                raise ValueError(f"custom_benchmark symbol '{bm_k}' collides with a reserved series key.")
            w_f = validate_finite(f"custom_benchmark[{bm_k!r}]", bm_w)
            if w_f <= 0.0 or (clean_k in canonical_custom and canonical_custom[clean_k] <= 0.0):
                canonical_custom[clean_k] = min(canonical_custom.get(clean_k, w_f), w_f)
            else:
                canonical_custom[clean_k] = canonical_custom.get(clean_k, 0.0) + w_f
        custom_benchmark = canonical_custom

    clean_primary = (
        primary_benchmark.strip().upper()
        if isinstance(primary_benchmark, str) and primary_benchmark.strip()
        else None
    )
    if clean_primary and clean_primary.lower() in RESERVED_ANALYST_SERIES_KEYS:
        raise ValueError(f"primary_benchmark symbol '{clean_primary}' collides with a reserved series key.")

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

    raw_req = benchmarks if benchmarks is not None else ["^GSPC", "^NDX"]
    req_benchmarks: list[str] = []
    for sym in raw_req:
        clean_sym = str(sym).strip().upper()
        if clean_sym.lower() in RESERVED_ANALYST_SERIES_KEYS:
            raise ValueError(f"Benchmark symbol '{sym}' collides with a reserved series key.")
        if clean_sym and clean_sym not in req_benchmarks:
            req_benchmarks.append(clean_sym)
    # Naming a primary benchmark is enough to select it; keep non-CUSTOM symbols within MAX_ANALYST_BENCHMARKS
    if clean_primary and clean_primary not in req_benchmarks and clean_primary != "CUSTOM":
        non_custom = [s for s in req_benchmarks if s != "CUSTOM"]
        if len(non_custom) >= MAX_ANALYST_BENCHMARKS:
            # Evict the last non-CUSTOM entry so UI round-trips stay within the 12-symbol MCP boundary
            evict_sym = non_custom[-1]
            req_benchmarks = [s for s in req_benchmarks if s != evict_sym]
        req_benchmarks.append(clean_primary)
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
    available_benchmarks = sorted(set(repo.list_available_benchmarks()) | {"60/40"})
    cached_bm_set = set(repo.list_available_benchmarks())
    _valid_bm_cache: dict[str, bool] = {}

    def _has_usable_bars(sym: str) -> bool:
        if sym not in cached_bm_set:
            return False
        if sym not in _valid_bm_cache:
            valid_count = sum(
                1
                for r in repo.list_benchmark_prices(sym)
                if math.isfinite(float(r["adj_close"])) and float(r["adj_close"]) > 0.0
            )
            _valid_bm_cache[sym] = valid_count >= 2
        return _valid_bm_cache[sym]

    def _is_cached_benchmark(sym: str) -> bool:
        if sym == "60/40":
            return _has_usable_bars("^GSPC") and _has_usable_bars("AGG")
        if sym == "CUSTOM":
            return (
                custom_benchmark is not None
                and bool(custom_benchmark)
                and all(
                    isinstance(w, (int, float))
                    and not isinstance(w, bool)
                    and math.isfinite(w)
                    and w > 0.0
                    and _has_usable_bars(c)
                    for c, w in custom_benchmark.items()
                )
            )
        return _has_usable_bars(sym)

    # Provisional primary benchmark symbol for X-Ray holdings risk before snapshot alignment
    provisional_primary = clean_primary if (clean_primary and clean_primary in req_benchmarks) else (
        req_benchmarks[0] if req_benchmarks else "^GSPC"
    )
    provisional_primary_label = BENCHMARK_LABELS.get(
        provisional_primary,
        "Custom Blend" if provisional_primary == "CUSTOM" else provisional_primary,
    )

    if len(raw_snaps) < 2:
        early_primary = provisional_primary
        if not _is_cached_benchmark(early_primary):
            fallback_sym = next((s for s in req_benchmarks if _is_cached_benchmark(s)), None)
            if fallback_sym is not None:
                early_primary = fallback_sym
                if clean_primary:
                    fallback_label = BENCHMARK_LABELS.get(
                        fallback_sym, "Custom Blend" if fallback_sym == "CUSTOM" else fallback_sym
                    )
                    warnings.append(
                        f"Primary benchmark '{clean_primary}' is unavailable; using {fallback_label} instead."
                    )
            elif clean_primary:
                warnings.append(f"Primary benchmark '{clean_primary}' is unavailable; none is available.")
        early_primary_label = BENCHMARK_LABELS.get(
            early_primary,
            "Custom Blend" if early_primary == "CUSTOM" else early_primary,
        )
        xray, xray_fx_warns = _compute_portfolio_xray(
            repo,
            fx_usd_per_eur=fx_rate,
            display_currency=display_ccy,
            fx_dates=fx_dates,
            fx_vals=fx_vals,
            disp_fx_latest=disp_fx_latest,
            risk_bench_symbol=early_primary,
            risk_bench_label=early_primary_label,
            custom_benchmark=custom_benchmark,
            risk_free_rate=risk_free_rate,
            as_of_date=raw_snaps[-1]["as_of_date"] if raw_snaps else nw.get("as_of_date"),
        )
        for w in xray_fx_warns:
            if w not in warnings:
                warnings.append(w)
        warnings.append(
            "Fewer than 2 historical broker snapshots exist in the local ledger; "
            "performance ratios require at least 2 dated valuation points."
        )
        resolved_early_primary = early_primary if _is_cached_benchmark(early_primary) else None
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
            "stats_frequency": "insufficient",
            "stats_observations": 0,
            "resampled_for_stats": False,
            "primary_benchmark": resolved_early_primary,
            "risk_free_rate_pct": _round_clean(risk_free_rate * 100.0, 2),
            "metrics": {
                "twr_pct": None,
                "xirr_pct": None,
                "cagr_pct": None,
                "timing_gap_pct": None,
                "volatility_pct": None,
                "sharpe_ratio": None,
                "sortino_ratio": None,
                "calmar_ratio": None,
                "ulcer_index_pct": None,
                "ulcer_performance_index": None,
                "omega_ratio": None,
                "max_drawdown_pct": None,
                "drawdown_detail": None,
                "return_distribution": compute_return_distribution([]),
            },
            "fx_attribution": None,
            "benchmarks": [],
            "available_benchmarks": available_benchmarks,
            "growth_series": [],
            "underwater_series": [],
            "calendar_returns": [],
            "monthly_returns": [],
            "rolling_window_label": None,
            "rolling_benchmark": None,
            "rolling_series": [],
            "correlation_matrix": {},
            "correlation_labels": {},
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
    port_values_usd: list[float] = []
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
        port_values_usd.append(v_usd)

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
                        if math.isfinite(float(v)) and abs(float(v)) >= EMPTY_ACCOUNT_EPS_USD
                    }
            except (json.JSONDecodeError, TypeError, ValueError):
                acct_map = None
        elif db_row is None and dt_s == live_today_str and live_broker_map is not None:
            acct_map = {k: v for k, v in live_broker_map.items() if abs(v) >= EMPTY_ACCOUNT_EPS_USD}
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

    # Convert external cashflows into both display_currency and USD (+ = contribution, - = withdrawal)
    dated_cfs: list[tuple[date, float, float, str]] = []
    for tx in ext_txs:
        tx_dt = _to_date(tx["booking_date"])
        if tx_dt <= _to_date(dates[0]) or tx_dt > _to_date(dates[-1]):
            continue
        tx_ccy = str(tx.get("currency") or "USD").upper()
        amt_local = float(tx["amount_local"])

        # USD equivalent for FX attribution chain
        if tx_ccy == "USD":
            amt_usd_val = amt_local
        elif tx.get("amount_usd") is not None:
            amt_usd_val = float(tx["amount_usd"])
        elif tx_ccy == "EUR":
            tx_fx = _lookup_nearest_fx(eur_fx_dates, eur_fx_vals, tx["booking_date"], fx_rate)
            amt_usd_val = amt_local * tx_fx
        else:
            amt_usd_val, _ = repo.convert_to_usd(amt_local, tx_ccy)

        # Display currency equivalent
        if tx_ccy == display_ccy:
            amt_val = amt_local
        elif display_ccy == "USD":
            amt_val = amt_usd_val
        elif tx_ccy == "USD" and display_ccy == "EUR":
            tx_fx = _lookup_nearest_fx(eur_fx_dates, eur_fx_vals, tx["booking_date"], fx_rate)
            amt_val = float(tx["amount_eur"]) if tx.get("amount_eur") is not None else (amt_local / tx_fx)
        else:
            tx_disp_fx = _lookup_nearest_fx(fx_dates, fx_vals, tx["booking_date"], disp_fx_latest)
            amt_val = amt_usd_val / tx_disp_fx

        if tx["tx_type"] == "withdrawal":
            if amt_val > 0:
                amt_val = -amt_val
            if amt_usd_val > 0:
                amt_usd_val = -amt_usd_val
        elif tx["tx_type"] == "deposit":
            if amt_val < 0:
                amt_val = abs(amt_val)
            if amt_usd_val < 0:
                amt_usd_val = abs(amt_usd_val)
        dated_cfs.append((tx_dt, amt_val, amt_usd_val, str(tx["account_id"])))

    # 4. Build Modified Dietz sub-period returns & consistent TWR wealth index (display + USD)
    aligned_port_returns: list[float | None] = []
    port_wealth: list[float] = [10000.0]
    twr_growth = 1.0
    twr_growth_usd = 1.0
    valid_return_periods = 0
    valid_usd_periods = 0
    used_same_store = False
    investor_cfs: list[tuple[date, float]] = []

    for i in range(1, len(dates)):
        d_prev = _to_date(dates[i - 1])
        d_curr = _to_date(dates[i])
        span = max(1, (d_curr - d_prev).days)

        prev_map = acct_maps_by_idx[i - 1]
        curr_map = acct_maps_by_idx[i]
        common_accts: set[str] | None = None
        if prev_map is not None and curr_map is not None:
            if set(prev_map.keys()) != set(curr_map.keys()):
                shared = set(prev_map.keys()) & set(curr_map.keys())
                used_same_store = True
                entered_usd = sum(v for a, v in curr_map.items() if a not in shared)
                left_usd = sum(v for a, v in prev_map.items() if a not in shared)
                investor_cfs.append((d_curr, entered_usd / snap_fx_by_idx[i]))
                investor_cfs.append((d_prev, -(left_usd / snap_fx_by_idx[i - 1])))
                if not shared:
                    aligned_port_returns.append(None)
                    port_wealth.append(port_wealth[-1])
                    continue
                common_accts = shared
            elif not prev_map:
                aligned_port_returns.append(None)
                port_wealth.append(port_wealth[-1])
                continue
            else:
                # Use the filtered map as the period universe so values and cashflows cover the exact same accounts
                common_accts = set(prev_map.keys())

        if common_accts is not None and prev_map is not None and curr_map is not None:
            v_start_usd = sum(prev_map[a] for a in common_accts)
            v_end_usd = sum(curr_map[a] for a in common_accts)
            v_start = v_start_usd / snap_fx_by_idx[i - 1]
            v_end = v_end_usd / snap_fx_by_idx[i]
            period_cfs = [(d, cf, cf_u) for d, cf, cf_u, aid in dated_cfs if d_prev < d <= d_curr and aid in common_accts]
        else:
            v_start = port_values[i - 1]
            v_end = port_values[i]
            v_start_usd = port_values_usd[i - 1]
            v_end_usd = port_values_usd[i]
            period_cfs = [(d, cf, cf_u) for d, cf, cf_u, _ in dated_cfs if d_prev < d <= d_curr]

        investor_cfs.extend((d, cf) for d, cf, _ in period_cfs)
        net_cf = sum(cf for _, cf, _ in period_cfs)
        weighted_cf = sum(((d_curr - d).days / float(span)) * cf for d, cf, _ in period_cfs)

        denom = v_start + weighted_cf
        if denom > 0.0:
            r_i = max(-1.0, (v_end - v_start - net_cf) / denom)
            aligned_port_returns.append(r_i)
            twr_growth *= 1.0 + r_i
            valid_return_periods += 1
            port_wealth.append(max(0.0, port_wealth[-1] * (1.0 + r_i)))
        else:
            aligned_port_returns.append(None)
            port_wealth.append(port_wealth[-1])

        net_cf_usd = sum(cf_u for _, _, cf_u in period_cfs)
        weighted_cf_usd = sum(((d_curr - d).days / float(span)) * cf_u for d, _, cf_u in period_cfs)
        denom_usd = v_start_usd + weighted_cf_usd
        if denom_usd > 0.0:
            r_usd = max(-1.0, (v_end_usd - v_start_usd - net_cf_usd) / denom_usd)
            twr_growth_usd *= 1.0 + r_usd
            valid_usd_periods += 1

    if used_same_store:
        warnings.append(
            "Same-store sub-period returns were applied across partial-coverage reconstructed months "
            "so newly entering broker accounts do not distort TWR or risk metrics."
        )

    # 5. Infer raw cadence & apply uniform month-end resampling on mixed daily+monthly windows (>= 180d)
    raw_ppy, freq_label = _infer_periods_per_year(dates)
    (
        stat_indices,
        stat_dates,
        stat_aligned_returns,
        stat_ppy,
        stats_freq_label,
        resampled_for_stats,
    ) = _resample_for_statistics(
        dates,
        port_wealth,
        aligned_port_returns,
        raw_periods_per_year=raw_ppy,
        raw_freq_label=freq_label,
    )
    if not resampled_for_stats and stats_freq_label == "monthly":
        # Keep portfolio and benchmark period sets symmetric when a native monthly ledger has multi-month gaps
        stat_aligned_returns = [
            None if _ym_diff(stat_dates[i][:7], stat_dates[i + 1][:7]) > 1 else r
            for i, r in enumerate(stat_aligned_returns)
        ]

    stat_valid_pairs = [
        (dt_s, r)
        for dt_s, r in zip(stat_dates[1:], stat_aligned_returns, strict=True)
        if r is not None
    ]
    stat_port_returns = [r for _, r in stat_valid_pairs]
    stat_port_dates = [dt_s for dt_s, _ in stat_valid_pairs]
    stat_port_map = dict(stat_valid_pairs)

    if resampled_for_stats:
        warnings.append(
            f"Mixed-cadence snapshots ({len(dates)} points) were normalized to {len(stat_port_returns)} uniform "
            f"{stats_freq_label} intervals for unbiased annualized Volatility, Sharpe, Sortino, Ulcer Index, Alpha, Beta, and R²."
        )

    # 6. Compute core & advanced standalone portfolio metrics
    total_days = (_to_date(dates[-1]) - _to_date(dates[0])).days
    twr = (twr_growth - 1.0) if valid_return_periods > 0 else None
    twr_usd = (twr_growth_usd - 1.0) if valid_usd_periods > 0 else None
    cagr = compute_cagr(twr, total_days)
    vol = compute_volatility(stat_port_returns, stat_ppy)
    sharpe = compute_sharpe(stat_port_returns, stat_ppy, risk_free_rate=risk_free_rate)
    sortino = compute_sortino(stat_port_returns, stat_ppy, risk_free_rate=risk_free_rate)
    omega = compute_omega_ratio(stat_port_returns, stat_ppy, risk_free_rate=risk_free_rate)
    underwater_series, max_dd, dd_detail = compute_drawdown_series(dates, port_wealth)
    calmar = compute_calmar(cagr, max_dd)
    stat_port_wealth = [port_wealth[idx] for idx in stat_indices]
    ulcer_idx, upi = compute_ulcer_metrics(stat_port_wealth, cagr, risk_free_rate=risk_free_rate)
    return_dist = compute_return_distribution(stat_port_returns, stat_port_dates)

    # XIRR investor cashflows: initial value as outflow (-V0), deposits as outflow (-cf), ending value as inflow (+Vn)
    xirr_cfs: list[tuple[date, float]] = [(_to_date(dates[0]), -port_values[0])]
    for d, cf in investor_cfs:
        if cf != 0.0:
            xirr_cfs.append((d, -cf))
    xirr_cfs.append((_to_date(dates[-1]), port_values[-1]))
    xirr = compute_xirr(xirr_cfs)

    twr_pct = _round_clean(twr * 100.0, 2) if twr is not None else None
    xirr_pct = _round_clean(xirr * 100.0, 2) if xirr is not None else None
    cagr_pct = _round_clean(cagr * 100.0, 2) if cagr is not None else None
    timing_gap_pct = (
        _round_clean(xirr_pct - cagr_pct, 2)
        if (xirr_pct is not None and cagr_pct is not None)
        else None
    )

    fx_attribution: dict[str, Any] | None = None
    if display_ccy != "USD" and twr_pct is not None and twr_usd is not None:
        usd_pct = _round_clean(twr_usd * 100.0, 2)
        fx_ret_pct = (
            _round_clean(((snap_fx_by_idx[0] / snap_fx_by_idx[-1]) - 1.0) * 100.0, 2)
            if snap_fx_by_idx[-1] > 1e-9
            else 0.0
        )
        fx_attribution = {
            "display_currency": display_ccy,
            "local_usd_twr_pct": usd_pct,
            "display_twr_pct": twr_pct,
            "fx_return_pct": fx_ret_pct,
            "fx_impact_pct": _round_clean(twr_pct - usd_pct, 2),
        }

    # 7. Align Benchmarks & Compute Full Regression / Active Risk / Drawdown Overlays
    growth_rows: list[dict[str, Any]] = [
        {"date": dt, "portfolio": round(w, 2)} for dt, w in zip(dates, port_wealth, strict=True)
    ]
    benchmark_results: list[dict[str, Any]] = []
    benchmark_aligned_vals: dict[str, list[float | None]] = {}
    stat_returns_by_series: dict[str, dict[str, float]] = {"Portfolio": stat_port_map}
    correlation_labels: dict[str, str] = {"Portfolio": "Portfolio"}

    # Benchmarks cached less often than daily/weekly stats are compared on month-end returns, or not at all (< 180d)
    month_sample = (
        _month_end_sample(dates, port_wealth, aligned_port_returns)
        if stat_ppy > 12.0 and total_days >= MIN_MONTH_END_STATS_DAYS
        else None
    )
    month_returns_by_series: dict[str, dict[str, float]] = {}
    if month_sample is not None:
        month_returns_by_series["Portfolio"] = {
            dt_s: r for dt_s, r in zip(month_sample[1][1:], month_sample[2], strict=True) if r is not None
        }
    slow_benchmarks: list[str] = []
    slow_month_benchmarks: list[str] = []
    slow_omitted_benchmarks: list[str] = []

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
                    "observations": 0,
                    "total_return_pct": None,
                    "cagr_pct": None,
                    "volatility_pct": None,
                    "sharpe_ratio": None,
                    "max_drawdown_pct": None,
                    "beta": None,
                    "alpha_ann_pct": None,
                    "alpha_t_stat": None,
                    "correlation": None,
                    "r_squared_pct": None,
                    "low_r_squared": False,
                    "tracking_error_pct": None,
                    "information_ratio": None,
                    "treynor_ratio": None,
                    "up_capture_pct": None,
                    "down_capture_pct": None,
                    "capture_ratio": None,
                    "up_periods": 0,
                    "down_periods": 0,
                    "batting_average_pct": None,
                    "excess_return_pct": None,
                    "note": b_warn,
                }
            )
            continue

        benchmark_aligned_vals[sym] = aligned_vals
        overlap_pairs = [(idx, float(v)) for idx, v in enumerate(aligned_vals) if v is not None]
        first_idx = overlap_pairs[0][0]
        overlap_indices = [idx for idx, _ in overlap_pairs]
        overlap_vals = [val for _, val in overlap_pairs]
        overlap_dates = [dates[idx] for idx in overlap_indices]
        overlap_days = (_to_date(overlap_dates[-1]) - _to_date(overlap_dates[0])).days

        # Anchor benchmark to portfolio wealth at first_idx (10,000 when aligned from start)
        anchor_wealth = port_wealth[first_idx]
        base = overlap_vals[0]
        b_wealth = [anchor_wealth * (v / base) for v in overlap_vals]
        for idx, bw in zip(overlap_indices, b_wealth, strict=True):
            growth_rows[idx][sym] = round(bw, 2)

        # Underwater drawdown overlay on full-res dates (use scale-invariant raw benchmark values)
        b_underwater, b_max_dd, _ = compute_drawdown_series(overlap_dates, overlap_vals)
        for idx, pt in zip(overlap_indices, b_underwater, strict=True):
            underwater_series[idx][sym] = pt["drawdown_pct"]

        # Evaluate benchmark returns on the exact same statistical cadence `stat_dates`
        last_settled_dt = _benchmark_last_settled_date(repo, sym, custom_benchmark, end=dates[-1])
        month_map: dict[str, float] = {}
        month_p: list[float] = []
        month_b: list[float] = []
        if month_sample is not None:
            m_indices, m_dates, m_returns = month_sample
            month_map, month_p, month_b = _paired_benchmark_returns(
                m_dates,
                m_returns,
                [aligned_vals[idx] for idx in m_indices],
                require_consecutive_months=True,
                last_settled_date=last_settled_dt,
            )
            month_returns_by_series[sym] = month_map

        bench_cadence_ppy = (
            _benchmark_effective_ppy(repo, sym, custom_benchmark, start=dates[0], end=dates[-1])
            if stat_ppy >= 12.0
            else stat_ppy
        )
        is_slow = stat_ppy >= 12.0 and bench_cadence_ppy < stat_ppy
        cadence_note: str | None = None
        if is_slow:
            slow_benchmarks.append(sym)
            use_month_fallback = (
                stat_ppy > 12.0 and month_sample is not None and bench_cadence_ppy >= 12.0 and len(month_p) >= 2
            )
            if use_month_fallback:
                slow_month_benchmarks.append(sym)
                b_stat_map, paired_p, paired_b = month_map, month_p, month_b
                bench_ppy = 12.0
                cadence_note = "Cached prices update less often than portfolio snapshots; statistics use month-end returns."
            else:
                slow_omitted_benchmarks.append(sym)
                b_stat_map, paired_p, paired_b = {}, [], []
                bench_ppy = 12.0
                cadence_note = "Cached prices update less often than portfolio snapshots; statistics are omitted."
                month_returns_by_series.pop(sym, None)
            stat_returns_by_series[sym] = {}
        else:
            b_stat_map, paired_p, paired_b = _paired_benchmark_returns(
                stat_dates,
                stat_aligned_returns,
                [aligned_vals[idx] for idx in stat_indices],
                require_consecutive_months=resampled_for_stats,
                skip_multi_month_gaps=(not resampled_for_stats and stats_freq_label == "monthly"),
                last_settled_date=last_settled_dt if stats_freq_label == "monthly" else None,
            )
            bench_ppy = stat_ppy
            stat_returns_by_series[sym] = b_stat_map
        b_stat_returns = list(b_stat_map.values())
        correlation_labels[sym] = label

        b_twr = (overlap_vals[-1] / overlap_vals[0]) - 1.0
        b_cagr = compute_cagr(b_twr, overlap_days)
        b_vol = compute_volatility(b_stat_returns, bench_ppy)
        b_sharpe = compute_sharpe(b_stat_returns, bench_ppy, risk_free_rate=risk_free_rate)
        reg = compute_benchmark_regression(paired_p, paired_b, bench_ppy, risk_free_rate=risk_free_rate)
        has_valid_overlap = any(r is not None for r in aligned_port_returns[first_idx:])
        overlap_port_twr = (
            (port_wealth[-1] / port_wealth[first_idx]) - 1.0
            if (has_valid_overlap and port_wealth[first_idx] > 0.0)
            else None
        )
        excess = ((overlap_port_twr - b_twr) * 100.0) if overlap_port_twr is not None else None

        if b_warn:
            warnings.append(f"{label}: {b_warn}")

        r2_pct_val = _round_clean(reg["r_squared"] * 100.0, 1) if reg["r_squared"] is not None else None
        benchmark_results.append(
            {
                "symbol": sym,
                "label": label,
                "available": True,
                "observations": reg["observations"],
                "total_return_pct": _round_clean(b_twr * 100.0, 2),
                "cagr_pct": _round_clean(b_cagr * 100.0, 2) if b_cagr is not None else None,
                "volatility_pct": _round_clean(b_vol * 100.0, 2) if b_vol is not None else None,
                "sharpe_ratio": _round_clean(b_sharpe, 2) if b_sharpe is not None else None,
                "max_drawdown_pct": _round_clean(b_max_dd * 100.0, 2),
                "beta": _round_clean(reg["beta"], 2) if reg["beta"] is not None else None,
                "alpha_ann_pct": _round_clean(reg["alpha_ann"] * 100.0, 2) if reg["alpha_ann"] is not None else None,
                "alpha_t_stat": _round_clean(reg["alpha_t_stat"], 2) if reg["alpha_t_stat"] is not None else None,
                "correlation": _round_clean(reg["correlation"], 3) if reg["correlation"] is not None else None,
                "r_squared_pct": r2_pct_val,
                "low_r_squared": (r2_pct_val < 50.0) if r2_pct_val is not None else False,
                "tracking_error_pct": (
                    _round_clean(reg["tracking_error_ann"] * 100.0, 2) if reg["tracking_error_ann"] is not None else None
                ),
                "information_ratio": (
                    _round_clean(reg["information_ratio"], 2) if reg["information_ratio"] is not None else None
                ),
                "treynor_ratio": _round_clean(reg["treynor_ratio"], 3) if reg["treynor_ratio"] is not None else None,
                "up_capture_pct": _round_clean(reg["up_capture"] * 100.0, 1) if reg["up_capture"] is not None else None,
                "down_capture_pct": (
                    _round_clean(reg["down_capture"] * 100.0, 1) if reg["down_capture"] is not None else None
                ),
                "capture_ratio": _round_clean(reg["capture_ratio"], 2) if reg["capture_ratio"] is not None else None,
                "up_periods": int(reg["up_periods"]),
                "down_periods": int(reg["down_periods"]),
                "batting_average_pct": (
                    _round_clean(reg["batting_average"] * 100.0, 1) if reg["batting_average"] is not None else None
                ),
                "excess_return_pct": _round_clean(excess, 2) if excess is not None else None,
                "note": " ".join(n for n in (b_warn, cadence_note) if n) or None,
            }
        )

    if slow_month_benchmarks:
        slow_labels = ", ".join(correlation_labels[slow_sym] for slow_sym in slow_month_benchmarks)
        warnings.append(
            f"Cached prices for {slow_labels} update less often than your {stats_freq_label} snapshots, so "
            "benchmark statistics and correlations use month-end returns and rolling Beta/Alpha/R² are omitted."
        )
    if slow_omitted_benchmarks:
        slow_labels = ", ".join(correlation_labels[slow_sym] for slow_sym in slow_omitted_benchmarks)
        omitted_reason = (
            "for this window. Try a window of 6 months or longer."
            if total_days < MIN_MONTH_END_STATS_DAYS
            else "because aligned consecutive monthly or matching-cadence observations are insufficient."
        )
        warnings.append(
            f"Cached prices for {slow_labels} update less often than your {stats_freq_label} snapshots, so "
            f"benchmark risk statistics are omitted {omitted_reason}"
        )

    # Resolve effective primary benchmark (requested if available, else first available)
    avail_by_sym = {b["symbol"]: b for b in benchmark_results if b["available"]}
    if clean_primary and clean_primary in avail_by_sym:
        resolved_primary: str | None = clean_primary
    elif benchmark_results:
        resolved_primary = next((b["symbol"] for b in benchmark_results if b["available"]), None)
    else:
        resolved_primary = None
    if clean_primary and clean_primary != resolved_primary:
        fallback_desc = f"using {avail_by_sym[resolved_primary]['label']} instead" if resolved_primary else "none is available"
        warnings.append(f"Primary benchmark '{clean_primary}' is unavailable; {fallback_desc}.")

    resolved_primary_label = (
        avail_by_sym[resolved_primary]["label"]
        if resolved_primary and resolved_primary in avail_by_sym
        else provisional_primary_label
    )

    # 8. Tear Sheet Series: Calendar/Monthly Returns, Rolling Analytics, Pairwise Correlation Matrix
    calendar_returns, monthly_returns = _build_calendar_and_monthly_returns(
        dates,
        port_wealth,
        aligned_port_returns,
        benchmark_aligned_vals,
        stats_frequency=stats_freq_label,
    )
    rolling_series, rolling_window_label = _build_rolling_series(
        stat_dates,
        stat_aligned_returns,
        stat_returns_by_series.get(resolved_primary) if resolved_primary else None,
        stat_periods_per_year=stat_ppy,
        stats_frequency=stats_freq_label,
        risk_free_rate=risk_free_rate,
    )

    corr_matrix: dict[str, dict[str, float | None]] = {}
    series_keys = list(stat_returns_by_series.keys())
    for k1 in series_keys:
        corr_matrix[k1] = {}
        for k2 in series_keys:
            if k1 == k2:
                corr_matrix[k1][k2] = 1.0
            else:
                use_months = k1 in slow_benchmarks or k2 in slow_benchmarks
                source = month_returns_by_series if use_months else stat_returns_by_series
                m1 = source.get(k1, {})
                m2 = source.get(k2, {})
                common_dts = [d for d in m1 if d in m2]
                if len(common_dts) >= 3:
                    _, _, c_val = compute_alpha_beta(
                        [m1[d] for d in common_dts],
                        [m2[d] for d in common_dts],
                        12.0 if use_months else stat_ppy,
                        risk_free_rate,
                    )
                    corr_matrix[k1][k2] = _round_clean(c_val, 3) if c_val is not None else None
                else:
                    corr_matrix[k1][k2] = None

    # Bound chart arrays to stay well under the 1 MiB MCP payload cap on multi-year daily ledgers
    dd_anchors: set[int] = set()
    if dd_detail:
        date_to_idx = {dt: idx for idx, dt in enumerate(dates)}
        for dd_key in ("peak_date", "trough_date", "recovery_date"):
            d_val = dd_detail.get(dd_key)
            if isinstance(d_val, str) and d_val in date_to_idx:
                dd_anchors.add(date_to_idx[d_val])
    emitted_growth_rows = _downsample_chart_series(growth_rows, anchor_indices=dd_anchors)
    emitted_underwater = _downsample_chart_series(underwater_series, anchor_indices=dd_anchors)

    # 9. Portfolio X-Ray & Current-Mix Holdings-Weighted Risk
    xray, xray_fx_warns = _compute_portfolio_xray(
        repo,
        fx_usd_per_eur=fx_rate,
        display_currency=display_ccy,
        fx_dates=fx_dates,
        fx_vals=fx_vals,
        disp_fx_latest=disp_fx_latest,
        risk_bench_symbol=resolved_primary or provisional_primary,
        risk_bench_label=resolved_primary_label,
        custom_benchmark=custom_benchmark,
        risk_free_rate=risk_free_rate,
        as_of_date=dates[-1],
    )
    for w in xray_fx_warns:
        if w not in warnings:
            warnings.append(w)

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
        "stats_frequency": stats_freq_label,
        "stats_observations": len(stat_port_returns),
        "resampled_for_stats": resampled_for_stats,
        "primary_benchmark": resolved_primary,
        "risk_free_rate_pct": _round_clean(risk_free_rate * 100.0, 2),
        "metrics": {
            "twr_pct": twr_pct,
            "xirr_pct": xirr_pct,
            "cagr_pct": cagr_pct,
            "timing_gap_pct": timing_gap_pct,
            "volatility_pct": _round_clean(vol * 100.0, 2) if vol is not None else None,
            "sharpe_ratio": _round_clean(sharpe, 2) if sharpe is not None else None,
            "sortino_ratio": _round_clean(sortino, 2) if sortino is not None else None,
            "calmar_ratio": _round_clean(calmar, 2) if calmar is not None else None,
            "ulcer_index_pct": _round_clean(ulcer_idx * 100.0, 2) if ulcer_idx is not None else None,
            "ulcer_performance_index": _round_clean(upi, 2) if upi is not None else None,
            "omega_ratio": _round_clean(omega, 2) if omega is not None else None,
            "max_drawdown_pct": _round_clean(max_dd * 100.0, 2),
            "drawdown_detail": dd_detail,
            "return_distribution": return_dist,
        },
        "fx_attribution": fx_attribution,
        "benchmarks": benchmark_results,
        "available_benchmarks": available_benchmarks,
        "growth_series": emitted_growth_rows,
        "underwater_series": emitted_underwater,
        "calendar_returns": calendar_returns,
        "monthly_returns": monthly_returns,
        "rolling_window_label": rolling_window_label,
        "rolling_benchmark": resolved_primary,
        "rolling_series": rolling_series,
        "correlation_matrix": corr_matrix,
        "correlation_labels": correlation_labels,
        "xray": xray,
        "warnings": warnings,
        "advisory_disclaimer": (
            "Analytical performance estimates based on local SQLite snapshots and cached market data. "
            "Verify official tax-lot and brokerage statements before making investment decisions."
        ),
    }
