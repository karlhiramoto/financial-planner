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
   - Categories breaching absolute or relative drift thresholds, along with per-category `holdings` breakdowns and any `uncategorized_count > 0` holdings that need classification.
   - Single-stock concentration warnings (e.g., individual positions exceeding 10% or target + 2%).
   - Currency exposure split (USD vs. EUR vs. other).

3. **Present a Strictly Read-Only Action Checklist:**
   - Format a clean table of suggested actions (Category, Current %, Target %, Drift %, Action `Buy`/`Sell`, Amount, Target Account Bucket, Preferred Ticker, Estimated Shares, Tax Note).
   - Never offer to submit or execute orders; remind the user to review and execute chosen trades manually in their broker.
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="allocation")` so the interactive Allocation & Rebalancing view updates live in the side pane.

4. **Investment Category Overrides & Target Allocation Management:**
   - If holdings are misclassified or uncategorized:
     - In an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), guide the user to edit any holding's category inline (including custom categories or **Reset to Auto**) from either the **Accounts** tab or an expanded category row in the **Allocation** tab — overrides are saved in `ticker_categories` and stay locked across future broker syncs, statement imports, and daily market-data refreshes — or click **Auto-Categorize** / open **Manage Categories** to bulk-paste `Ticker, Currency, Category` / `Ticker, Category` rows.
     - In chat-only hosts such as the Claude Code plugin (or when migrating from spreadsheets), import category overrides via `import_sheets_bootstrap(setup_json_path=...)`.
   - If the user wants to adjust target weights, drift bands, or preferred tickers, direct interactive dashboard users to the inline **Edit Targets** panel on the **Allocation** tab (which validates labels/weights, offers 1-click **Normalize to 100%**, and syncs `profile.yaml` and SQLite `allocation_targets` together); in chat-only hosts such as the Claude Code plugin, import targets via `import_sheets_bootstrap(rebalancing_json_path=...)` or edit `allocation_targets` in their local `profile.yaml` outside git.
