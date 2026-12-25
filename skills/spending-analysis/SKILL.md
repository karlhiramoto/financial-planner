---
name: spending-analysis
description: >-
  Analyze multi-currency banking and credit card spending, monthly USD/EUR burn
  rate, savings rate, category and currency breakdowns, recurring subscriptions,
  internal transfer and cross-currency FX transfer deduplication, and custom
  categorization rules. Use when the user asks about monthly spending, burn
  rate, savings rate, recurring bills, credit card expenses, Open Banking syncs
  (Enable Banking PSD2, Plaid, SimpleFIN), or opens the Spending tab.
---

# Banking & Credit Card Spending Analysis Workflow (Read-Only)

## Strict Read-Only & VPN-Safe Sync Guardrails
- **Strictly Read-Only (AIS / Read-Only Allowlist):** All Open Banking connectors (**Enable Banking PSD2 AIS**, **Plaid**, **SimpleFIN Bridge**) are strictly read-only. Never initiate bank payments (PIS), transfers, or credit-card payoffs. *(Legacy Teller.io was deprecated after Teller shut down its API in July 2026.)*
- **Local-First Analysis:** Always run `analyze_spending` on the local SQLite ledger first without triggering remote network syncs unless the user explicitly asks for fresh bank data.
- **Country / VPN Partitioning:** If the user requests a fresh banking sync, verify their VPN country group first:
  - **Enable Banking (EU/Spain PSD2):** Run `sync_sources(country="ES")` (or `EU`) while on an **ES/EU VPN**. Remind the user to renew 180-day SCA consent whenever `< 14 days` remain.
  - **Plaid / SimpleFIN Bridge (US/CA Banks & Credit Cards):** Run `sync_sources(country="US")` while on a **US VPN** (or `sync_sources(country="CA")` on a **CA VPN**). If a Plaid bank reports `ITEM_LOGIN_REQUIRED`, remind the user to click **Repair / Re-Link** in **Update Mode** so it repairs the existing Item without consuming another Trial slot.
- **Deterministic Math Only:** Never compute burn rates, FX conversions, or savings rates mentally; always rely on `analyze_spending`.

## Procedure
1. **Run Deterministic Spending Analysis:**
   - Call `analyze_spending(start_date=<YYYY-MM-DD_or_none>, end_date=<YYYY-MM-DD_or_none>, currency=<USD|EUR>, include_pending=False)` matching the user's requested timeframe (`30D`, `90D`, `6M`, `12M`, or `ALL`).
2. **Open Interactive Spending View (MCP App Hosts):**
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="spending", currency=<USD|EUR>)` so the user can explore category/monthly charts, inspect recurring subscriptions, search transactions, toggle internal transfers, and manage regex category rules side-by-side.

## Presenting Structured Findings
- **Headline Cash-Flow Summary:**
  - Report the analyzed **date range**, **months covered**, **display currency (`USD`/`EUR`)**, and **FX rate / as-of date**.
  - Present **Monthly Burn Rate** (in both USD and EUR), **Monthly Income**, **Net Savings**, and **Savings Rate %** (clearly noting when income is absent).
- **Transfer & FX Deduplication Hygiene:**
  - Highlight how many **internal transfers, credit-card bill payoffs, and cross-currency FX wires** were automatically excluded (`internal_transfers_excluded_count` and volume) so true living spend is never double-counted.
  - If `rental_cashflow_excluded_count > 0`, say that rental-linked `property_expense` and `rent` transactions are left out of burn, income, and savings rate (`rental_expenses_excluded_usd/eur`, `rental_income_excluded_usd/eur`) and are covered on the **Real Estate** tab.
- **Top Categories, Currency Split & Recurring Bills:**
  - Break down top spending categories (total, monthly average, share %) and USD vs. EUR currency exposure.
  - List detected **recurring monthly and annual subscriptions/bills** with their annualized cost.
- **Categorization Cleanup & Rental Property Tagging:**
  - If notable `Uncategorized` spend exists (`uncategorized_summary` / `uncategorized_groups`), highlight the top uncategorized merchant groups and suggest clean categories and case-insensitive regex patterns the user can apply directly in the **Spending** tab's **Uncategorized Spending Triage** panel (**Save Rule** for recurring merchants, **Only These** or inline per-row dropdown for one-off manual overrides, or **Transfer** to exclude unmatched external transfers). Remind the user they can also preview matches (**Test**), edit, or delete rules inline.
  - When a rule or bulk-selected transaction has `tx_type` set to `property_expense` or `rent`, link it to the matching rental from `available_properties`, or `sold_properties` for a rental the user has sold, using the conditional **Rule Property** or **Bulk Property** selector so self-managed rentals populate observed cash flow automatically and managed rentals get bank-vs-PM-draw / bank-vs-ledger cross-checks on the **Real Estate** tab without double-counting into NOI.
- **Disclaimer:** Remind the user that figures reflect synced local statements/transactions and cached FX rates; review uncategorized items and internal transfer pairs before budgeting or tax filing.
