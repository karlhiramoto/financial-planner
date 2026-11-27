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
   - Call `get_real_estate_summary(property_id=<id_or_none>, currency=<USD|EUR>)`.
2. **Open Interactive Real Estate View:**
   - Call `open_financial_dashboard(tab="real_estate", currency=<USD|EUR>)` so the user can inspect primary residence cards, rental KPIs, mortgage payoff timelines, and clickable Google Drive PDF provenance badges side-by-side.

## Presenting Structured Findings
- **Portfolio Snapshot:** Total Real Estate Value, Total Mortgage Debt, Primary Residence Equity, Rental Equity, Total Rental Annual NOI, Portfolio Cap Rate %, Annual Net Cash Flow, and Portfolio ROE %.
- **Primary Residence Card(s):** Valuation, mortgage balance, equity, LTV %, annual carrying cost, and exact projected mortgage payoff date / months remaining — explicitly marked *Excluded from Rental NOI*.
- **Rental Property Breakdown (Managed vs. Self-Managed):**
  - Distinguish `observed_statements` (AppFolio/Propertyware PDFs), `bank_transactions` (self-managed tagged rent/expenses), and `estimated_targets`.
  - Report Annual Gross Rent, Operating Expenses, NOI, CapEx, Debt Service, Net Cash Flow, Cap Rate %, Cash-on-Equity ROE %, LTV %, and DSCR.
  - Surface any statement where `checksum_verified` is `false` (reserve balance discrepancy > $0.05) and reference clickable source PDF provenance links.
- **Disclaimer:** Note that metrics are planning estimates from local statements and valuations, not formal appraisals or licensed tax/investment advice.
