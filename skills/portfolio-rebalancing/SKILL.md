---
name: portfolio-rebalancing
description: >-
  Analyze portfolio asset-allocation drift, currency and single-stock
  concentration, and generate strictly read-only, tax-aware rebalancing action
  plans (cash-only, tax-advantaged-first, or full tax-aware). Use when the user
  asks about asset allocation, portfolio drift, where to invest new cash, or
  how to rebalance across accounts.
---

# Portfolio Allocation & Tax-Aware Rebalancing (Read-Only)

## Procedure

1. **Run Deterministic Analysis:**
   Call `analyze_rebalancing(contribution_usd=<amount>, mode=<mode>)`:
   - Default to `mode="cash_only"` when the user is adding new savings or deploying cash (zero capital-gains tax drag).
   - Use `mode="tax_advantaged_first"` when the user wants to trim overweight categories without realizing taxable capital gains (prioritizing `tax_free`, `tax_deferred`, and `eu_pension` accounts).
   - Use `mode="full_tax_aware"` when a full rebalance is requested, showing estimated unrealized gain/loss impact on any suggested taxable sales.

2. **Surface Key Diagnostics Clearly:**
   - Total investable portfolio value (in USD & EUR with current FX rate) and data freshness timestamp.
   - Categories breaching absolute or relative drift thresholds.
   - Single-stock concentration warnings (e.g., individual positions exceeding 10% or target + 2%).
   - Currency exposure split (USD vs. EUR vs. other).

3. **Present a Strictly Read-Only Action Checklist:**
   - Format a clean table of suggested actions (Category, Current %, Target %, Drift %, Action `Buy`/`Sell`, Amount, Target Account Bucket, Preferred Ticker, Estimated Shares, Tax Note).
   - Never offer to submit or execute orders; remind the user to review and execute chosen trades manually in their broker.
   - Call `open_financial_dashboard(tab="allocation")` so the interactive Allocation & Rebalancing view updates live in the side pane.
