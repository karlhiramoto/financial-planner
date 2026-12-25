---
name: investment-planning
description: >-
  Model working-years wealth accumulation: monthly surplus priority waterfall
  (emergency fund, tax-advantaged retirement caps, taxable index ETFs, optional
  extra mortgage paydown), mortgage paydown vs. invest comparison, read-only
  RSU/single-stock multi-year diversification schedules, and FI / Coast-FI
  timelines factoring in net rental cash-flow offsets. Use when the user asks
  how to allocate monthly savings, whether to pay down a mortgage or invest,
  how to diversify a concentrated stock/RSU position, or opens the Planning tab.
---

# Working-Years Accumulation & FI Planning Workflow (Read-Only)

## Strict Read-Only & Analytical Guardrails
- **Strictly Read-Only:** Never place, draft, or execute trades, contributions, or extra mortgage payments. Present all schedules strictly as human-reviewable analytical checklists.
- **Deterministic Math Only:** Always invoke `simulate_working_years_plan` — never compute compound trajectories, mortgage interest saved, LTCG estimates, or Coast-FI targets mentally.

## Procedure
1. **Run Deterministic Accumulation Simulation:**
   - Call `simulate_working_years_plan(monthly_surplus_usd=<amount>, horizon_years=<years>, extra_mortgage_usd=<amount>)` using the user's monthly surplus, horizon, and optional extra mortgage principal payment.
2. **Open Interactive Planning View (MCP App Hosts):**
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="planning")` so the user can adjust sliders and inspect the waterfall, mortgage-vs-invest card, RSU diversification table, and FI trajectory chart side-by-side.

## Presenting Structured Findings
- **FI & Coast-FI Summary:** Current investable portfolio, annual spending (in USD, EUR, GBP, CHF, or JPY converted at current FX), net rental cash-flow offset, FI target, Coast-FI target, projected years to FI, and FI age.
- **Monthly Surplus Waterfall:** Emergency fund top-up (closing any gap vs. target months), tax-advantaged retirement accounts (401k/IRA/Roth), taxable index ETFs, and optional extra mortgage principal.
- **Mortgage Paydown vs. Invest Comparison:** Highlight highest-APR target mortgage, guaranteed interest saved, months shaved off payoff, projected after-tax investment value over the horizon, and net advantage.
- **Single-Stock / RSU Diversification Plan (Read-Only):** For any concentrated single stock exceeding the target weight threshold, show multi-year tranche amounts, estimated LTCG tax impact, and post-tranche weight.
- **Disclaimer:** State clearly that projections use assumed real returns and tax estimates — not licensed financial or tax advice.
