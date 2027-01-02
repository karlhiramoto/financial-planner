"""Golden mathematical vector & integration tests for Portfolio Analyst & Benchmarks."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest
from factories import freeze_utc_date

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.analyst import (
    analyze_portfolio_performance,
    compute_alpha_beta,
    compute_benchmark_regression,
    compute_cagr,
    compute_calmar,
    compute_capture_ratios,
    compute_concentration_metrics,
    compute_drawdown_series,
    compute_omega_ratio,
    compute_return_distribution,
    compute_sharpe,
    compute_sortino,
    compute_twr,
    compute_ulcer_metrics,
    compute_volatility,
    compute_xirr,
)


def test_twr_golden_vector_from_design_06() -> None:
    """Design/06 Golden Vector #3: Period 1 ($100->$110, CF $0), Period 2 ($110+$90=$200->$220) => +21.00%."""
    twr = compute_twr([(100.0, 110.0, 0.0), (110.0, 220.0, 90.0)], cf_timing="start")
    assert twr is not None
    assert math.isclose(twr, 0.21, abs_tol=1e-9)

    # End-of-period cashflow convention (design/04): R_i = (V_end - CF) / V_start - 1
    twr_end = compute_twr([(100.0, 110.0, 0.0), (110.0, 211.0, 90.0)], cf_timing="end")
    assert twr_end is not None
    # Period 2: (211 - 90) / 110 - 1 = 121 / 110 - 1 = +10% => chained +21%
    assert math.isclose(twr_end, 0.21, abs_tol=1e-9)


def test_xirr_exact_and_multi_cashflow_solutions() -> None:
    # Exact 1-year +10% return
    r1 = compute_xirr([(date(2025, 1, 1), -10_000.0), (date(2026, 1, 1), 11_000.0)])
    assert r1 is not None
    assert math.isclose(r1, 0.10, abs_tol=1e-6)

    # Multi-cashflow: verify NPV at solved XIRR equals 0
    cfs = [
        (date(2024, 1, 1), -10_000.0),
        (date(2024, 7, 1), -5_000.0),
        (date(2025, 1, 1), 2_000.0),
        (date(2025, 7, 1), 16_500.0),
    ]
    r_multi = compute_xirr(cfs)
    assert r_multi is not None
    d0 = cfs[0][0]
    npv = sum(cf / ((1.0 + r_multi) ** ((d - d0).days / 365.0)) for d, cf in cfs)
    assert abs(npv) < 1e-6

    # Invalid sign sets return None cleanly
    assert compute_xirr([(date(2025, 1, 1), 100.0), (date(2026, 1, 1), 200.0)]) is None
    assert compute_xirr([(date(2025, 1, 1), -100.0)]) is None

    # Strongly convex 20-year loss curve (regression against regula-falsi endpoint stall)
    convex_cfs = [
        (date(2005, 1, 1), -1_000_000.0),
        (date(2025, 1, 1), 1_000_000.0 * (0.4**20)),
    ]
    r_convex = compute_xirr(convex_cfs)
    assert r_convex is not None
    expected_convex = (0.4**20) ** (365.0 / (date(2025, 1, 1) - date(2005, 1, 1)).days) - 1.0
    assert math.isclose(r_convex, expected_convex, abs_tol=1e-5)


def test_cagr_volatility_sharpe_sortino_and_drawdown() -> None:
    assert compute_cagr(0.05, days=20) is None
    cagr = compute_cagr(0.21, days=730)
    assert cagr is not None
    assert math.isclose(cagr, 0.10, abs_tol=1e-3)

    returns = [0.04, -0.02, 0.03, 0.05, -0.01, 0.02, 0.04, 0.01]
    vol = compute_volatility(returns, periods_per_year=12.0)
    sharpe = compute_sharpe(returns, periods_per_year=12.0, risk_free_rate=0.04)
    sortino = compute_sortino(returns, periods_per_year=12.0, risk_free_rate=0.04)
    assert vol is not None and vol > 0
    assert sharpe is not None and sharpe > 0
    assert sortino is not None and sortino > sharpe  # Upside skew => higher Sortino

    # All-positive returns well above risk-free rate => zero downside deviation => Sortino is None
    assert compute_sortino([0.05, 0.06, 0.07], periods_per_year=12.0, risk_free_rate=0.04) is None

    dates = ["2025-01-01", "2025-02-01", "2025-03-01", "2025-04-01", "2025-05-01"]
    wealth = [100.0, 120.0, 90.0, 105.0, 125.0]
    series, max_dd, detail = compute_drawdown_series(dates, wealth)
    assert len(series) == 5
    assert math.isclose(max_dd, -0.25, abs_tol=1e-9)
    assert detail is not None
    assert detail["peak_date"] == "2025-02-01"
    assert detail["trough_date"] == "2025-03-01"
    assert detail["recovery_date"] == "2025-05-01"
    assert detail["recovery_days"] == 89


def test_alpha_beta_exact_linear_relationship() -> None:
    bench = [0.02, -0.03, 0.04, -0.01, 0.05, -0.02, 0.03, 0.01]
    # Identical series -> Beta 1.0, Alpha 0.0, Correlation 1.0
    alpha_id, beta_id, corr_id = compute_alpha_beta(bench, bench, periods_per_year=12.0, risk_free_rate=0.04)
    assert beta_id is not None and math.isclose(beta_id, 1.0, abs_tol=1e-9)
    assert alpha_id is not None and math.isclose(alpha_id, 0.0, abs_tol=1e-9)
    assert corr_id is not None and math.isclose(corr_id, 1.0, abs_tol=1e-9)

    # r_p = rf_p + 1.5*(r_b - rf_p) + 0.002 => beta = 1.5, annualized alpha = 0.002 * 12 = +2.4%
    rf_p = 0.04 / 12.0
    port = [rf_p + 1.5 * (b - rf_p) + 0.002 for b in bench]
    alpha, beta, corr = compute_alpha_beta(port, bench, periods_per_year=12.0, risk_free_rate=0.04)
    assert beta is not None and math.isclose(beta, 1.5, abs_tol=1e-9)
    assert alpha is not None and math.isclose(alpha, 0.024, abs_tol=1e-9)
    assert corr is not None and math.isclose(corr, 1.0, abs_tol=1e-9)


def test_analyze_portfolio_performance_on_demo_ledger_and_blends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_utc_date(monkeypatch, date(2026, 11, 27))
    repo = LedgerRepository(tmp_path / "demo.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    res = analyze_portfolio_performance(
        repo,
        timeframe="3Y",
        benchmarks=["^GSPC", "^NDX", "60/40"],
        currency="USD",
        custom_benchmark={"VT": 0.7, "AGG": 0.3},
    )
    assert res["timeframe"] == "3Y"
    assert res["currency"] == "USD"
    assert res["data_points"] >= 10
    assert res["metrics"]["twr_pct"] is not None
    assert res["metrics"]["xirr_pct"] is not None
    assert res["metrics"]["cagr_pct"] is not None
    assert res["metrics"]["volatility_pct"] is not None
    assert res["metrics"]["sharpe_ratio"] is not None
    assert len(res["growth_series"]) == res["data_points"]
    assert res["growth_series"][0]["portfolio"] == 10000.0

    by_sym = {b["symbol"]: b for b in res["benchmarks"]}
    assert set(by_sym.keys()) == {"^GSPC", "^NDX", "60/40", "CUSTOM"}
    for sym in ("^GSPC", "^NDX", "60/40", "CUSTOM"):
        assert by_sym[sym]["available"] is True
        assert by_sym[sym]["beta"] is not None
        assert by_sym[sym]["alpha_ann_pct"] is not None

    # Regression check: demo benchmarks must have realistic annualized volatilities & drawdowns (not sawtooth spikes)
    assert by_sym["^GSPC"]["volatility_pct"] < 30.0
    assert by_sym["^GSPC"]["max_drawdown_pct"] > -30.0
    assert by_sym["^NDX"]["volatility_pct"] < 40.0
    assert by_sym["60/40"]["volatility_pct"] < by_sym["^GSPC"]["volatility_pct"]

    # Portfolio X-Ray verifies MER, yield, breakdowns, and ACME single-stock concentration alert
    xray = res["xray"]
    assert xray["total_investable_usd"] > 500_000
    assert xray["weighted_expense_ratio_bps"] > 0
    assert xray["weighted_dividend_yield_pct"] > 0
    assert any(a["ticker"] == "ACME" for a in xray["concentration_alerts"])
    assert len(xray["top_holdings"]) >= 5

    # EUR view converts both portfolio and USD benchmarks cleanly
    res_eur = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"], currency="EUR")
    assert res_eur["currency"] == "EUR"
    assert res_eur["metrics"]["twr_pct"] is not None


