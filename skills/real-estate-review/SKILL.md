---
name: real-estate-review
description: >-
  Review real estate equity, mortgage amortization schedules and payoff dates,
  AppFolio and Propertyware rental owner statements (with reserve checksum
  verification and Google Drive provenance links), and rental performance
  metrics (NOI, Cap Rate, Cash-on-Equity ROE, LTV, DSCR) while keeping primary
  residences strictly excluded from rental NOI. Use when the user asks about
  rental properties, primary residence equity, mortgages, cap rates, or opens
  the Real Estate tab.
---

# Real Estate & Mortgage Portfolio Review Workflow (Read-Only)

## Strict Read-Only & Analytical Guardrails
- **Strictly Read-Only:** Never initiate mortgage payments, property transfers, or Drive edits. Use local cached SQLite property valuations, mortgage balances, and parsed statements first.
- **Primary Residence Separation:** Always keep `primary_residence` properties strictly separate from rental NOI, Cap Rate, Cash-on-Equity ROE, and DSCR — report them only under housing equity, LTV, carrying cost, and mortgage payoff timelines.
- **Deterministic Math Only:** Always invoke `get_real_estate_summary` — never calculate NOI, Cap Rate, DSCR, or mortgage amortization payoff dates mentally.

## Procedure
1. **Run Deterministic Real Estate Summary:**
   - Call `get_real_estate_summary(property_id=<id_or_none>, currency=<USD|EUR>, period=<"TTM"|"YTD"|"YYYY"|"ALL">)`.
2. **Manage Local Real Estate Records (When User Requests Setup/Edits):**
   - Use `manage_real_estate_asset(action="upsert_portal"|"upsert_property"|"upsert_mortgage"|"record_ledger_entries", payload={...})` to privately save property metadata, 1-to-many PM/Mortgage/HOA portals, masked `loan_suffix` mortgages, and verified HOA/mortgage ledger entries in the local SQLite ledger (never in git).
   - When the user has sold a property, recommend **Mark as sold** on the **Real Estate** tab, or call `upsert_property` with `{"id": ..., "active": false}` once they confirm. Do not recommend deleting it: a delete removes its records and returns its linked bank transactions to personal burn. Reactivate with `"active": true`.
3. **Open Interactive Real Estate View (MCP App Hosts):**
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="real_estate", currency=<USD|EUR>)` so the user can inspect primary residence cards, rental KPIs, period selector (`TTM`/`YTD`/`YYYY`/`ALL`), portals, expense breakdown, multi-year Schedule E rollups, mortgage payoff timelines, and clickable Google Drive PDF provenance badges side-by-side.

## Presenting Structured Findings
- **Portfolio Snapshot:** Total Real Estate Value, Total Mortgage Debt, Primary Residence Equity, Rental Equity, Total Rental Annual NOI, Portfolio Cap Rate %, Annual Net Cash Flow, Portfolio ROE %, and Total Return ROE % (including principal paydown).
- **Primary Residence Card(s):** Valuation, mortgage balance, equity, LTV %, annual carrying cost, and exact projected mortgage payoff date / months remaining — explicitly marked *Excluded from Rental NOI*.
- **Rental Property Breakdown (Managed vs. Self-Managed & Non-Double-Counting Cost Sources):**
  - Distinguish `observed_statements` (AppFolio/Propertyware PDFs/CSVs), `bank_transactions` (self-managed tagged rent/expenses), and `estimated_targets`.
  - Clearly report `expense_breakdown` and `cost_sources` (`tax_insurance_basis`, `hoa_basis`, `debt_service_basis`) so the user can verify that escrowed taxes/insurance, owner-direct HOA dues, PM-deducted bills, and free-and-clear/no-HOA homes are combined cleanly without double-counting.
  - Report Annual Gross Rent, Operating Expenses, NOI, CapEx, Debt Service (P&I), Mortgage Interest & Principal Paydown, Net Cash Flow, Cap Rate %, Cash-on-Equity ROE %, Total Return ROE %, LTV %, and DSCR.
  - Summarize multi-year calendar actuals (`annual_history` / `portfolio_annual_history`, useful for Schedule E review) and any `bank_reconciliation` cross-check variance against tagged bank deposits/outflows.
  - Surface any statement where `checksum_verified` is `false` (reserve balance discrepancy > $0.05) and reference clickable source PDF provenance links.
- **Disclaimer:** Note that metrics are planning estimates from local statements and valuations, not formal appraisals or licensed tax/investment advice.
