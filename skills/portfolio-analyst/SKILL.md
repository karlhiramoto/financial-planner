---
name: portfolio-analyst
description: Run deterministic portfolio performance analysis (TWR, XIRR, CAGR, Timing Gap, Volatility, Sharpe, Sortino, Calmar, Ulcer Index/UPI, Omega, Max Drawdown, Period Return Distribution & VaR/CVaR, FX Return Attribution, Alpha/Beta/R²/Alpha t-stat, Tracking Error, Information Ratio, Treynor, Up/Down Capture, Batting Average, Rolling & Calendar Tear Sheet, Correlation Matrix vs. S&P 500, Nasdaq-100, MSCI World, MSCI Europe, AGG, 60/40, and custom blends) and Portfolio X-Ray (weighted MER fee drag, dividend yield, HHI/Effective Holdings N_eff, Current-Mix Holdings Risk, currency/geography/sector weights, and single-stock concentration). Use when the user asks how their portfolio performed, wants benchmark comparisons, risk ratios, Alpha/Beta/R², fee drag, or opens the Analyst tab.
---

# Portfolio Analyst & Benchmarks Workflow

## Strict Read-Only & Local-First Guardrails
- Always rely on the deterministic `analyze_portfolio_performance` MCP tool — never estimate TWR, XIRR, Sharpe, Sortino, Calmar, Ulcer, Beta, Alpha, R², Tracking Error, Information Ratio, or Capture Ratios mentally.
- Query local cached SQLite snapshots, benchmarks, and `security_prices` first. Do not run remote institution syncs unless the user requests fresh data.
- Never place, draft, modify, or cancel trades. Present any optimization observations strictly as educational/analytical notes.

## Procedure
1. **Run Deterministic Performance Analysis:**
   - Call `analyze_portfolio_performance(timeframe="1Y", benchmarks=["^GSPC", "^NDX", "VT", "VGK", "60/40"], currency=user_base_currency)` (adjust `timeframe` to `1M`, `3M`, `YTD`, `1Y`, `3Y`, `5Y`, or `ALL`, and optionally pass `primary_benchmark`, `risk_free_rate`, or `custom_benchmark` per the user's question).
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension) and the user wants visual charts side-by-side, also call `open_financial_dashboard(tab="analyst", currency=user_base_currency)`.
2. **Present Clear Structured Findings:**
   - Always state the **timeframe**, **start/end dates**, **display currency (`USD`/`EUR`/etc.)**, **FX rate**, and **data/stats cadence** (noting whether mixed daily/monthly snapshots were resampled to month-end returns for unbiased risk ratios).
   - Compare **Portfolio TWR, XIRR & CAGR** against each requested benchmark (`S&P 500`, `Nasdaq-100`, `VT`, `VGK`, `AGG`, `60/40`, or custom blend):
     - Highlight **Beta**, **Jensen's Alpha** (with `alpha_t_stat` & observation count `N`), and **R²** — explicitly caveat Beta/Alpha/Treynor whenever `low_r_squared` is true (`R² < 50%`).
     - Highlight active-risk & asymmetry metrics: **Tracking Error**, **Information Ratio**, **Treynor Ratio**, **Up/Down Capture**, **Capture Ratio**, **Batting Average**, and **Excess Return**.
     - Report standalone risk & drawdown pain: **Sharpe / Sortino / Calmar / Ulcer Index (UPI) / Omega**, **Max Drawdown** (peak, trough, recovery days), **Win Rate / Best & Worst Period**, and **Historical 95% VaR / CVaR** (when `var_eligible` / `N >= 20`).
     - Explain the **Cashflow Timing Gap (`XIRR − CAGR`)** and, for non-USD views, **FX Return Attribution** (`USD TWR + FX Impact = Display TWR`).
   - Summarize **Portfolio X-Ray & Current-Mix Risk**:
     - Weighted Expense Ratio (`bps` and estimated annual fee drag) and trailing dividend yield.
     - Diversification metrics: **Effective Holdings (`N_eff`)**, **HHI score/tier**, and **Top 5 / Top 10 weights**.
     - **Current-Mix Holdings Risk** (current-allocation Beta, Volatility, R², and Diversification Benefit from cached `security_prices`) when `available: true`.
     - Currency, Geography, and Sector breakdown, plus any **Single-Stock Concentration** alerts (`>= 10%` of investable portfolio).
3. **Handle Missing Benchmarks or Price History Cleanly:**
   - If a benchmark shows `available: false`, let the user know they can run a VPN-free `GLOBAL` market sync (`sync_sources(country="GLOBAL", force=True)`) to refresh cached benchmark prices.
   - If `xray.holdings_risk.available` is `false`, recommend `rebuild_net_worth_history(fetch_market_history=True)`; a `GLOBAL` sync does not cache the security price history this section needs.
   - If a benchmark's `note` says its prices update less often than the snapshots, explain that its risk statistics use month-end returns, or suggest a window of 6 months or longer when they are omitted.
4. **Advisory Disclaimer:**
   - Note that figures are analytical planning estimates from local snapshots and cached prices, not licensed investment advice.
