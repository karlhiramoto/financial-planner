"""Pure deterministic mathematical functions for Portfolio Analyst & Benchmarks.

Zero database, repository, or network dependencies — every function is pure and
directly testable against golden mathematical vectors and Hypothesis properties.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal


def _to_date(val: date | str) -> date:
    if isinstance(val, date):
        return val
    return date.fromisoformat(str(val)[:10])


def _round_clean(val: float, ndigits: int = 2) -> float:
    """Round a finite float and clamp `-0.0` to `+0.0` for clean JSON serialization."""
    return round(val, ndigits) + 0.0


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


def compute_volatility(returns: Sequence[float], periods_per_year: float) -> float | None:
    """Annualized sample volatility (`ddof=1`)."""
    if len(returns) < 2 or periods_per_year <= 0.0:
        return None
    return statistics.stdev(returns) * math.sqrt(periods_per_year)


def compute_sharpe(
    returns: Sequence[float],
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
    returns: Sequence[float],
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
        series.append({"date": dt, "drawdown_pct": _round_clean(dd * 100.0, 2)})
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
            "max_drawdown_pct": _round_clean(max_dd * 100.0, 2),
            "peak_date": max_peak_date,
            "trough_date": max_trough_date,
            "recovery_date": recovery_date,
            "recovery_days": recovery_days,
        }

    return series, max_dd, detail


def compute_alpha_beta(
    port_returns: Sequence[float],
    bench_returns: Sequence[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> tuple[float | None, float | None, float | None]:
    """Compute annualized Jensen's Alpha, Beta, and Pearson correlation vs. a benchmark."""
    n = min(len(port_returns), len(bench_returns))
    if n < 2 or periods_per_year <= 0.0:
        return None, None, None
    rp = list(port_returns[:n])
    rb = list(bench_returns[:n])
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
    if var_p > 1e-15:
        corr: float | None = max(-1.0, min(1.0, cov / math.sqrt(var_p * var_b)))
    else:
        corr = None
    return alpha_ann, beta, corr


def compute_capture_ratios(
    port_returns: Sequence[float],
    bench_returns: Sequence[float],
) -> dict[str, Any]:
    """Compute geometric Up-Capture, Down-Capture, Capture Ratio, and period counts.

    Uses standard Morningstar / CFA geometric per-period compounding:
    - Up periods (`r_b > 0`): `g_{p,U} / g_{b,U}` where `g = prod(1 + r)^(1/|U|) - 1`.
    - Down periods (`r_b < 0`): `g_{p,D} / g_{b,D}` (positive < 1.0 = cushioned drop;
      negative = portfolio gained during benchmark downturns).
    - `capture_ratio`: `up_capture / down_capture` strictly when `down_capture > 0`.
    """
    n = min(len(port_returns), len(bench_returns))
    if n == 0:
        return {
            "up_capture": None,
            "down_capture": None,
            "capture_ratio": None,
            "up_periods": 0,
            "down_periods": 0,
        }

    up_pairs = [(p, b) for p, b in zip(port_returns[:n], bench_returns[:n], strict=True) if b > 0.0]
    down_pairs = [(p, b) for p, b in zip(port_returns[:n], bench_returns[:n], strict=True) if b < 0.0]

    up_cap: float | None = None
    if up_pairs and all(
        math.isfinite(p) and math.isfinite(b) and (1.0 + p) > 0.0 and (1.0 + b) > 0.0
        for p, b in up_pairs
    ):
        inv_k = 1.0 / len(up_pairs)
        g_p = math.expm1(math.fsum(math.log1p(p) for p, _ in up_pairs) * inv_k)
        g_b = math.expm1(math.fsum(math.log1p(b) for _, b in up_pairs) * inv_k)
        if math.isfinite(g_p) and math.isfinite(g_b) and g_b > 1e-12:
            ratio = g_p / g_b
            if math.isfinite(ratio):
                up_cap = ratio

    down_cap: float | None = None
    if down_pairs and all(
        math.isfinite(p) and math.isfinite(b) and (1.0 + p) > 0.0 and (1.0 + b) > 0.0
        for p, b in down_pairs
    ):
        inv_k = 1.0 / len(down_pairs)
        g_p = math.expm1(math.fsum(math.log1p(p) for p, _ in down_pairs) * inv_k)
        g_b = math.expm1(math.fsum(math.log1p(b) for _, b in down_pairs) * inv_k)
        if math.isfinite(g_p) and math.isfinite(g_b) and g_b < -1e-12:
            ratio = g_p / g_b
            if math.isfinite(ratio):
                down_cap = ratio

    cap_ratio: float | None = None
    if up_cap is not None and down_cap is not None and down_cap > 1e-12:
        ratio = up_cap / down_cap
        if math.isfinite(ratio):
            cap_ratio = ratio

    return {
        "up_capture": up_cap,
        "down_capture": down_cap,
        "capture_ratio": cap_ratio,
        "up_periods": len(up_pairs),
        "down_periods": len(down_pairs),
    }


