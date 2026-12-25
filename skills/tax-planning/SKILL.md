---
name: tax-planning
description: >-
  Run deterministic Tax-Loss Harvesting (TLH) scans with cross-account wash-sale
  checks (US IRS §1091 ±30d including IRA/Roth permanent disallowance risk and
  Spain 2-month anti-application rule ±2 calendar months), swap-pair ETF recommendations, YTD
  realized gain & 1099/1098 summaries, tax-gain harvesting, Roth conversion
  ladders, asset location audits, and cross-border watchpoints (US FBAR, PFIC /
  Form 8621, Spain Modelo 720). Use when the user asks about tax-loss
  harvesting, wash sales, Roth conversions, tax-gain harvesting, asset location,
  cross-border US/Spain tax rules, or opens the Tax & TLH tab.
---

# Tax Planning & Tax-Loss Harvesting Workflow (Read-Only)

## Strict Read-Only & Advisory Guardrails
- **Strictly Read-Only:** Never place, draft, submit, modify, or cancel brokerage orders, ETF swaps, or Roth conversions. Present all actions strictly as human-reviewable analytical checklists.
- **Deterministic Math Only:** Always invoke `analyze_tax_loss_harvesting` and `simulate_tax_plan` — never compute wash-sale clearance dates, capital gains, tax savings, or cross-border thresholds mentally.
- **Explicit CPA Disclaimer:** Every tax-planning response MUST state clearly that outputs are informational planning estimates only — not licensed tax, legal, or investment advice — and instruct the user to verify filings and elections with a qualified CPA or cross-border tax advisor.

## Procedure
1. **Run Tax-Loss Harvesting Scan:**
   - Call `analyze_tax_loss_harvesting(min_loss_usd=500.0, min_loss_pct=5.0, tax_residency_pack=<pack_or_none>)` (adjust thresholds or `tax_residency_pack` across `US`, `ES`, `US_ES`, or `EU_GENERIC` to match the user's question).
2. **Run Comprehensive Tax Plan Simulation:**
   - Call `simulate_tax_plan(tax_year=<year>, roth_conversion_usd=<amount>, gain_harvest_target_usd=<amount>, tax_residency_pack=<pack_or_none>)` using the requested tax year, residency pack, and optional Roth conversion / gain-harvesting targets.
3. **Open Interactive Tax & TLH View (MCP App Hosts):**
   - When running with an interactive dashboard host (Antigravity, or Claude Desktop with the Financial Planner extension), call `open_financial_dashboard(tab="tax")` so the user can inspect wash-sale badges, swap-pair ETFs, Roth ladder schedules, asset location flags, and ingested 1099/1098 source PDFs side-by-side.

## Presenting Structured Findings
- **Tax-Loss Harvesting Checklist:**
  - Separate **`Ready`** lots from **`US 30d Blocked`** (`wash_sale_blocked`) and **`ES 60d Blocked`** (`es_antiaplicacion_blocked`) lots.
  - For every blocked lot, state the conflicting account, transaction date, rule (`US IRS §1091` and/or `Spain Regla antiaplicación`), and exact **`safe_after_date`**.
  - Explicitly call out **IRS Rev. Rul. 2008-5 permanent disallowance risk** whenever a conflicting buy or DRIP occurred inside a Traditional IRA, Roth IRA, or 401(k).
  - For clean lots, show unrealized loss, holding period (`ST`/`LT`), estimated tax savings, and non-substantially-identical **swap-pair ETF candidates** from `profile.swap_pairs`.
- **YTD Tax Picture & Ingested 1099/1098 Forms:**
  - Report YTD realized short-term and long-term capital gains, taxable dividends/interest, taxes withheld, and any parsed `1099-DIV`, `1099-INT`, `1099-B`, or `1098` statements with provenance links.
- **Roth Conversion Ladder & Tax-Gain Harvesting:**
  - Summarize current `tax_deferred` balance, years remaining before RMD start age (`73` under SECURE 2.0), estimated conversion tax, and multi-year balance projection, plus lowest-gain-ratio appreciated long-term lots when gain harvesting is requested.
- **Asset Location Audit & Cross-Border Watchpoints:**
  - Flag **suboptimal** holdings (e.g., REITs and Fixed Income held in `taxable` accounts rather than `tax_deferred`/`tax_free`).
  - Highlight triggered cross-border watchpoints for the active residency pack: **US FBAR** (`$10,000` aggregate non-US accounts), **US PFIC / Form 8621** (non-US domiciled pooled funds / EU pension funds), and **Spain Modelo 720** (`€50,000` per foreign bank / securities / real estate category).
- **Close with Advisory Disclaimer:** Remind the user to confirm figures and execute any chosen trades or conversions manually with their broker and qualified tax advisor.
