---
name: retirement-drawdown
description: >-
  Run seeded Monte Carlo retirement drawdown simulations with multi-currency
  (USD/EUR/GBP/CHF/JPY) living expenses, FX stress testing, dynamic rental income step-ups
  when mortgages pay off, Social Security and EU pension claim ages, IRS
  Uniform Lifetime Table RMDs starting at age 73, tax-bucket withdrawal
  sequencing, withdrawal strategies (fixed_real, guardrails, vpw), and
  historical sequence-of-returns stress tests (1966, 2000, 2008, 2022). Use
  when the user asks about retirement readiness, safe withdrawal rates,
  drawdown sequencing, or opens the Planning & Drawdown tab.
---

# Retirement Drawdown & Monte Carlo Workflow (Read-Only)

## Strict Read-Only & Analytical Guardrails
- **Strictly Read-Only:** Never execute portfolio liquidations, Roth conversions, or pension elections.
- **Deterministic & Reproducible Math:** Always invoke `simulate_retirement_drawdown` with an explicit deterministic `seed` (default `42`) — never estimate Monte Carlo success probabilities, RMDs, or sequence-of-returns outcomes mentally.

## Procedure
1. **Run Seeded Retirement Drawdown Simulation:**
   - Call `simulate_retirement_drawdown(retirement_age=<age>, life_expectancy=<age>, annual_spend=<amount>, annual_spend_currency=<USD|EUR|GBP|CHF|JPY>, strategy=<guardrails|fixed_real|vpw>, runs=2000, seed=42, fx_stress_pct=<pct>)`.
2. **Open Interactive Planning & Drawdown View (MCP App Hosts):**
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="planning")` so the user can inspect the Monte Carlo percentile fan chart, yearly cash-flow bridge (with stabilized rental mortgage payoff step-ups and RMDs), historical stress table, and the 10-column **Yearly Drawdown & Tax Schedule** table side-by-side (and tune rental vacancy/maintenance/CapEx/management/growth and retirement tax assumptions via **Settings & Assumptions → Planning & Retirement**).

## Presenting Structured Findings
- **Headline Readiness Metrics:** Success Probability %, starting portfolio at retirement, initial withdrawal rate %, `safe_withdrawal_guide` sustainable spend & safe initial withdrawal rate tiers (95% Conservative / 90% Balanced / 85% Flexible for `guardrails`/`fixed_real`, or Year-1 VPW rate & projected Year-1 spend for `vpw`), and p10 / Median (p50) / p90 ending balances at life expectancy.
- **Retirement Spending & FX Sensitivity:** State the annual spending amount and currency, stressed FX rate, and how Social Security and EU Pension offsets reduce portfolio withdrawals at claim ages.
- **Yearly Category & Tax Breakdown:** Summarize key milestones from `cashflow_bridge[]` — `total_withdraw_usd` split across `Taxable Brokerage`, `Cash`, `Private Pensions` (Traditional IRA / 401(k) / EU Private Pension / Roth IRA), `Govt Pension` (SS + EU Pension), `Rental Properties` (stabilized forward net cash flow using configured vacancy, maintenance, CapEx, fallback management fee, and real rent growth assumptions), and `Other Investments`, alongside analytical `estimated_cap_gains_tax_usd` and `estimated_income_tax_usd` gross-up estimates and lifetime totals from `summary`.
- **Mortgage Payoff Inflection Points & RMDs:** Call out exact years when rental or primary-residence mortgages pay off (showing annual rental cash-flow step-ups in the cash-flow bridge) and verify IRS RMDs beginning at age 73 on `tax_deferred` balances.
- **Withdrawal Strategy & Historical Stress Tests:** Compare outcomes under `guardrails` (Guyton-Klinger), `fixed_real`, or `vpw`, and highlight survival and minimum balances across the 1966 Stagflation, 2000 Dot-Com, 2008 GFC, and 2022 stress sequences.
- **Disclaimer:** Emphasize that Monte Carlo simulations are probabilistic planning models, not return guarantees or licensed financial/tax advice.