def compute_benchmark_regression(
    port_returns: Sequence[float],
    bench_returns: Sequence[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> dict[str, Any]:
    """Compute full OLS CAPM regression and active-risk statistics vs. a benchmark."""
    n = min(len(port_returns), len(bench_returns))
    empty: dict[str, Any] = {
        "observations": n,
        "beta": None,
        "alpha_ann": None,
        "alpha_t_stat": None,
        "correlation": None,
        "r_squared": None,
        "low_r_squared": False,
        "tracking_error_ann": None,
        "information_ratio": None,
        "treynor_ratio": None,
        "up_capture": None,
        "down_capture": None,
        "capture_ratio": None,
        "up_periods": 0,
        "down_periods": 0,
        "batting_average": None,
    }
    if n < 2 or periods_per_year <= 0.0:
        return empty

    rp = list(port_returns[:n])
    rb = list(bench_returns[:n])
    mean_p = statistics.fmean(rp)
    mean_b = statistics.fmean(rb)
    rf_p = risk_free_rate / periods_per_year

    sum_bb = sum((b - mean_b) ** 2 for b in rb)
    sum_pp = sum((p - mean_p) ** 2 for p in rp)
    sum_pb = sum((p - mean_p) * (b - mean_b) for p, b in zip(rp, rb, strict=True))

    var_b = sum_bb / (n - 1)
    var_p = sum_pp / (n - 1)
    cov = sum_pb / (n - 1)

    beta: float | None = None
    alpha_period: float | None = None
    alpha_ann: float | None = None
    alpha_t_stat: float | None = None
    corr: float | None = None
    r_squared: float | None = None
    treynor: float | None = None

    if var_b > 1e-15:
        beta = cov / var_b
        alpha_period = (mean_p - rf_p) - beta * (mean_b - rf_p)
        alpha_ann = alpha_period * periods_per_year
        if var_p > 1e-15:
            corr = max(-1.0, min(1.0, cov / math.sqrt(var_p * var_b)))
            r_squared = corr * corr

        # OLS intercept t-statistic requires df = n - 2 >= 2 and non-degenerate residual variance
        if n >= 4:
            ssr = sum(
                ((p - rf_p) - alpha_period - beta * (b - rf_p)) ** 2
                for p, b in zip(rp, rb, strict=True)
            )
            s_e2 = ssr / (n - 2)
            # Guard exact collinear floating-point roundoff from blowing up t-stat
            if s_e2 > 1e-18 * max(1.0, var_p) and sum_bb > 1e-15:
                mean_excess_b = mean_b - rf_p
                se_alpha = math.sqrt(s_e2 * ((1.0 / n) + (mean_excess_b * mean_excess_b) / sum_bb))
                if se_alpha > 1e-12:
                    t_val = alpha_period / se_alpha
                    if math.isfinite(t_val):
                        alpha_t_stat = t_val

        # Guard Treynor ratio against near-zero or negative beta (e.g., uncorrelated bond benchmarks)
        if beta > 0.05:
            treynor = (mean_p * periods_per_year - risk_free_rate) / beta

    active = [p - b for p, b in zip(rp, rb, strict=True)]
    te_ann = compute_volatility(active, periods_per_year)
    ir: float | None = None
    if te_ann is not None and te_ann > 1e-12:
        ann_active = statistics.fmean(active) * periods_per_year
        ir = ann_active / te_ann

    captures = compute_capture_ratios(rp, rb)
    batting_avg = sum(1 for a in active if a > 0.0) / float(n)

    return {
        "observations": n,
        "beta": beta,
        "alpha_ann": alpha_ann,
        "alpha_t_stat": alpha_t_stat,
        "correlation": corr,
        "r_squared": r_squared,
        "low_r_squared": r_squared is not None and r_squared < 0.50,
        "tracking_error_ann": te_ann,
        "information_ratio": ir,
        "treynor_ratio": treynor,
        "up_capture": captures["up_capture"],
        "down_capture": captures["down_capture"],
        "capture_ratio": captures["capture_ratio"],
        "up_periods": captures["up_periods"],
        "down_periods": captures["down_periods"],
        "batting_average": batting_avg,
    }


def compute_calmar(cagr: float | None, max_drawdown: float) -> float | None:
    """Compute Calmar Ratio `CAGR / |MaxDD|`; returns `None` when CAGR is undefined or MaxDD is 0."""
    if cagr is None or not math.isfinite(cagr) or not math.isfinite(max_drawdown) or max_drawdown >= -1e-6:
        return None
    return cagr / abs(max_drawdown)


def compute_ulcer_metrics(
    wealth_values: Sequence[float],
    cagr: float | None,
    risk_free_rate: float = 0.04,
) -> tuple[float | None, float | None]:
    """Compute Ulcer Index (decimal RMS drawdown) and Ulcer Performance Index `(CAGR - r_f) / UI`."""
    if len(wealth_values) < 2:
        return None, None

    running_peak = -math.inf
    sq_sum = 0.0
    for val in wealth_values:
        if val > running_peak:
            running_peak = val
        dd = ((val - running_peak) / running_peak) if running_peak > 0.0 else 0.0
        dd = min(0.0, dd)
        sq_sum += dd * dd

    ulcer = math.sqrt(sq_sum / len(wealth_values))
    upi: float | None = None
    if cagr is not None and math.isfinite(cagr) and ulcer > 1e-6:
        upi = (cagr - risk_free_rate) / ulcer
    return ulcer, upi


def compute_omega_ratio(
    returns: Sequence[float],
    periods_per_year: float,
    risk_free_rate: float = 0.04,
) -> float | None:
    """Compute Omega Ratio relative to period risk-free threshold `r_f / P`."""
    if len(returns) < 2 or periods_per_year <= 0.0:
        return None
    threshold = risk_free_rate / periods_per_year
    gains = sum(max(r - threshold, 0.0) for r in returns)
    losses = sum(max(threshold - r, 0.0) for r in returns)
    if losses <= 1e-12:
        return None
    return gains / losses


def compute_percentile_linear(values: Sequence[float], q: float) -> float | None:
    """Compute empirical quantile `q in [0, 1]` using linear interpolation (matching `numpy.percentile`)."""
    if not values or not (0.0 <= q <= 1.0):
        return None
    ordered = sorted(float(v) for v in values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    frac = pos - lo
    return ordered[lo] + frac * (ordered[hi] - ordered[lo])


def compute_return_distribution(
    returns: Sequence[float],
    period_dates: Sequence[str] | None = None,
    *,
    min_var_samples: int = 20,
) -> dict[str, Any]:
    """Compute period return distribution, skewness, and sample-gated Historical VaR/CVaR (95%)."""
    paired: list[tuple[float, str | None]] = []
    use_dates = period_dates is not None and len(period_dates) == len(returns)
    for idx, r in enumerate(returns):
        rf = float(r)
        if math.isfinite(rf):
            paired.append((rf, str(period_dates[idx]) if use_dates and period_dates is not None else None))

    n = len(paired)
    if n == 0:
        return {
            "observations": 0,
            "positive_periods_pct": None,
            "best_period_pct": None,
            "best_period_date": None,
            "worst_period_pct": None,
            "worst_period_date": None,
            "avg_up_period_pct": None,
            "avg_down_period_pct": None,
            "gain_loss_ratio": None,
            "skewness": None,
            "var_95_pct": None,
            "cvar_95_pct": None,
            "var_eligible": False,
            "min_var_samples": min_var_samples,
        }

    rs = [p[0] for p in paired]
    positive = [r for r in rs if r > 0.0]
    negative = [r for r in rs if r < 0.0]

    best_idx = max(range(n), key=lambda i: rs[i])
    worst_idx = min(range(n), key=lambda i: rs[i])

    avg_up = statistics.fmean(positive) if positive else None
    avg_down = statistics.fmean(negative) if negative else None
    gain_loss = (
        (avg_up / abs(avg_down))
        if (avg_up is not None and avg_down is not None and abs(avg_down) > 1e-12)
        else None
    )

    skewness: float | None = None
    if n >= 6:
        mean_r = statistics.fmean(rs)
        std_r = statistics.stdev(rs)
        if std_r > 1e-12:
            m3_std = sum(((r - mean_r) / std_r) ** 3 for r in rs)
            skew_val = (n / float((n - 1) * (n - 2))) * m3_std
            if math.isfinite(skew_val):
                skewness = _round_clean(skew_val, 2)

    var_95_pct: float | None = None
    cvar_95_pct: float | None = None
    var_eligible = n >= min_var_samples
    if var_eligible:
        var_val = compute_percentile_linear(rs, 0.05)
        if var_val is not None:
            tail = [r for r in rs if r <= var_val + 1e-12]
            cvar_val = statistics.fmean(tail) if tail else var_val
            var_95_pct = _round_clean(var_val * 100.0, 2)
            cvar_95_pct = _round_clean(cvar_val * 100.0, 2)

    return {
        "observations": n,
        "positive_periods_pct": _round_clean((len(positive) / float(n)) * 100.0, 1),
        "best_period_pct": _round_clean(rs[best_idx] * 100.0, 2),
        "best_period_date": paired[best_idx][1],
        "worst_period_pct": _round_clean(rs[worst_idx] * 100.0, 2),
        "worst_period_date": paired[worst_idx][1],
        "avg_up_period_pct": _round_clean(avg_up * 100.0, 2) if avg_up is not None else None,
        "avg_down_period_pct": _round_clean(avg_down * 100.0, 2) if avg_down is not None else None,
        "gain_loss_ratio": _round_clean(gain_loss, 2) if gain_loss is not None else None,
        "skewness": skewness,
        "var_95_pct": var_95_pct,
        "cvar_95_pct": cvar_95_pct,
        "var_eligible": var_eligible,
        "min_var_samples": min_var_samples,
    }


def compute_concentration_metrics(weights: Sequence[float]) -> dict[str, Any]:
    """Compute HHI, Effective Number of Holdings (`1 / sum(w^2)`), and Top-5 / Top-10 weights."""
    pos = [float(w) for w in weights if math.isfinite(float(w)) and float(w) > 0.0]
    total = sum(pos)
    if not pos or total <= 1e-12:
        return {
            "herfindahl_index": 0.0,
            "hhi_score": 0.0,
            "effective_holdings_count": 0.0,
            "top_5_weight_pct": 0.0,
            "top_10_weight_pct": 0.0,
            "tier": "Empty",
        }
    norm = sorted((w / total for w in pos), reverse=True)
    hhi = sum(w * w for w in norm)
    hhi_score = round(hhi * 10000.0, 0)
    eff_n = (1.0 / hhi) if hhi > 1e-12 else 0.0
    if hhi_score < 1500.0:
        tier = "Diversified"
    elif hhi_score < 2500.0:
        tier = "Moderate"
    else:
        tier = "Concentrated"

    return {
        "herfindahl_index": round(hhi, 4),
        "hhi_score": hhi_score,
        "effective_holdings_count": round(eff_n, 1),
        "top_5_weight_pct": round(sum(norm[:5]) * 100.0, 1),
        "top_10_weight_pct": round(sum(norm[:10]) * 100.0, 1),
        "tier": tier,
    }