def test_partial_overlap_benchmark_alignment_and_invalid_timeframe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_utc_date(monkeypatch, date(2026, 11, 27))
    repo = LedgerRepository(tmp_path / "partial.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))
    # Insert a newly launched benchmark with history only in 2026
    for dt_str, px in [
        ("2026-01-01", 100.0),
        ("2026-03-01", 105.0),
        ("2026-06-01", 102.0),
        ("2026-09-01", 112.0),
    ]:
        repo.upsert_benchmark_price("NEWETF", dt_str, px, "USD", "test")

    res = analyze_portfolio_performance(repo, timeframe="3Y", benchmarks=["NEWETF"])
    b = res["benchmarks"][0]
    assert b["available"] is True
    assert b["note"] is not None and "Aligned from" in b["note"]
    assert res["growth_series"][0].get("NEWETF") is None
    assert res["growth_series"][-1].get("NEWETF") is not None

    with pytest.raises(ValueError, match="Unsupported timeframe"):
        analyze_portfolio_performance(repo, timeframe="10Y")  # type: ignore[arg-type]


def test_analyst_edge_cases_negative_custom_weights_and_partial_cost_basis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_utc_date(monkeypatch, date(2026, 11, 27))
    repo = LedgerRepository(tmp_path / "edge.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    # Passing CUSTOM in benchmarks AND custom_benchmark must not duplicate; negative weights rejected
    res = analyze_portfolio_performance(
        repo,
        timeframe="1Y",
        benchmarks=["^GSPC", "CUSTOM"],
        custom_benchmark={"^GSPC": 1.5, "AGG": -0.5},
    )
    custom_entries = [b for b in res["benchmarks"] if b["symbol"] == "CUSTOM"]
    assert len(custom_entries) == 1
    assert custom_entries[0]["available"] is False

    # Adding a second VOO lot with missing cost basis (0.0) must not overstate unrealized gain
    repo.upsert_holding(
        {
            "account_id": "demo_rh_taxable",
            "as_of_date": "2026-11-27",
            "ticker": "VOO",
            "normalized_ticker": "VOO",
            "name": "Vanguard S&P 500 ETF",
            "asset_category": "S&P 500",
            "currency": "USD",
            "quantity": 100.0,
            "cost_basis_local": 0.0,
            "market_price_local": 560.0,
            "market_value_local": 56000.0,
            "market_value_usd": 56000.0,
            "market_value_eur": 49122.81,
            "source": "ofx_statement",
        }
    )
    res2 = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"])
    voo_row = next(h for h in res2["xray"]["top_holdings"] if h["ticker"] == "VOO")
    assert voo_row["unrealized_gain_usd"] is None


def test_benchmark_regression_r_squared_tstat_active_risk_and_capture_golden_vectors() -> None:
    """Verify exact OLS regression (R², alpha t-stat, TE, IR, Treynor) and geometric Up/Down Capture."""
    bench = [0.02, -0.03, 0.04, -0.01, 0.05, -0.02, 0.03, 0.01]
    rf_p = 0.04 / 12.0

    # 1. Exact collinear series -> R² = 1.0, low_r_squared = False, residual noise == 0 => alpha_t_stat is None
    collinear = [rf_p + 1.2 * (b - rf_p) + 0.002 for b in bench]
    reg_col = compute_benchmark_regression(collinear, bench, periods_per_year=12.0, risk_free_rate=0.04)
    assert reg_col["observations"] == 8
    assert reg_col["beta"] is not None and math.isclose(reg_col["beta"], 1.2, abs_tol=1e-9)
    assert reg_col["alpha_ann"] is not None and math.isclose(reg_col["alpha_ann"], 0.024, abs_tol=1e-9)
    assert reg_col["r_squared"] is not None and math.isclose(reg_col["r_squared"], 1.0, abs_tol=1e-9)
    assert reg_col["low_r_squared"] is False
    assert reg_col["alpha_t_stat"] is None
    assert reg_col["treynor_ratio"] is not None
    expected_treynor = (sum(collinear) / len(collinear) * 12.0 - 0.04) / 1.2
    assert math.isclose(reg_col["treynor_ratio"], expected_treynor, abs_tol=1e-9)

    # 2. Noisy positive alpha -> exact closed-form R², alpha_t_stat, TE, IR, and Batting Avg
    noise = [0.003, -0.002, 0.004, -0.001, 0.002, -0.003, 0.001, 0.002]
    noisy = [rf_p + 0.9 * (b - rf_p) + 0.005 + e for b, e in zip(bench, noise, strict=True)]
    reg_noisy = compute_benchmark_regression(noisy, bench, periods_per_year=12.0, risk_free_rate=0.04)
    mean_b = sum(bench) / len(bench)
    mean_p = sum(noisy) / len(noisy)
    sum_bb = sum((b - mean_b) ** 2 for b in bench)
    sum_pp = sum((p - mean_p) ** 2 for p in noisy)
    sum_pb = sum((p - mean_p) * (b - mean_b) for p, b in zip(noisy, bench, strict=True))
    exp_beta = sum_pb / sum_bb
    exp_alpha_p = (mean_p - rf_p) - exp_beta * (mean_b - rf_p)
    exp_r2 = (sum_pb * sum_pb) / (sum_pp * sum_bb)
    exp_ssr = sum(((p - rf_p) - exp_alpha_p - exp_beta * (b - rf_p)) ** 2 for p, b in zip(noisy, bench, strict=True))
    exp_se_alpha = math.sqrt((exp_ssr / (len(bench) - 2)) * (1.0 / len(bench) + ((mean_b - rf_p) ** 2) / sum_bb))
    exp_t_stat = exp_alpha_p / exp_se_alpha
    assert reg_noisy["r_squared"] is not None and math.isclose(reg_noisy["r_squared"], exp_r2, abs_tol=1e-9)
    assert reg_noisy["alpha_t_stat"] is not None and math.isclose(reg_noisy["alpha_t_stat"], exp_t_stat, abs_tol=1e-9)
    active = [p - b for p, b in zip(noisy, bench, strict=True)]
    expected_te = compute_volatility(active, 12.0)
    assert expected_te is not None and reg_noisy["tracking_error_ann"] is not None
    assert math.isclose(reg_noisy["tracking_error_ann"], expected_te, abs_tol=1e-9)
    expected_ir = (sum(active) / len(active) * 12.0) / expected_te
    assert reg_noisy["information_ratio"] is not None
    assert math.isclose(reg_noisy["information_ratio"], expected_ir, abs_tol=1e-9)
    expected_batting = sum(1 for a in active if a > 0) / len(active)
    assert reg_noisy["batting_average"] is not None
    assert math.isclose(reg_noisy["batting_average"], expected_batting, abs_tol=1e-9)

    # Constant benchmark (var_b == 0): CAPM fields None, active TE & batting average still computed
    reg_const = compute_benchmark_regression([0.02, -0.01, 0.03, 0.00], [0.0, 0.0, 0.0, 0.0], 12.0, 0.04)
    assert reg_const["beta"] is None and reg_const["r_squared"] is None and reg_const["treynor_ratio"] is None
    assert reg_const["tracking_error_ann"] is not None and reg_const["batting_average"] == 0.5

    # 3. N = 3 -> alpha_t_stat strictly None (df = N - 2 < 2 guard)
    reg_small = compute_benchmark_regression(noisy[:3], bench[:3], periods_per_year=12.0, risk_free_rate=0.04)
    assert reg_small["alpha_t_stat"] is None

    # 4. Negative / near-zero beta benchmark -> Treynor guarded to None
    inv_port = [0.01, 0.02, -0.01, 0.015, -0.02, 0.01, -0.01, 0.005]
    reg_inv = compute_benchmark_regression(inv_port, bench, periods_per_year=12.0, risk_free_rate=0.04)
    assert reg_inv["beta"] is not None and reg_inv["beta"] < 0.05
    assert reg_inv["treynor_ratio"] is None

    # 5. Non-constant Geometric Up/Down Capture golden vector (distinguishes geometric from arithmetic mean)
    # Up periods: b=[0.10, 0.10] -> g_b=0.10; p=[0.20, 0.00] -> g_p=sqrt(1.2)-1=0.095445115 (arith would be 0.10!)
    # Down periods: b=[-0.20, -0.04] -> g_b=sqrt(0.768)-1=-0.1236438; p=[-0.10, -0.02] -> g_p=sqrt(0.882)-1=-0.0608518
    cap = compute_capture_ratios([0.20, -0.10, 0.00, -0.02], [0.10, -0.20, 0.10, -0.04])
    exp_up = (math.sqrt(1.20) - 1.0) / 0.10
    exp_down = (math.sqrt(0.882) - 1.0) / (math.sqrt(0.768) - 1.0)
    assert cap["up_periods"] == 2 and cap["down_periods"] == 2
    assert cap["up_capture"] is not None and math.isclose(cap["up_capture"], exp_up, abs_tol=1e-9)
    assert cap["down_capture"] is not None and math.isclose(cap["down_capture"], exp_down, abs_tol=1e-9)
    assert cap["capture_ratio"] is not None and math.isclose(cap["capture_ratio"], exp_up / exp_down, abs_tol=1e-9)

    # Long high-return series must NOT overflow to inf/nan in log-space geometric compounding
    cap_long = compute_capture_ratios([1.0] * 1100, [0.01] * 1100)
    assert cap_long["up_capture"] is not None and math.isfinite(cap_long["up_capture"])
    assert math.isclose(cap_long["up_capture"], 100.0, rel_tol=1e-9)

    # Portfolio gains during benchmark drops => negative down_capture, capture_ratio is None
    cap_neg = compute_capture_ratios([0.05, 0.02], [0.05, -0.04])
    assert cap_neg["down_capture"] is not None and cap_neg["down_capture"] < 0.0
    assert cap_neg["capture_ratio"] is None


def test_calmar_ulcer_omega_return_distribution_and_concentration_golden_vectors() -> None:
    """Verify Calmar, Ulcer Index/UPI, Omega, VaR/CVaR gating, Skewness, and HHI / N_eff."""
    assert compute_calmar(0.12, -0.24) == pytest.approx(0.5, abs=1e-9)
    assert compute_calmar(0.12, 0.0) is None
    assert compute_calmar(None, -0.20) is None

    # Wealth [100, 90, 90, 100]: drawdowns [0, -0.1, -0.1, 0] -> UI = sqrt((0.01 + 0.01)/4) = sqrt(0.005)
    ui, upi = compute_ulcer_metrics([100.0, 90.0, 90.0, 100.0], cagr=0.14, risk_free_rate=0.04)
    assert ui is not None and math.isclose(ui, math.sqrt(0.005), abs_tol=1e-9)
    assert upi is not None and math.isclose(upi, 0.10 / math.sqrt(0.005), abs_tol=1e-9)

    # Zero drawdown => UI = 0, UPI = None
    ui0, upi0 = compute_ulcer_metrics([100.0, 105.0, 110.0], cagr=0.10, risk_free_rate=0.04)
    assert ui0 == 0.0 and upi0 is None

    # Omega Ratio: rf = 0.12 / 12 = 0.01 threshold per month -> gains=(0.03+0.01)=0.04, losses=(0.03+0.02)=0.05 => 0.80
    omega_rf = compute_omega_ratio([0.04, -0.02, 0.02, -0.01], periods_per_year=12.0, risk_free_rate=0.12)
    assert omega_rf is not None and math.isclose(omega_rf, 0.04 / 0.05, abs_tol=1e-9)
    omega0 = compute_omega_ratio([0.04, -0.02, 0.02, -0.01], periods_per_year=12.0, risk_free_rate=0.0)
    assert omega0 is not None and math.isclose(omega0, 0.06 / 0.03, abs_tol=1e-9)
    assert compute_omega_ratio([0.05, 0.06, 0.07], periods_per_year=12.0, risk_free_rate=0.0) is None

    # No -0.0 leakage on tiny drawdown
    dd_tiny, _, _ = compute_drawdown_series(["2026-01-01", "2026-02-01"], [10000.0, 9999.9])
    assert dd_tiny[1]["drawdown_pct"] == 0.0 and math.copysign(1.0, dd_tiny[1]["drawdown_pct"]) == 1.0

    # Return distribution: N=5 blocks skewness; N=19 blocks VaR/CVaR; N=20 enables exact linear 5th-percentile VaR & CVaR
    dist_5 = compute_return_distribution([0.01, -0.02, 0.03, 0.04, -0.01])
    assert dist_5["skewness"] is None
    assert dist_5["positive_periods_pct"] == 60.0
    assert dist_5["avg_up_period_pct"] == pytest.approx(2.67, abs=0.01)
    assert dist_5["avg_down_period_pct"] == pytest.approx(-1.5, abs=0.01)
    assert dist_5["gain_loss_ratio"] == pytest.approx((8.0 / 3.0) / 1.5, abs=0.02)

    rets_19 = [0.02 if i % 3 else -0.03 for i in range(19)]
    dist_19 = compute_return_distribution(rets_19)
    assert dist_19["var_eligible"] is False
    assert dist_19["var_95_pct"] is None and dist_19["cvar_95_pct"] is None
    assert dist_19["skewness"] is not None

    # Exact linear 5th percentile for sorted 20 values: pos = 0.05 * 19 = 0.95 -> x[0] + 0.95*(x[1]-x[0]) = -0.10 + 0.95*0.04 = -0.062
    rets_20 = [-0.10, -0.06] + [0.01 * ((i % 4) - 1) for i in range(18)]
    dates_20 = [f"2025-{(i % 12) + 1:02d}-01" for i in range(20)]
    dist_20 = compute_return_distribution(rets_20, dates_20)
    assert dist_20["var_eligible"] is True
    assert dist_20["var_95_pct"] == -6.2
    assert dist_20["cvar_95_pct"] == -10.0
    assert dist_20["worst_period_pct"] == -10.0
    assert dist_20["worst_period_date"] == "2025-01-01"
    # Verify exact Fisher-Pearson adjusted skewness
    mean_20 = sum(rets_20) / 20.0
    std_20 = math.sqrt(sum((r - mean_20) ** 2 for r in rets_20) / 19.0)
    exp_skew = (20.0 / (19.0 * 18.0)) * sum(((r - mean_20) / std_20) ** 3 for r in rets_20)
    assert dist_20["skewness"] == round(exp_skew, 2)

    # Concentration: 4 equal holdings => HHI = 0.25 (2500), N_eff = 4.0; 10 equal => HHI = 1000, N_eff = 10.0
    c4 = compute_concentration_metrics([25.0, 25.0, 25.0, 25.0])
    assert c4["herfindahl_index"] == 0.25
    assert c4["hhi_score"] == 2500.0
    assert c4["effective_holdings_count"] == 4.0
    assert c4["tier"] == "Concentrated"

    c10 = compute_concentration_metrics([10.0] * 10)
    assert c10["hhi_score"] == 1000.0
    assert c10["effective_holdings_count"] == 10.0
    assert c10["top_5_weight_pct"] == 50.0
    assert c10["top_10_weight_pct"] == 100.0
    assert c10["tier"] == "Diversified"


def test_mixed_cadence_monthly_plus_daily_resampling_prevents_annualization_distortion(tmp_path: Path) -> None:
    """Mixed monthly + recent daily snapshots (>=180d) resample to month-end returns for unbiased stats."""
    repo = LedgerRepository(tmp_path / "mixed.db")
    # Anchor dates relative to utc_today() so 1Y and 1M windows stay clock-independent
    from datetime import timedelta
    from financial_planner.util.dates import utc_today

    today = utc_today()
    repo.upsert_fx_rate(today.isoformat(), "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account(
        {"id": "a1", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "currency": "USD", "balance_local": 115000.0}
    )

    # 12 prior month-end snapshots with realistic ~3% monthly swings (~12% ann. vol)
    monthly_vals = [
        100000.0, 103000.0, 99500.0, 102800.0, 106200.0, 103100.0,
        107000.0, 110200.0, 106800.0, 111000.0, 114000.0, 112000.0,
    ]
    cursor = today.replace(day=1)
    month_ends: list[date] = []
    for _ in range(12):
        prev_month_end = cursor - timedelta(days=1)
        month_ends.append(prev_month_end)
        cursor = prev_month_end.replace(day=1)
    month_ends.reverse()

    for dt_obj, val in zip(month_ends, monthly_vals, strict=True):
        dt_s = dt_obj.isoformat()
        repo.upsert_net_worth_snapshot(
            {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10}
        )
        repo.upsert_benchmark_price("^GSPC", dt_s, val / 20.0, "USD", "test")

    # Add 20 daily snapshots leading up to today with small daily moves
    val = 112000.0
    for offset in range(20, 0, -1):
        dt_obj = today - timedelta(days=offset)
        if dt_obj <= month_ends[-1]:
            continue
        dt_s = dt_obj.isoformat()
        val = round(val * (1.0015 if offset % 2 == 0 else 0.9995), 2)
        repo.upsert_net_worth_snapshot(
            {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10}
        )
        repo.upsert_benchmark_price("^GSPC", dt_s, val / 20.0, "USD", "test")
    # Ensure at least 10 daily points even early in the month by placing them inside the final month when needed
    if (today - month_ends[-1]).days < 10:
        for offset in range(1, 11):
            dt_s = (month_ends[-1] - timedelta(days=offset)).isoformat()
            val = round(112000.0 * (1.001 if offset % 2 == 0 else 0.999), 2)
            repo.upsert_net_worth_snapshot(
                {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10}
            )
            repo.upsert_benchmark_price("^GSPC", dt_s, val / 20.0, "USD", "test")
    repo.upsert_benchmark_price("^GSPC", today.isoformat(), 115000.0 / 20.0, "USD", "test")

    # 1Y window mixes 11+ monthly gaps + daily gaps => must resample to monthly for stats!
    res_1y = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"])
    assert res_1y["resampled_for_stats"] is True
    assert res_1y["stats_frequency"] == "monthly"
    assert res_1y["metrics"]["volatility_pct"] is not None
    # True monthly annualized vol is ~10-15%; without resampling, sqrt(252) on mixed gaps would distort > 35%
    assert 5.0 < res_1y["metrics"]["volatility_pct"] < 25.0
    assert len(res_1y["growth_series"]) == res_1y["data_points"]
    assert len(res_1y["monthly_returns"]) >= 10

    # Short 1M window stays native daily without resampling
    res_1m = analyze_portfolio_performance(repo, timeframe="1M", benchmarks=["^GSPC"])
    assert res_1m["resampled_for_stats"] is False
    assert res_1m["stats_frequency"] == "daily"


def test_demo_advanced_metrics_tearsheet_holdings_risk_fx_attribution_and_primary_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify full Tear Sheet, Holdings-Weighted Current-Mix Risk, FX Attribution, and primary benchmark switching."""
    freeze_utc_date(monkeypatch, date(2026, 11, 27))
    repo = LedgerRepository(tmp_path / "demo_adv.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    res_all = analyze_portfolio_performance(
        repo,
        timeframe="ALL",
        benchmarks=["^GSPC", "^NDX", "60/40", "AGG"],
        currency="USD",
        primary_benchmark="60/40",
    )
    assert res_all["primary_benchmark"] == "60/40"
    assert res_all["rolling_benchmark"] == "60/40"
    assert res_all["rolling_window_label"] == "4Q (1Y)"
    assert len(res_all["rolling_series"]) >= 8
    assert len(res_all["calendar_returns"]) >= 4
    assert res_all["metrics"]["calmar_ratio"] is not None
    assert res_all["metrics"]["ulcer_index_pct"] is not None and res_all["metrics"]["ulcer_index_pct"] > 0
    assert res_all["metrics"]["omega_ratio"] is not None
    assert res_all["metrics"]["return_distribution"]["observations"] >= 15
    assert res_all["fx_attribution"] is None  # USD base has no FX translation spread

    # Underwater series carries benchmark drawdown overlays
    assert any(isinstance(pt.get("^GSPC"), float) for pt in res_all["underwater_series"])
    assert any(isinstance(pt.get("60/40"), float) for pt in res_all["underwater_series"])

    by_sym = {b["symbol"]: b for b in res_all["benchmarks"]}
    assert by_sym["^GSPC"]["r_squared_pct"] is not None and 0.0 <= by_sym["^GSPC"]["r_squared_pct"] <= 100.0
    assert by_sym["^GSPC"]["tracking_error_pct"] is not None
    assert by_sym["^GSPC"]["up_capture_pct"] is not None
    assert by_sym["^GSPC"]["down_capture_pct"] is not None
    assert by_sym["^GSPC"]["batting_average_pct"] is not None
    # AGG bonds have low R² vs equity-heavy demo portfolio; Treynor is guarded iff beta <= 0.05
    assert by_sym["AGG"]["low_r_squared"] is True
    assert (by_sym["AGG"]["beta"] is None or by_sym["AGG"]["beta"] <= 0.05) == (
        by_sym["AGG"]["treynor_ratio"] is None
    )

    # X-Ray concentration & Current-Mix Holdings Risk from seeded v9 security_prices
    conc = res_all["xray"]["concentration"]
    assert conc["effective_holdings_count"] > 4.0
    assert 0.0 < conc["herfindahl_index"] < 0.5
    assert conc["top_5_weight_pct"] > 0.0

    hrisk = res_all["xray"]["holdings_risk"]
    assert hrisk["available"] is True
    assert hrisk["benchmark_symbol"] == "60/40"
    assert hrisk["coverage_pct"] == 100.0
    assert hrisk["observations"] >= 24
    assert hrisk["volatility_pct"] is not None and hrisk["volatility_pct"] > 0
    assert hrisk["diversification_benefit_pct"] is not None and hrisk["diversification_benefit_pct"] >= 0.0
    assert hrisk["beta"] is not None and hrisk["r_squared_pct"] is not None and hrisk["r_squared_pct"] > 50.0
    voo = next(h for h in res_all["xray"]["top_holdings"] if h["ticker"] == "VOO")
    assert voo["trailing_beta"] is not None and voo["trailing_volatility_pct"] is not None

    # Non-USD FX Return Attribution additive identity: local_usd_twr_pct + fx_impact_pct == display_twr_pct
    res_eur = analyze_portfolio_performance(repo, timeframe="3Y", benchmarks=["^GSPC"], currency="EUR")
    fx_attr = res_eur["fx_attribution"]
    assert fx_attr is not None
    assert fx_attr["display_currency"] == "EUR"
    assert math.isclose(
        fx_attr["local_usd_twr_pct"] + fx_attr["fx_impact_pct"],
        fx_attr["display_twr_pct"],
        abs_tol=1e-6,
    )
    if res_eur["metrics"]["xirr_pct"] is not None and res_eur["metrics"]["cagr_pct"] is not None:
        assert math.isclose(
            res_eur["metrics"]["timing_gap_pct"],
            round(res_eur["metrics"]["xirr_pct"] - res_eur["metrics"]["cagr_pct"], 2),
            abs_tol=1e-6,
        )


def test_holdings_risk_low_coverage_fallback_without_security_prices(tmp_path: Path) -> None:
    """When security_prices are absent, holdings_risk reports available=False cleanly without failing."""
    repo = LedgerRepository(tmp_path / "no_sec.db")
    repo.upsert_fx_rate("2026-11-27", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Taxable", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "a1",
            "as_of_date": "2026-11-27",
            "ticker": "XYZ",
            "normalized_ticker": "XYZ",
            "name": "XYZ Corp",
            "asset_category": "US Equity",
            "currency": "USD",
            "quantity": 100.0,
            "market_price_local": 100.0,
            "market_value_local": 10000.0,
            "market_value_usd": 10000.0,
            "market_value_eur": 9090.91,
            "source": "manual",
        }
    )
    res = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"])
    assert res["xray"]["holdings_risk"]["available"] is False
    assert res["xray"]["holdings_risk"]["coverage_pct"] == 0.0
    assert res["xray"]["concentration"]["effective_holdings_count"] == 1.0
    assert res["xray"]["concentration"]["herfindahl_index"] == 1.0


def test_resampling_stub_exclusion_ulcer_parity_uniform_daily_and_chart_cap(tmp_path: Path) -> None:
    """Verify `<15d` stub exclusion, Ulcer Index resampling parity, uniform-daily retention, and 400-pt chart cap."""
    from datetime import timedelta
    from financial_planner.engines.analyst import MAX_CHART_SERIES_POINTS, _downsample_chart_series, _resample_for_statistics

    # 1. Mixed cadence with 5-day trailing stub (< 15d) drops stub from stats while 20-day month is kept
    dates_stub = [f"2025-{m:02d}-28" for m in range(1, 13)] + [f"2026-01-0{d}" for d in range(1, 6)]
    wealth_stub = [10000.0 * (1.01**i) for i in range(len(dates_stub))]
    rets_stub: list[float | None] = [0.01] * (len(dates_stub) - 1)
    _, s_dates, s_rets, _, s_freq, resampled = _resample_for_statistics(
        dates_stub, wealth_stub, rets_stub, raw_periods_per_year=252.0, raw_freq_label="daily"
    )
    assert resampled is True and s_freq == "monthly"
    assert s_dates[-1] == "2025-12-28"  # 5-day Jan 2026 stub dropped
    assert len(s_rets) == 11

    dates_full = [f"2025-{m:02d}-28" for m in range(1, 13)] + [f"2026-01-{d:02d}" for d in range(15, 21)]
    wealth_full = [10000.0 * (1.01**i) for i in range(len(dates_full))]
    rets_full: list[float | None] = [0.01] * (len(dates_full) - 1)
    _, s_dates2, s_rets2, _, _, resampled2 = _resample_for_statistics(
        dates_full, wealth_full, rets_full, raw_periods_per_year=252.0, raw_freq_label="daily"
    )
    assert resampled2 is True
    assert s_dates2[-1] == "2026-01-20"  # 23-day Jan 2026 interval retained
    assert len(s_rets2) == 12

    # 2. Uniform-daily >180d series (zero long gaps) MUST NOT resample to monthly
    d0 = date(2025, 1, 1)
    daily_dates = [(d0 + timedelta(days=i)).isoformat() for i in range(220)]
    daily_wealth = [10000.0 + i * 5.0 for i in range(220)]
    daily_rets: list[float | None] = [0.0005] * 219
    _, ud_dates, _, _, ud_freq, ud_resamp = _resample_for_statistics(
        daily_dates, daily_wealth, daily_rets, raw_periods_per_year=252.0, raw_freq_label="daily"
    )
    assert ud_resamp is False and ud_freq == "daily" and len(ud_dates) == 220

    # 3. Ulcer Index on mixed monthly + 30 daily ATHs matches uniform monthly Ulcer (not diluted by daily ATH points)
    repo = LedgerRepository(tmp_path / "ulcer_mixed.db")
    repo.upsert_fx_rate("2026-05-30", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD", "balance_local": 110000.0})
    monthly_pts = [
        ("2025-05-31", 100000.0), ("2025-06-30", 100000.0), ("2025-07-31", 85000.0),
        ("2025-08-31", 85000.0), ("2025-09-30", 85000.0), ("2025-10-31", 90000.0),
        ("2025-11-30", 95000.0), ("2025-12-31", 100000.0), ("2026-01-31", 102000.0),
        ("2026-02-28", 105000.0), ("2026-03-31", 108000.0), ("2026-04-30", 110000.0),
    ]
    for dt_s, v in monthly_pts:
        repo.upsert_net_worth_snapshot({"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": v, "total_usd": v, "total_eur": v / 1.10})
    for day in range(1, 28):
        repo.upsert_net_worth_snapshot({"as_of_date": f"2026-05-{day:02d}", "fx_usd_per_eur": 1.10, "brokers_usd": 110000.0, "total_usd": 110000.0, "total_eur": 100000.0})
    res_u = analyze_portfolio_performance(repo, timeframe="ALL", benchmarks=[])
    assert res_u["resampled_for_stats"] is True
    # Pure monthly Ulcer over 13 months with 3×-15%, -10%, -5% is ~6.6%; un-resampled 40 pts would be ~3.7%
    assert res_u["metrics"]["ulcer_index_pct"] is not None and res_u["metrics"]["ulcer_index_pct"] > 5.5

    # 4. Chart downsampler bounds 600 points to <= MAX_CHART_SERIES_POINTS while preserving anchors
    big_rows = [{"date": f"d{i}", "portfolio": float(i)} for i in range(600)]
    capped = _downsample_chart_series(big_rows, anchor_indices={123, 456})
    assert len(capped) <= MAX_CHART_SERIES_POINTS
    capped_dates = {r["date"] for r in capped}
    assert {"d0", "d123", "d456", "d599"}.issubset(capped_dates)


def test_deterministic_fx_attribution_calendar_partial_vs_ytd_and_reserved_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify non-tautological FX attribution, mid-year partial vs YTD labeling, and reserved series key guards."""
    repo = LedgerRepository(tmp_path / "fx_cal.db")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD", "balance_local": 100000.0})

    # Flat USD portfolio ($100k -> $100k) while EUR/USD drops 1.20 -> 1.00 => EUR return = +20.0%, USD return = 0.0%
    snaps = [
        ("2025-06-30", 1.20, 100000.0),
        ("2025-12-31", 1.10, 100000.0),
        ("2026-06-30", 1.00, 100000.0),
    ]
    for dt_s, fx, val in snaps:
        repo.upsert_fx_rate(dt_s, "EUR", "USD", fx, "test")
        repo.upsert_net_worth_snapshot({"as_of_date": dt_s, "fx_usd_per_eur": fx, "brokers_usd": val, "total_usd": val, "total_eur": val / fx})
    repo.upsert_fx_rate("2026-06-30", "EUR", "USD", 1.00, "test")

    res_eur = analyze_portfolio_performance(repo, timeframe="ALL", benchmarks=[], currency="EUR")
    fx_a = res_eur["fx_attribution"]
    assert fx_a is not None
    assert fx_a["local_usd_twr_pct"] == 0.0
    assert fx_a["display_twr_pct"] == 20.0
    assert fx_a["fx_return_pct"] == 20.0
    assert fx_a["fx_impact_pct"] == 20.0

    # Calendar year 2025 starts mid-year (2025-06-30) => is_partial=True, is_ytd=False
    cal_by_yr = {r["year"]: r for r in res_eur["calendar_returns"]}
    assert cal_by_yr[2025]["is_partial"] is True and cal_by_yr[2025]["is_ytd"] is False

    # Mid-year 1M window on demo data MUST NOT be marked `is_ytd: True`
    freeze_utc_date(monkeypatch, date(2026, 11, 27))
    demo_repo = LedgerRepository(tmp_path / "demo_1m.db")
    seed_demo_data(demo_repo, reference_date=date(2026, 11, 27))
    res_1m = analyze_portfolio_performance(demo_repo, timeframe="1M", benchmarks=["^GSPC"])
    assert res_1m["calendar_returns"]
    assert res_1m["calendar_returns"][-1]["is_partial"] is True
    assert res_1m["calendar_returns"][-1]["is_ytd"] is False

    # Jan-2 year-rollover 1M window anchored to fresh Dec 31 prior-year snapshot IS YTD (not partial)
    freeze_utc_date(monkeypatch, date(2027, 1, 2))
    demo_repo_jan = LedgerRepository(tmp_path / "demo_1m_jan.db")
    seed_demo_data(demo_repo_jan, reference_date=date(2027, 1, 2))
    res_1m_jan = analyze_portfolio_performance(demo_repo_jan, timeframe="1M", benchmarks=["^GSPC"])
    assert res_1m_jan["calendar_returns"]
    assert res_1m_jan["calendar_returns"][-1]["year"] == 2027
    assert res_1m_jan["calendar_returns"][-1]["is_partial"] is False
    assert res_1m_jan["calendar_returns"][-1]["is_ytd"] is True

    # Reserved series keys must be rejected
    for bad in ("date", "Portfolio", "drawdown_pct", "YEAR"):
        with pytest.raises(ValueError, match="reserved series key"):
            analyze_portfolio_performance(demo_repo_jan, timeframe="1Y", benchmarks=[bad])
        with pytest.raises(ValueError, match="reserved series key"):
            analyze_portfolio_performance(demo_repo_jan, timeframe="1Y", benchmarks=["^GSPC"], primary_benchmark=bad)
        with pytest.raises(ValueError, match="reserved series key"):
            analyze_portfolio_performance(demo_repo_jan, timeframe="1Y", benchmarks=["^GSPC"], custom_benchmark={bad: 1.0})


def test_holdings_risk_benchmark_fallback_greedy_intersection_fx_and_diversification(tmp_path: Path) -> None:
    """Verify benchmark_prices fallback over sparse stubs, greedy overlap with short IPO, inverted FX, and div benefit > 0."""
    repo = LedgerRepository(tmp_path / "hrisk.db")
    repo.upsert_fx_rate("2026-10-31", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD"})

    # 2 anti-correlated holdings (45% AAA, 45% VGK via benchmark_prices) + 10% tiny IPO with only 2 months
    for ticker, val in (("AAA", 45000.0), ("VGK", 45000.0), ("NEWIPO", 10000.0)):
        repo.upsert_holding(
            {
                "account_id": "a1",
                "as_of_date": "2026-10-31",
                "ticker": ticker,
                "normalized_ticker": ticker,
                "name": ticker,
                "asset_category": "US Equity",
                "currency": "USD",
                "quantity": val / 100.0,
                "market_price_local": 100.0,
                "market_value_local": val,
                "market_value_usd": val,
                "market_value_eur": val / 1.10,
                "source": "manual",
            }
        )

    # Seed 10 months of anti-correlated prices for AAA (in security_prices) and VGK (only 2-row stub in security_prices, 10 in benchmark_prices)
    months = [f"2026-{m:02d}-28" for m in range(1, 11)]
    aaa_px = [100.0, 108.0, 96.0, 106.0, 95.0, 107.0, 94.0, 108.0, 96.0, 105.0]
    vgk_px = [100.0, 93.0, 105.0, 95.0, 106.0, 94.0, 107.0, 93.0, 105.0, 96.0]
    bm_px = [100.0, 104.0, 98.0, 103.0, 99.0, 105.0, 97.0, 104.0, 99.0, 103.0]

    sec_rows = [( "AAA", dt, px, px, "USD", "test") for dt, px in zip(months, aaa_px, strict=True)]
    # Sparse 2-row stub for VGK in security_prices + 2-row history for NEWIPO
    sec_rows.extend([("VGK", months[-2], vgk_px[-2], vgk_px[-2], "USD", "test"), ("VGK", months[-1], vgk_px[-1], vgk_px[-1], "USD", "test")])
    sec_rows.extend([("NEWIPO", months[-2], 95.0, 95.0, "USD", "test"), ("NEWIPO", months[-1], 100.0, 100.0, "USD", "test")])
    repo.upsert_security_prices_bulk(sec_rows)
    for dt, vp, bp in zip(months, vgk_px, bm_px, strict=True):
        repo.upsert_benchmark_price("VGK", dt, vp, "USD", "test")
        repo.upsert_benchmark_price("^GSPC", dt, bp, "USD", "test")

    res = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"])
    hr = res["xray"]["holdings_risk"]
    assert hr["available"] is True
    # Greedy weight-descending keeps AAA (45%) + VGK (45% via benchmark_prices fallback over 2-row stub) = 90%, excluding 2-month NEWIPO
    assert hr["coverage_pct"] == 90.0
    assert hr["covered_holdings_count"] == 2
    assert hr["observations"] == 9
    # Anti-correlated 50/50 holdings MUST exhibit strictly positive diversification benefit!
    assert hr["diversification_benefit_pct"] is not None and hr["diversification_benefit_pct"] > 5.0


def test_holdings_risk_inverted_jpy_fx_short_corr_overlap_and_rolling_primary_switch(tmp_path: Path) -> None:
    """Verify inverted USD->JPY FX conversion in holdings_risk, <3 overlap correlation=None, and rolling benchmark switch."""
    # 1. Flat local JPY holding with oscillating USD->JPY FX rate MUST produce positive USD volatility
    repo_fx = LedgerRepository(tmp_path / "jpy_fx.db")
    repo_fx.upsert_fx_rate("2026-10-31", "EUR", "USD", 1.10, "test")
    repo_fx.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_fx.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "JPY"})
    repo_fx.upsert_holding(
        {
            "account_id": "a1",
            "as_of_date": "2026-10-31",
            "ticker": "TOPIX",
            "normalized_ticker": "TOPIX",
            "name": "TOPIX ETF",
            "asset_category": "International Equity",
            "currency": "JPY",
            "quantity": 100.0,
            "market_price_local": 10000.0,
            "market_value_local": 1_000_000.0,
            "market_value_usd": 7000.0,
            "market_value_eur": 6363.64,
            "source": "manual",
        }
    )
    months = [f"2026-{m:02d}-28" for m in range(1, 11)]
    usd_to_jpy = [150.0, 140.0, 156.0, 138.0, 154.0, 136.0, 152.0, 139.0, 155.0, 142.0]
    sec_rows = [("TOPIX", dt, 10000.0, 10000.0, "JPY", "test") for dt in months]
    repo_fx.upsert_security_prices_bulk(sec_rows)
    for dt, rate in zip(months, usd_to_jpy, strict=True):
        repo_fx.upsert_fx_rate(dt, "USD", "JPY", rate, "test")
        repo_fx.upsert_benchmark_price("^GSPC", dt, 100.0 + (rate - 140.0), "USD", "test")

    res_fx = analyze_portfolio_performance(repo_fx, timeframe="1Y", benchmarks=["^GSPC"], currency="USD")
    hr_fx = res_fx["xray"]["holdings_risk"]
    assert hr_fx["available"] is True
    assert hr_fx["volatility_pct"] is not None and hr_fx["volatility_pct"] > 10.0

    # 2. Pairwise correlation matrix returns None when benchmark overlap has < 3 period returns
    repo_short = LedgerRepository(tmp_path / "short_corr.db")
    repo_short.upsert_fx_rate("2026-03-31", "EUR", "USD", 1.10, "test")
    for dt, val, sp, bnd in (
        ("2026-01-31", 10000.0, 100.0, 50.0),
        ("2026-02-28", 10500.0, 104.0, 50.5),
        ("2026-03-31", 10900.0, 108.0, 51.0),
    ):
        repo_short.upsert_net_worth_snapshot({"as_of_date": dt, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10})
        repo_short.upsert_benchmark_price("^GSPC", dt, sp, "USD", "test")
        repo_short.upsert_benchmark_price("AGG", dt, bnd, "USD", "test")
    res_short = analyze_portfolio_performance(repo_short, timeframe="ALL", benchmarks=["^GSPC", "AGG"])
    # Only 2 return intervals => pairwise correlation must be None (strict >= 3 periods required)
    assert res_short["correlation_matrix"]["Portfolio"]["^GSPC"] is None
    assert res_short["correlation_matrix"]["^GSPC"]["AGG"] is None

    # 3. Switching primary_benchmark updates rolling_benchmark AND actual rolling beta/alpha/R² values
    demo_repo = LedgerRepository(tmp_path / "demo_roll_switch.db")
    seed_demo_data(demo_repo, reference_date=date(2026, 11, 27))
    res_sp = analyze_portfolio_performance(demo_repo, timeframe="ALL", benchmarks=["^GSPC", "AGG"], primary_benchmark="^GSPC")
    res_agg = analyze_portfolio_performance(demo_repo, timeframe="ALL", benchmarks=["^GSPC", "AGG"], primary_benchmark="AGG")
    assert res_sp["rolling_benchmark"] == "^GSPC"
    assert res_agg["rolling_benchmark"] == "AGG"
    assert len(res_sp["rolling_series"]) >= 3 and len(res_agg["rolling_series"]) >= 3
    sp_betas = [pt["beta"] for pt in res_sp["rolling_series"]]
    agg_betas = [pt["beta"] for pt in res_agg["rolling_series"]]
    assert sp_betas != agg_betas


def test_analyst_loop2_regressions_zero_overlap_fx_precedence_distinct_months_wipeout_and_neg_zero(
    tmp_path: Path,
) -> None:
    """Verify Loop 2 regressions: zero-valid-overlap excess=None, direct>inverse FX, distinct-month fallback, wipeout drawdown, no -0.0."""
    import json
    import math
    from financial_planner.engines.analyst import _build_fx_lookup_maps

    # 1. Zero valid same-store returns across a +20% benchmark MUST produce excess_return_pct=None (never -20.0)
    repo_z = LedgerRepository(tmp_path / "zero_overlap.db")
    repo_z.upsert_fx_rate("2026-02-28", "EUR", "USD", 1.10, "test")
    repo_z.upsert_net_worth_snapshot(
        {
            "as_of_date": "2026-01-31",
            "fx_usd_per_eur": 1.10,
            "brokers_usd": 10000.0,
            "total_usd": 10000.0,
            "total_eur": 9090.91,
            "coverage_json": json.dumps({"broker_values_by_account_usd": {"acct_old": 10000.0}}),
        }
    )
    repo_z.upsert_net_worth_snapshot(
        {
            "as_of_date": "2026-02-28",
            "fx_usd_per_eur": 1.10,
            "brokers_usd": 15000.0,
            "total_usd": 15000.0,
            "total_eur": 13636.36,
            "coverage_json": json.dumps({"broker_values_by_account_usd": {"acct_new": 15000.0}}),
        }
    )
    repo_z.upsert_benchmark_price("^GSPC", "2026-01-31", 100.0, "USD", "test")
    repo_z.upsert_benchmark_price("^GSPC", "2026-02-28", 120.0, "USD", "test")
    res_z = analyze_portfolio_performance(repo_z, timeframe="ALL", benchmarks=["^GSPC"])
    assert res_z["metrics"]["twr_pct"] is None
    assert res_z["benchmarks"][0]["available"] is True
    assert res_z["benchmarks"][0]["total_return_pct"] == 20.0
    assert res_z["benchmarks"][0]["excess_return_pct"] is None

    # 2. _build_fx_lookup_maps gives direct (EUR, USD) precedence over inverse (USD, EUR) on same date & skips USD/USD
    repo_fx = LedgerRepository(tmp_path / "fx_prec.db")
    repo_fx.upsert_fx_rate("2026-01-31", "EUR", "USD", 1.20, "test")
    repo_fx.upsert_fx_rate("2026-01-31", "USD", "EUR", 0.90, "test")
    repo_fx.upsert_fx_rate("2026-01-31", "USD", "USD", 2.50, "test")
    s_map, latest_map = _build_fx_lookup_maps(repo_fx)
    assert s_map["EUR"] == (["2026-01-31"], [1.20])
    assert latest_map["EUR"] == 1.20
    assert latest_map["USD"] == 1.0

    # 3. _compute_holdings_risk distinct-month fallback: 10 daily rows inside 1 month in security_prices
    #    MUST fall back to 10 monthly rows in benchmark_prices, AND sparse BRK.B falls back to deep BRK-B
    repo_m = LedgerRepository(tmp_path / "distinct_months.db")
    repo_m.upsert_fx_rate("2026-10-31", "EUR", "USD", 1.10, "test")
    repo_m.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_m.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD"})
    for ticker, val, cost in (("VT", 50000.0, 50000.0001), ("BRK.B", 50000.0, 50000.0)):
        repo_m.upsert_holding(
            {
                "account_id": "a1",
                "as_of_date": "2026-10-31",
                "ticker": ticker,
                "normalized_ticker": ticker,
                "name": ticker,
                "asset_category": "US Equity",
                "currency": "USD",
                "quantity": 500.0,
                "cost_basis_local": cost,
                "market_price_local": 100.0,
                "market_value_local": val,
                "market_value_usd": val,
                "market_value_eur": val / 1.10,
                "source": "manual",
            }
        )
    # 10 daily rows for VT in a single month (2026-10-01..10) + 1 sparse row for BRK.B + 10 monthly rows for BRK-B
    months = [f"2026-{m:02d}-28" for m in range(1, 11)]
    sec_rows = [("VT", f"2026-10-{d:02d}", 100.0 + d * 0.1, 100.0 + d * 0.1, "USD", "test") for d in range(1, 11)]
    sec_rows.append(("BRK.B", "2026-10-28", 100.0, 100.0, "USD", "test"))
    brk_px = [100.0, 104.0, 99.0, 106.0, 103.0, 109.0, 105.0, 112.0, 108.0, 114.0]
    vt_px = [100.0, 103.0, 97.0, 104.0, 101.0, 107.0, 102.0, 110.0, 106.0, 113.0]
    sec_rows.extend([("BRK-B", dt, px, px, "USD", "test") for dt, px in zip(months, brk_px, strict=True)])
    repo_m.upsert_security_prices_bulk(sec_rows)
    for dt, vp in zip(months, vt_px, strict=True):
        repo_m.upsert_benchmark_price("VT", dt, vp, "USD", "test")
        repo_m.upsert_benchmark_price("^GSPC", dt, vp * 1.01, "USD", "test")
    # Early-return path (< 2 snapshots) with tiny negative risk_free_rate & tiny negative unrealized gain -> zero -0.0
    res_early = analyze_portfolio_performance(repo_m, timeframe="1Y", benchmarks=["^GSPC"], risk_free_rate=-0.00001)
    assert res_early["risk_free_rate_pct"] == 0.0 and not math.copysign(1.0, res_early["risk_free_rate_pct"]) < 0
    vt_row = next(h for h in res_early["xray"]["top_holdings"] if h["ticker"] == "VT")
    assert vt_row["unrealized_gain_usd"] == 0.0 and not math.copysign(1.0, vt_row["unrealized_gain_usd"]) < 0
    assert vt_row["unrealized_gain_pct"] == 0.0 and not math.copysign(1.0, vt_row["unrealized_gain_pct"]) < 0
    assert res_early["xray"]["holdings_risk"]["available"] is True
    assert res_early["xray"]["holdings_risk"]["coverage_pct"] == 100.0
    assert res_early["xray"]["holdings_risk"]["covered_holdings_count"] == 2

    # 4. Benchmark drawdown remains scale-invariant even if portfolio wiped out (port_wealth == 0) before benchmark overlap
    repo_w = LedgerRepository(tmp_path / "wipeout.db")
    repo_w.upsert_fx_rate("2026-04-30", "EUR", "USD", 1.10, "test")
    repo_w.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_w.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD"})
    repo_w.upsert_transaction(
        {
            "account_id": "a1",
            "booking_date": "2026-02-15",
            "tx_type": "deposit",
            "amount_local": 15000.0,
            "amount_usd": 15000.0,
            "amount_eur": 13636.36,
            "currency": "USD",
            "description": "Large deposit before wipeout",
            "source": "manual",
            "external_tx_id": "dep_wipeout_1",
        }
    )
    for dt, val in (("2026-01-31", 10000.0), ("2026-02-28", 100.0), ("2026-03-31", 100.0), ("2026-04-30", 100.0)):
        repo_w.upsert_net_worth_snapshot({"as_of_date": dt, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10})
    for dt, px in (("2026-02-28", 100.0), ("2026-03-31", 80.0), ("2026-04-30", 90.0)):
        repo_w.upsert_benchmark_price("^GSPC", dt, px, "USD", "test")
    res_w = analyze_portfolio_performance(repo_w, timeframe="ALL", benchmarks=["^GSPC"])
    assert res_w["growth_series"][1]["portfolio"] == 0.0
    assert res_w["benchmarks"][0]["max_drawdown_pct"] == -20.0

    # 5. Interior non-positive benchmark_prices row MUST be pre-filtered without skewing growth dates, zeroing drawdown, or breaking blends
    repo_bad = LedgerRepository(tmp_path / "interior_zero_bm.db")
    repo_bad.upsert_fx_rate("2025-04-30", "EUR", "USD", 1.10, "test")
    for dt, val in (("2025-01-31", 10000.0), ("2025-02-28", 10200.0), ("2025-03-31", 9800.0), ("2025-04-30", 10500.0)):
        repo_bad.upsert_net_worth_snapshot({"as_of_date": dt, "fx_usd_per_eur": 1.10, "brokers_usd": val, "total_usd": val, "total_eur": val / 1.10})
    for dt, sp_px, agg_px in (
        ("2025-01-31", 100.0, 100.0),
        ("2025-02-28", 0.0, 101.0),
        ("2025-03-31", 80.0, 102.0),
        ("2025-04-30", 90.0, 103.0),
    ):
        repo_bad.upsert_benchmark_price("^GSPC", dt, sp_px, "USD", "test")
        repo_bad.upsert_benchmark_price("AGG", dt, agg_px, "USD", "test")
    res_bad = analyze_portfolio_performance(
        repo_bad,
        timeframe="ALL",
        benchmarks=["^GSPC", "60/40"],
        custom_benchmark={"^GSPC": 0.5, "AGG": 0.5},
    )
    bm_map = {b["symbol"]: b for b in res_bad["benchmarks"]}
    assert bm_map["^GSPC"]["available"] is True
    assert bm_map["^GSPC"]["max_drawdown_pct"] == -20.0
    assert bm_map["60/40"]["available"] is True
    assert bm_map["CUSTOM"]["available"] is True
    # Every date carries a non-skewed benchmark value and drawdown overlay
    assert [row["^GSPC"] for row in res_bad["growth_series"]] == [10000.0, 10000.0, 8000.0, 9000.0]
    assert [row["^GSPC"] for row in res_bad["underwater_series"]] == [0.0, 0.0, -20.0, -10.0]


def _seed_daily_portfolio_tracking_monthly_benchmark(repo: LedgerRepository, *, start: date, end: date) -> None:
    """Weekday snapshots tracking ^GSPC (monthly bars stamped on the 1st) plus an independent AGG monthly series."""
    import random
    from datetime import timedelta

    rng = random.Random(7)  # noqa: S311
    agg_rng = random.Random(19)  # noqa: S311
    repo.upsert_fx_rate(end.isoformat(), "EUR", "USD", 1.10, "test")
    level = 100_000.0
    agg_level = 100.0
    sp_month_close: dict[str, float] = {}
    agg_month_close: dict[str, float] = {}
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            level = round(level * (1.0 + rng.gauss(0.0005, 0.01)), 2)
            agg_level = round(agg_level * (1.0 + agg_rng.gauss(0.0001, 0.0025)), 4)
            dt_s = cursor.isoformat()
            repo.upsert_net_worth_snapshot(
                {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": level, "total_usd": level, "total_eur": level / 1.10}
            )
            sp_month_close[f"{dt_s[:7]}-01"] = level
            agg_month_close[f"{dt_s[:7]}-01"] = agg_level
        cursor += timedelta(days=1)
    for bar_dt, close in sp_month_close.items():
        repo.upsert_benchmark_price("^GSPC", bar_dt, close, "USD", "yfinance")
    for bar_dt, close in agg_month_close.items():
        repo.upsert_benchmark_price("AGG", bar_dt, close, "USD", "yfinance")


BENCHMARK_STAT_KEYS = (
    "volatility_pct", "sharpe_ratio", "beta", "alpha_ann_pct", "alpha_t_stat", "correlation", "r_squared_pct",
    "tracking_error_pct", "information_ratio", "treynor_ratio", "up_capture_pct", "down_capture_pct",
    "capture_ratio", "batting_average_pct",
)


def test_monthly_benchmark_bars_never_drive_daily_benchmark_stats(tmp_path: Path) -> None:
    """Short daily windows withhold regression stats when the benchmark only has monthly bars (carry-forward zeros)."""
    repo = LedgerRepository(tmp_path / "coarse_short.db")
    _seed_daily_portfolio_tracking_monthly_benchmark(repo, start=date(2026, 3, 2), end=date(2026, 5, 29))

    res = analyze_portfolio_performance(repo, timeframe="ALL", benchmarks=["^GSPC", "AGG"])
    assert res["stats_frequency"] == "daily"
    bm = res["benchmarks"][0]
    assert bm["available"] is True and bm["total_return_pct"] is not None
    for key in BENCHMARK_STAT_KEYS:
        assert bm[key] is None, key
    assert bm["observations"] == 0 and bm["low_r_squared"] is False
    assert "less often" in bm["note"]
    assert sum("less often" in w for w in res["warnings"]) == 1  # one combined note, not one per benchmark
    assert res["correlation_matrix"]["Portfolio"]["^GSPC"] is None
    assert res["correlation_matrix"]["^GSPC"]["AGG"] is None
    # The portfolio's own statistics do not depend on the benchmark cadence
    assert res["metrics"]["volatility_pct"] is not None


def test_monthly_benchmark_bars_use_month_end_stats_on_long_daily_ledgers(tmp_path: Path) -> None:
    """A >= 6-month daily ledger is compared with a monthly benchmark on month-end returns, including blends."""
    repo = LedgerRepository(tmp_path / "coarse_long.db")
    _seed_daily_portfolio_tracking_monthly_benchmark(repo, start=date(2025, 6, 2), end=date(2026, 5, 29))

    res = analyze_portfolio_performance(
        repo, timeframe="ALL", benchmarks=["^GSPC", "60/40"], custom_benchmark={"^GSPC": 0.5, "AGG": 0.5}
    )
    assert res["stats_frequency"] == "daily" and res["resampled_for_stats"] is False
    bm_by_sym = {b["symbol"]: b for b in res["benchmarks"]}
    for bm in res["benchmarks"]:
        assert bm["observations"] == 11, bm["symbol"]
        assert "month-end" in bm["note"]
    assert bm_by_sym["^GSPC"]["beta"] == pytest.approx(1.0, abs=0.01)
    assert bm_by_sym["^GSPC"]["r_squared_pct"] == pytest.approx(100.0, abs=0.1)
    assert bm_by_sym["^GSPC"]["tracking_error_pct"] == pytest.approx(0.0, abs=0.05)
    # Distinct AGG component means 60/40 and 50/50 CUSTOM have distinct betas & non-zero tracking error
    assert bm_by_sym["60/40"]["beta"] is not None and bm_by_sym["60/40"]["beta"] > 1.2
    assert bm_by_sym["CUSTOM"]["beta"] is not None and bm_by_sym["CUSTOM"]["beta"] > bm_by_sym["60/40"]["beta"]
    assert res["correlation_matrix"]["Portfolio"]["^GSPC"] == pytest.approx(1.0, abs=0.001)
    assert res["correlation_matrix"]["^GSPC"]["Portfolio"] == res["correlation_matrix"]["Portfolio"]["^GSPC"]
    # Daily rolling windows keep portfolio-only metrics but never regress against carried-forward monthly bars
    assert res["rolling_series"]
    assert all(pt["volatility_pct"] is not None and pt["beta"] is None for pt in res["rolling_series"])


def test_daily_benchmark_bars_keep_daily_stats(tmp_path: Path) -> None:
    """Weekday benchmark bars stay on the daily cadence even when snapshots also exist on weekends."""
    from datetime import timedelta

    repo = LedgerRepository(tmp_path / "fine.db")
    repo.upsert_fx_rate("2026-05-31", "EUR", "USD", 1.10, "test")
    level = 1000.0
    for i in range(60):
        dt = date(2026, 4, 2) + timedelta(days=i)
        if dt.weekday() < 5:
            level = round(level * (1.01 if i % 3 else 0.985), 4)
            repo.upsert_benchmark_price("^GSPC", dt.isoformat(), level, "USD", "test")
        repo.upsert_net_worth_snapshot(
            {"as_of_date": dt.isoformat(), "fx_usd_per_eur": 1.10, "brokers_usd": level, "total_usd": level, "total_eur": level / 1.10}
        )
    bm = analyze_portfolio_performance(repo, timeframe="ALL", benchmarks=["^GSPC"])["benchmarks"][0]
    assert bm["observations"] >= 59
    assert bm["beta"] == pytest.approx(1.0, abs=0.01)
    assert bm["note"] is None


@pytest.mark.parametrize(
    ("dates", "expected_partial"),
    [
        # Stale prior-year anchor (Jun 30): 2024 has only 1 snapshot so it is skipped rather than chaining 18 months
        (["2023-01-02", "2023-06-30", "2024-12-31", "2025-06-30"], {2023: True, 2025: False}),
        # Complete years chained from year-end observations
        (["2022-12-31", "2023-12-31", "2024-12-31", "2025-06-30"], {2023: False, 2024: False, 2025: False}),
        # Month-start snapshots (Dec 1) stay full years
        (["2022-12-01", "2023-12-01", "2024-12-01", "2025-06-01"], {2023: False, 2024: False, 2025: False}),
        # A completed year whose data stops on Nov 30 is partial; single-snapshot 2024 does not chain from Nov 30
        (["2022-12-31", "2023-11-30", "2024-12-31"], {2023: True}),
        # A stale prior-year value is skipped when the year has its own early-January observation
        (["2023-01-02", "2023-06-30", "2024-01-02", "2024-12-31"], {2023: True, 2024: False}),
    ],
)
def test_calendar_returns_flag_rows_not_covering_one_year(dates: list[str], expected_partial: dict[int, bool]) -> None:
    """`is_partial` is set whenever a row's first or last observation is not near its calendar-year boundary."""
    from financial_planner.engines.analyst import _build_calendar_and_monthly_returns

    wealth = [100.0 + 10.0 * i for i in range(len(dates))]
    rows, _ = _build_calendar_and_monthly_returns(
        dates, wealth, [0.1] * (len(dates) - 1), {}, stats_frequency="irregular"
    )
    assert {r["year"]: r["is_partial"] for r in rows} == expected_partial
    assert all(not (r["is_partial"] and r["is_ytd"]) for r in rows)


def test_calendar_returns_never_chain_stale_prior_year_into_multi_snapshot_year() -> None:
    """When prior year ended mid-year (Jun 30), a multi-snapshot next year anchors on its own first observation."""
    from financial_planner.engines.analyst import _build_calendar_and_monthly_returns

    dates = ["2023-06-30", "2024-06-30", "2024-12-31"]
    wealth = [100.0, 120.0, 150.0]
    rows, _ = _build_calendar_and_monthly_returns(
        dates, wealth, [0.2, 0.25], {}, stats_frequency="irregular"
    )
    assert len(rows) == 1
    assert rows[0]["year"] == 2024
    # Must be 2024 Jun->Dec (+25.0%), never 18-month 2023-Jun->2024-Dec (+50.0%)
    assert rows[0]["portfolio_pct"] == pytest.approx(25.0, abs=0.01)
    assert rows[0]["is_partial"] is True
    assert rows[0]["is_ytd"] is False


def test_primary_benchmark_is_added_to_benchmarks_and_warns_when_unavailable(tmp_path: Path) -> None:
    """`primary_benchmark` alone selects that benchmark; an unavailable one falls back with a warning, never silently."""
    repo = LedgerRepository(tmp_path / "primary.db")
    seed_demo_data(repo, reference_date=date(2026, 11, 27))

    res = analyze_portfolio_performance(repo, timeframe="ALL", primary_benchmark="VT")
    assert [b["symbol"] for b in res["benchmarks"]] == ["^GSPC", "^NDX", "VT"]
    assert res["primary_benchmark"] == "VT" and res["rolling_benchmark"] == "VT"
    assert res["xray"]["holdings_risk"]["benchmark_symbol"] == "VT"
    assert not any("primary benchmark" in w.lower() for w in res["warnings"])

    for missing in ("NOPE", "CUSTOM"):
        fallback = analyze_portfolio_performance(repo, timeframe="ALL", primary_benchmark=missing)
        assert fallback["primary_benchmark"] == "^GSPC"
        assert any(f"'{missing}'" in w and "S&P 500" in w for w in fallback["warnings"]), missing


@pytest.mark.parametrize("stale_side", ["security", "benchmark"])
def test_holdings_risk_ignores_latest_yahoo_month_with_unknown_cutoff(tmp_path: Path, stale_side: str) -> None:
    """The newest cached Yahoo bar of either series may hold a stale mid-month price, so it never enters the regression."""
    repo = LedgerRepository(tmp_path / "stale_month.db")
    repo.upsert_fx_rate("2026-12-24", "EUR", "USD", 1.10, "test")
    repo.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD"})
    repo.upsert_holding(
        {
            "account_id": "a1", "as_of_date": "2026-12-24", "ticker": "TRACK", "normalized_ticker": "TRACK",
            "name": "Index Tracker", "asset_category": "US Equity", "currency": "USD", "quantity": 10.0,
            "market_price_local": 100.0, "market_value_local": 1000.0, "market_value_usd": 1000.0,
            "market_value_eur": 909.09, "source": "manual",
        }
    )
    closes = [100.0]  # January; ten returns reach November
    for ret in (0.02, -0.03, 0.04, -0.01, 0.03, -0.02, 0.01, 0.03, -0.02, 0.02):
        closes.append(closes[-1] * (1.0 + ret))
    for month, close in enumerate(closes, start=1):
        repo.upsert_security_prices_bulk([("TRACK", f"2026-{month:02d}-01", close, close, "USD", "yfinance")])
        repo.upsert_benchmark_price("^GSPC", f"2026-{month:02d}-01", close, "USD", "yfinance")
    # Both newest December bars carry whatever price was current when that side was last fetched
    repo.upsert_security_prices_bulk([("TRACK", "2026-12-01", closes[-1] * 1.005, closes[-1] * 1.005, "USD", "yfinance")])
    if stale_side == "security":
        repo.upsert_benchmark_price("^GSPC", "2026-12-01", closes[-1] * 0.92, "USD", "yfinance")
    else:
        # The benchmark was last refreshed in mid-November, so its November bar never reached the month's close
        repo.upsert_benchmark_price("^GSPC", "2026-11-01", closes[-1] * 0.92, "USD", "yfinance")

    xray = analyze_portfolio_performance(repo, timeframe="1Y", benchmarks=["^GSPC"])["xray"]
    risk = xray["holdings_risk"]
    assert risk["available"] is True
    assert risk["lookback_end"] == "2026-11-01" and risk["observations"] == 10
    assert risk["beta"] == 1.0 and risk["r_squared_pct"] == 100.0
    assert xray["top_holdings"][0]["trailing_beta"] == 1.0


def test_holdings_risk_note_recommends_only_the_rebuild_that_caches_security_prices(tmp_path: Path) -> None:
    """A GLOBAL market sync never writes `security_prices`, so the note must not recommend it."""
    repo = LedgerRepository(tmp_path / "note.db")
    note = analyze_portfolio_performance(repo, timeframe="1Y")["xray"]["holdings_risk"]["note"]
    assert "Rebuild History" in note
    assert "GLOBAL" not in note


def test_pr170_deep_review_backend_regressions(tmp_path: Path) -> None:
    """Regression suite for PR #170 deep-review findings: cap/casing, Yahoo 1mo lookahead, bursty/quarterly cadence, gaps & holdings risk."""
    from datetime import timedelta
    from financial_planner.constants import MAX_ANALYST_BENCHMARKS
    from financial_planner.engines.analyst import _benchmark_effective_ppy

    # 1. 12 benchmarks + 13th primary_benchmark (+ custom_benchmark) respects MAX_ANALYST_BENCHMARKS (12 non-CUSTOM)
    repo_cap = LedgerRepository(tmp_path / "cap.db")
    seed_demo_data(repo_cap, reference_date=date(2026, 11, 27))
    twelve = ["^GSPC", "^NDX", "VGK", "AGG", "60/40", "S1", "S2", "S3", "S4", "S5", "S6", "S7"]
    res_cap = analyze_portfolio_performance(
        repo_cap,
        timeframe="ALL",
        benchmarks=twelve,
        primary_benchmark="vt",  # lowercase canonicalizes to VT
        custom_benchmark={"^GSPC": 0.6, "AGG": 0.4},
    )
    non_custom = [b["symbol"] for b in res_cap["benchmarks"] if b["symbol"] != "CUSTOM"]
    assert len(non_custom) == MAX_ANALYST_BENCHMARKS
    assert "VT" in non_custom
    assert res_cap["primary_benchmark"] == "VT"
    assert any(b["symbol"] == "CUSTOM" for b in res_cap["benchmarks"])
    assert not any("primary benchmark" in w.lower() for w in res_cap["warnings"])

    # Lowercase "custom" selects CUSTOM cleanly
    res_lc_custom = analyze_portfolio_performance(
        repo_cap,
        timeframe="ALL",
        benchmarks=["^GSPC"],
        primary_benchmark="custom",
        custom_benchmark={"^GSPC": 0.5, "AGG": 0.5},
    )
    assert res_lc_custom["primary_benchmark"] == "CUSTOM"
    assert not any("primary benchmark" in w.lower() for w in res_lc_custom["warnings"])

    # < 2 snapshots early-return with unavailable primary_benchmark warns and falls back to cached benchmark
    repo_early = LedgerRepository(tmp_path / "early_primary.db")
    repo_early.upsert_fx_rate("2026-05-01", "EUR", "USD", 1.10, "test")
    repo_early.upsert_benchmark_price("^GSPC", "2026-04-01", 100.0, "USD", "test")
    repo_early.upsert_benchmark_price("^GSPC", "2026-05-01", 105.0, "USD", "test")
    res_early = analyze_portfolio_performance(
        repo_early, timeframe="1Y", benchmarks=["^GSPC"], primary_benchmark="NOPE"
    )
    assert res_early["primary_benchmark"] == "^GSPC"
    assert any("'NOPE'" in w and "S&P 500" in w for w in res_early["warnings"])
    # And when primary_benchmark=None and req_benchmarks[0] is unavailable, early return also falls back silently
    res_early_auto = analyze_portfolio_performance(
        repo_early, timeframe="1Y", benchmarks=["NOPE", "^GSPC"], primary_benchmark=None
    )
    assert res_early_auto["primary_benchmark"] == "^GSPC"
    assert res_early_auto["xray"]["holdings_risk"]["benchmark_symbol"] == "^GSPC"
    assert not any("primary benchmark" in w.lower() for w in res_early_auto["warnings"])

    # Direct tool_args canonicalization + duplicate-key rejection + engine negative-weight rejection
    from financial_planner.tool_args import (
        parse_analyst_benchmarks,
        parse_analyst_custom_benchmark,
        parse_analyst_primary_benchmark,
    )

    assert parse_analyst_benchmarks(["vt", " ^gspc ", "VT"]) == ["VT", "^GSPC"]
    assert parse_analyst_primary_benchmark("vt") == "VT"
    assert parse_analyst_custom_benchmark({"vt": 0.6, "agg": 0.4}) == {"VT": 0.6, "AGG": 0.4}
    with pytest.raises(ValueError, match="Duplicate custom_benchmark"):
        parse_analyst_custom_benchmark({"^gspc": 0.4, "^GSPC": 0.6})
    res_neg_dup = analyze_portfolio_performance(
        repo_cap, timeframe="1Y", benchmarks=["^GSPC"], custom_benchmark={"^GSPC": 1.0, "^gspc": -0.5}
    )
    assert next(b for b in res_neg_dup["benchmarks"] if b["symbol"] == "CUSTOM")["available"] is False

    # 2. Yahoo 1mo day-01 bar normalization eliminates mid-month lookahead in total/excess return
    repo_la = LedgerRepository(tmp_path / "lookahead.db")
    _seed_daily_portfolio_tracking_monthly_benchmark(repo_la, start=date(2026, 3, 2), end=date(2026, 5, 29))
    res_la = analyze_portfolio_performance(repo_la, timeframe="ALL", benchmarks=["^GSPC"])
    bm_la = res_la["benchmarks"][0]
    assert bm_la["available"] is True
    # Benchmark starts at March month-end (2026-03-31) rather than Mar 1 lookahead
    assert bm_la["excess_return_pct"] is not None
    assert abs(bm_la["excess_return_pct"]) < 1.0

    # 3. Mixed-cadence blend (^GSPC daily + AGG monthly) is flagged slow and aligned on month-end returns
    repo_mix = LedgerRepository(tmp_path / "mixed_blend.db")
    repo_mix.upsert_fx_rate("2026-05-29", "EUR", "USD", 1.10, "test")
    lvl = 1000.0
    cursor = date(2025, 6, 2)
    while cursor <= date(2026, 5, 29):
        if cursor.weekday() < 5:
            lvl = round(lvl * (1.003 if cursor.day % 2 else 0.998), 4)
            dt_s = cursor.isoformat()
            repo_mix.upsert_net_worth_snapshot(
                {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": lvl, "total_usd": lvl, "total_eur": lvl / 1.10}
            )
            repo_mix.upsert_benchmark_price("^GSPC", dt_s, lvl, "USD", "test")
        cursor += timedelta(days=1)
    for m_idx in range(12):
        yr = 2025 + (6 + m_idx - 1) // 12
        mo = ((6 + m_idx - 1) % 12) + 1
        repo_mix.upsert_benchmark_price("AGG", f"{yr:04d}-{mo:02d}-01", 100.0 + m_idx * 0.5, "USD", "yfinance")
    res_mix = analyze_portfolio_performance(repo_mix, timeframe="ALL", benchmarks=["^GSPC", "60/40"])
    bm_mix = {b["symbol"]: b for b in res_mix["benchmarks"]}
    assert bm_mix["^GSPC"]["note"] is None and bm_mix["^GSPC"]["observations"] > 200
    assert bm_mix["60/40"]["note"] is not None and "month-end" in bm_mix["60/40"]["note"]
    assert bm_mix["60/40"]["observations"] == 11

    # 4. _benchmark_effective_ppy: ignores 0.0 filler bars, catches bursty/trailing-stale daily bars, allows late-starting monthly
    repo_zero = LedgerRepository(tmp_path / "zero_filler.db")
    for m_idx in range(1, 13):
        repo_zero.upsert_benchmark_price("^GSPC", f"2026-{m_idx:02d}-01", 100.0 + m_idx, "USD", "yfinance")
    for d in range(2, 22):
        repo_zero.upsert_benchmark_price("^GSPC", f"2026-01-{d:02d}", 0.0, "USD", "test")
    # Without filtering adj_close<=0, 20 Jan daily rows would inflate median spacing to 252.0!
    assert _benchmark_effective_ppy(repo_zero, "^GSPC", None, start="2026-01-02", end="2026-12-31") == 12.0

    repo_bursty = LedgerRepository(tmp_path / "bursty.db")
    for d in range(2, 29):
        dt = date(2026, 1, d)
        if dt.weekday() < 5:
            repo_bursty.upsert_benchmark_price("^GSPC", dt.isoformat(), 100.0 + d * 0.1, "USD", "test")
    repo_bursty.upsert_benchmark_price("^GSPC", "2026-12-31", 110.0, "USD", "test")
    assert _benchmark_effective_ppy(repo_bursty, "^GSPC", None, start="2026-01-02", end="2026-12-31") < 12.0

    # Trailing-stale daily bars (Jan..Mar only, dead through Dec) are flagged slow
    repo_stale = LedgerRepository(tmp_path / "trailing_stale.db")
    cur_s = date(2025, 1, 2)
    while cur_s <= date(2025, 3, 31):
        if cur_s.weekday() < 5:
            repo_stale.upsert_benchmark_price("^GSPC", cur_s.isoformat(), 100.0, "USD", "test")
        cur_s += timedelta(days=1)
    assert _benchmark_effective_ppy(repo_stale, "^GSPC", None, start="2025-01-02", end="2025-12-31") < 12.0

    # Late-starting valid 12-month monthly benchmark on a 3Y window stays 12.0 (no pre-inception penalty)
    repo_late = LedgerRepository(tmp_path / "late_monthly.db")
    for m_idx in range(1, 13):
        repo_late.upsert_benchmark_price("^GSPC", f"2025-{m_idx:02d}-01", 100.0 + m_idx, "USD", "yfinance")
    assert _benchmark_effective_ppy(repo_late, "^GSPC", None, start="2023-01-02", end="2025-12-31") == 12.0

    # Mixed yfinance day-01 monthly bars + trailing daily bars + Good Friday 2024-03-29 -> 2024-03-28
    from financial_planner.engines.analyst import _last_weekday_of_month, _normalize_yfinance_monthly_bar_dates

    assert _last_weekday_of_month("2024-03") == "2024-03-28"
    assert _last_weekday_of_month("2021-05") == "2021-05-28"
    norm_dates, norm_prices = _normalize_yfinance_monthly_bar_dates(
        [
            {"as_of_date": "2025-01-01", "adj_close": 100.0, "source": "yfinance"},
            {"as_of_date": "2025-02-01", "adj_close": 102.0, "source": "yfinance"},
            {"as_of_date": "2025-03-01", "adj_close": 105.0, "source": "yfinance"},
            {"as_of_date": "2025-04-01", "adj_close": 107.0, "source": "yfinance"},
            # Trailing daily bars in May MUST NOT disable normalization of the earlier monthly segment!
            *[
                {"as_of_date": f"2025-05-{d:02d}", "adj_close": 108.0 + d * 0.1, "source": "yfinance"}
                for d in range(1, 16)
            ],
        ]
    )
    assert norm_dates == sorted(norm_dates)
    assert norm_dates[:4] == ["2025-01-31", "2025-02-28", "2025-03-31", "2025-04-30"]
    assert norm_dates[4] == "2025-05-01"

    # 5. Quarterly benchmark on 2Y daily ledger omits regression stats & corr_matrix (never coerced to P=12)
    repo_q = LedgerRepository(tmp_path / "quarterly_bm.db")
    repo_q.upsert_fx_rate("2026-05-29", "EUR", "USD", 1.10, "test")
    lvl = 1000.0
    cursor = date(2024, 6, 3)
    while cursor <= date(2026, 5, 29):
        if cursor.weekday() < 5:
            lvl = round(lvl * (1.002 if cursor.day % 2 else 0.9985), 4)
            dt_s = cursor.isoformat()
            repo_q.upsert_net_worth_snapshot(
                {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": lvl, "total_usd": lvl, "total_eur": lvl / 1.10}
            )
        cursor += timedelta(days=1)
    for q_dt, q_px in (
        ("2024-06-28", 100.0), ("2024-09-30", 105.0), ("2024-12-31", 108.0),
        ("2025-03-31", 104.0), ("2025-06-30", 112.0), ("2025-09-30", 116.0),
        ("2025-12-31", 120.0), ("2026-03-31", 124.0),
    ):
        repo_q.upsert_benchmark_price("^GSPC", q_dt, q_px, "USD", "test")
    res_q = analyze_portfolio_performance(repo_q, timeframe="ALL", benchmarks=["^GSPC"])
    assert res_q["benchmarks"][0]["observations"] == 0
    assert res_q["benchmarks"][0]["beta"] is None
    assert res_q["correlation_matrix"]["Portfolio"]["^GSPC"] is None
    assert not any("6 months or longer" in w for w in res_q["warnings"])

    # 6. >= 180d daily ledger with 3 months across a 5-month gap (Jan, Jul, Aug) skips Jan->Jul jump,
    #    keeping only 1 consecutive return (Jul->Aug), so observations == 0 and no misleading 6-month hint
    repo_gap = LedgerRepository(tmp_path / "five_month_gap.db")
    repo_gap.upsert_fx_rate("2026-08-31", "EUR", "USD", 1.10, "test")
    for block_start, block_end, start_v in (
        (date(2026, 1, 2), date(2026, 1, 30), 10_000.0),
        (date(2026, 7, 1), date(2026, 8, 31), 20_000.0),
    ):
        cur = block_start
        v = start_v
        while cur <= block_end:
            if cur.weekday() < 5:
                v = round(v * 1.001, 2)
                repo_gap.upsert_net_worth_snapshot(
                    {"as_of_date": cur.isoformat(), "fx_usd_per_eur": 1.10, "brokers_usd": v, "total_usd": v, "total_eur": v / 1.10}
                )
            cur += timedelta(days=1)
    for m_idx in range(1, 9):
        repo_gap.upsert_benchmark_price("^GSPC", f"2026-{m_idx:02d}-01", 100.0 + m_idx * 2.0, "USD", "yfinance")
    res_gap = analyze_portfolio_performance(repo_gap, timeframe="ALL", benchmarks=["^GSPC"])
    assert res_gap["benchmarks"][0]["observations"] == 0
    assert not any("6 months or longer" in w for w in res_gap["warnings"])

    # Resampled mixed-cadence monthly gap: Jan->Jul +100% benchmark jump MUST NOT leak into benchmark volatility
    repo_mgap = LedgerRepository(tmp_path / "resampled_monthly_gap.db")
    repo_mgap.upsert_fx_rate("2026-09-30", "EUR", "USD", 1.10, "test")
    for d in (2, 5, 8, 12, 16, 20, 26, 30):
        repo_mgap.upsert_net_worth_snapshot(
            {"as_of_date": f"2026-01-{d:02d}", "fx_usd_per_eur": 1.10, "brokers_usd": 10_000.0 + d * 10, "total_usd": 10_000.0 + d * 10, "total_eur": (10_000.0 + d * 10) / 1.10}
        )
    for dt_s, v in (("2026-07-31", 12_000.0), ("2026-08-31", 12_120.0), ("2026-09-30", 12_241.2)):
        repo_mgap.upsert_net_worth_snapshot(
            {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": v, "total_usd": v, "total_eur": v / 1.10}
        )
    for dt_s, px in (
        ("2026-01-30", 100.0),
        ("2026-02-27", 115.0),
        ("2026-03-31", 130.0),
        ("2026-04-30", 150.0),
        ("2026-05-29", 170.0),
        ("2026-06-30", 185.0),
        ("2026-07-31", 200.0),
        ("2026-08-31", 202.0),
        ("2026-09-30", 204.02),
    ):
        repo_mgap.upsert_benchmark_price("^GSPC", dt_s, px, "USD", "test")
    res_mgap = analyze_portfolio_performance(repo_mgap, timeframe="ALL", benchmarks=["^GSPC"])
    assert res_mgap["resampled_for_stats"] is True and res_mgap["stats_frequency"] == "monthly"
    # Jul->Aug and Aug->Sep are both +1.0% -> benchmark vol must be ~0%, NEVER ~198% from the Jan->Jul +100% jump!
    assert res_mgap["benchmarks"][0]["volatility_pct"] == pytest.approx(0.0, abs=0.05)

    # 7. _compute_holdings_risk: mixed-case ticker rows + frozen pre-lookback 60/40 blend component + hr_note
    repo_hr = LedgerRepository(tmp_path / "hr_edge.db")
    repo_hr.upsert_fx_rate("2026-12-24", "EUR", "USD", 1.10, "test")
    repo_hr.upsert_institution({"id": "b1", "name": "Broker", "connector_type": "manual", "country_group": "US"})
    repo_hr.upsert_account({"id": "a1", "institution_id": "b1", "name": "Tax", "account_type": "taxable", "currency": "USD"})
    repo_hr.upsert_holding(
        {
            "account_id": "a1", "as_of_date": "2026-12-24", "ticker": "AAA", "normalized_ticker": "AAA",
            "name": "Alpha", "asset_category": "US Equity", "currency": "USD", "quantity": 10.0,
            "market_price_local": 100.0, "market_value_local": 1000.0, "market_value_usd": 1000.0,
            "market_value_eur": 909.09, "source": "manual",
        }
    )
    closes = [100.0]
    for ret in (0.02, -0.03, 0.04, -0.01, 0.03, -0.02, 0.01, 0.03, -0.02, 0.02):
        closes.append(closes[-1] * (1.0 + ret))
    for month, close in enumerate(closes, start=1):
        # Mix "AAA" and "aaa" casing so SQLite's ORDER BY symbol, as_of_date puts "aaa" after "AAA"
        sym = "aaa" if month == 5 else "AAA"
        repo_hr.upsert_security_prices_bulk([(sym, f"2026-{month:02d}-01", close, close, "USD", "yfinance")])
        repo_hr.upsert_benchmark_price("^GSPC", f"2026-{month:02d}-01", close, "USD", "yfinance")
    # Newest December bar on AAA (unsettled) + benchmark stops in Nov (unsettled) -> benchmark drops Nov too
    repo_hr.upsert_security_prices_bulk([("AAA", "2026-12-01", closes[-1] * 1.50, closes[-1] * 1.50, "USD", "yfinance")])
    res_hr = analyze_portfolio_performance(repo_hr, timeframe="1Y", benchmarks=["^GSPC"])
    hr = res_hr["xray"]["holdings_risk"]
    assert hr["available"] is True
    assert hr["observations"] == 10  # Jan..Nov (10 returns) -> dropped Dec from AAA
    assert hr["beta"] == 1.0
    assert hr["note"] is not None and "9 of 10" in hr["note"]

    # Frozen pre-lookback yfinance AGG component in 60/40: AGG only has 2025-12-01 (before lookback_start),
    # so full-history bench_unsettled marks 2025-12 unsettled -> settled overlap is 0 (< 6) -> beta=None with clear note
    repo_hr.upsert_benchmark_price("AGG", "2025-11-01", 100.0, "USD", "yfinance")
    repo_hr.upsert_benchmark_price("AGG", "2025-12-01", 101.0, "USD", "yfinance")
    res_hr_blend = analyze_portfolio_performance(repo_hr, timeframe="1Y", benchmarks=["60/40"], primary_benchmark="60/40")
    hr_blend = res_hr_blend["xray"]["holdings_risk"]
    assert hr_blend["available"] is True
    assert hr_blend["beta"] is None
    assert hr_blend["note"] is not None and "Holdings beta unavailable" in hr_blend["note"]

    # 8. _benchmark_last_settled_date omits trailing mid-month carried-forward 0.0% return on monthly ledgers
    repo_mid = LedgerRepository(tmp_path / "mid_month_end.db")
    repo_mid.upsert_fx_rate("2026-05-20", "EUR", "USD", 1.10, "test")
    for dt_s, v in (
        ("2026-01-30", 10_000.0),
        ("2026-02-27", 10_200.0),
        ("2026-03-31", 10_500.0),
        ("2026-04-30", 10_800.0),
        ("2026-05-20", 11_500.0),  # mid-month live snapshot before May yfinance bar settles (2026-05-29)
    ):
        repo_mid.upsert_net_worth_snapshot(
            {"as_of_date": dt_s, "fx_usd_per_eur": 1.10, "brokers_usd": v, "total_usd": v, "total_eur": v / 1.10}
        )
    for dt_s, px in (
        ("2026-01-01", 100.0),
        ("2026-02-01", 102.0),
        ("2026-03-01", 105.0),
        ("2026-04-01", 108.0),
        ("2026-05-01", 115.0),
    ):
        repo_mid.upsert_benchmark_price("^GSPC", dt_s, px, "USD", "yfinance")
    res_mid = analyze_portfolio_performance(repo_mid, timeframe="ALL", benchmarks=["^GSPC"])
    # Only Jan->Feb, Feb->Mar, Mar->Apr (3 settled observations) enter regression; May's 0.0% carry-forward is excluded!
    assert res_mid["benchmarks"][0]["observations"] == 3
    assert res_mid["benchmarks"][0]["beta"] == pytest.approx(1.0, abs=0.01)

