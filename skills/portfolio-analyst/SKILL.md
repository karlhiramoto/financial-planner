---
name: portfolio-analyst
description: Run deterministic portfolio performance analysis (TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown, Alpha/Beta vs. S&P 500, Nasdaq-100, MSCI World, MSCI Europe, and 60/40) and Portfolio X-Ray (weighted MER fee drag, dividend yield, currency/geography/sector weights, and single-stock concentration). Use when the user asks how their portfolio performed, wants benchmark comparisons, risk ratios, fee drag, or opens the Analyst tab.
---

# Portfolio Analyst & Benchmarks Workflow

## Strict Read-Only & Local-First Guardrails
- Always rely on the deterministic `analyze_portfolio_performance` MCP tool — never estimate TWR, XIRR, Sharpe, Sortino, Beta, or Alpha mentally.
- Query local cached SQLite snapshots and benchmarks first. Do not run remote institution syncs unless the user requests fresh data.
- Never place, draft, modify, or cancel trades. Present any optimization observations strictly as educational/analytical notes.

## Procedure
1. **Run Deterministic Performance Analysis:**
   - Call `analyze_portfolio_performance(timeframe="1Y", benchmarks=["^GSPC", "^NDX", "VT", "VGK", "60/40"], currency=user_base_currency)` (adjust `timeframe` to `1M`, `3M`, `YTD`, `1Y`, `3Y`, `5Y`, or `ALL` per the user's question).
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension) and the user wants visual charts side-by-side, also call `open_financial_dashboard(tab="analyst", currency=user_base_currency)`.
2. **Present Clear Structured Findings:**
   - Always state the **timeframe**, **start/end dates**, **display currency (`USD`/`EUR`)**, **FX rate**, and **data frequency** (`daily`/`monthly`/`quarterly`).
   - Compare **Portfolio TWR & XIRR** against each requested benchmark (`S&P 500`, `Nasdaq-100`, `VT`, `VGK`, `60/40`):
     - Highlight **Excess Return**, **Beta**, **Jensen's Alpha**, **Sharpe / Sortino**, and **Max Drawdown** (including peak, trough, and recovery days).
     - Explain any gap between **TWR** (investment skill/market return independent of deposit timing) and **XIRR** (dollar-weighted investor return including cashflow timing).
   - Summarize **Portfolio X-Ray**:
     - Weighted Expense Ratio (`bps` and estimated annual fee drag in base currency) and trailing dividend yield.
     - Currency, Geography, and Sector breakdown.
     - Flag any **Single-Stock Concentration** alerts (`>= 10%` of investable portfolio).
3. **Handle Missing Benchmarks Cleanly:**
   - If a benchmark shows `available: false` or has partial history, let the user know they can run a VPN-free `GLOBAL` market sync (`sync_sources(country="GLOBAL", force=True)`) to refresh 5-year cached benchmark closes.
4. **Advisory Disclaimer:**
   - Note that figures are analytical planning estimates from local snapshots and cached prices, not licensed investment advice.
