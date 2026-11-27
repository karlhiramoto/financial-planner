"""Golden mathematical vector & integration tests for Portfolio Analyst & Benchmarks."""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest

from financial_planner.db.repository import LedgerRepository
from financial_planner.demo_seed import seed_demo_data
from financial_planner.engines.analyst import (
    analyze_portfolio_performance,
    compute_alpha_beta,
    compute_cagr,
    compute_drawdown_series,
    compute_sharpe,
    compute_sortino,
    compute_twr,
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


def test_analyze_portfolio_performance_on_demo_ledger_and_blends(tmp_path: Path) -> None:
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


def test_partial_overlap_benchmark_alignment_and_invalid_timeframe(tmp_path: Path) -> None:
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


def test_analyst_edge_cases_negative_custom_weights_and_partial_cost_basis(tmp_path: Path) -> None:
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

