# 05 — MCP Tool Contracts & MCP App UI Specification

## 1. MCP Server Registration (`server/src/financial_planner/main.py`)

- Server name: `"financial-planner"` (`FastMCP("financial-planner")`).
- UI Resource URI: `APP_URI = "ui://financial-planner/dashboard.html"`, `mime_type="text/html;profile=mcp-app"`, `meta={"ui": {"prefersBorder": False}}`.
- Entrypoint Metadata on `open_financial_dashboard`:
  ```python
  DASHBOARD_META = {
      "ui": {"resourceUri": APP_URI},
      "com.google.antigravity/ui": {
          "entrypoints": [
              {"type": "aux_pane", "title": "Financial Planner"},
              {"type": "global", "title": "Financial Planner"},
          ]
      },
  }
  ```
- **Rule:** All arguments on `open_financial_dashboard` MUST be optional because Antigravity entrypoint launches invoke the tool with `{}`.
- **1 MiB Trajectory Cap Rule:** Model-facing tools return compact human-readable `content` + concise `structuredContent` summary (`< 200 KB`). Full historical time-series, transaction tables, and document lists are fetched by the UI via `visibility: ["app"]` tools (`app_*`).

## 2. Complete MCP Tool Catalog

### 2.1 Model + App Tools (Implemented Incrementally Across Phases 1–5)

| Tool Name | Phase | Arguments (All Validated via Pydantic) | Summary Output (`structuredContent`) |
| :--- | :---: | :--- | :--- |
| `open_financial_dashboard` | 1 | `tab: str = "overview"`, `currency: str \| None = None` | Opens/focuses side pane (`aux_pane`) with initial tab, active currency (defaults to `profile.base_currency`), data mode (`live`/`demo`), and top KPIs (`ToolResult` with concise text `content` + `structuredContent`). |
| `get_net_worth_summary` | 1 | `currency: str = "USD"`, `start_date: str \| None = None`, `end_date: str \| None = None` | Latest USD/EUR net worth, asset breakdown (brokers, cash, primary residence, rental RE, debt), FX attribution, historical snapshots, staleness & missing-FX warnings. |
| `analyze_rebalancing` | 1 | `contribution_usd: float = 0.0`, `mode: Literal["cash_only","tax_advantaged_first","full_tax_aware"] = "cash_only"`, `max_drift_pct: float \| None = None` | Current vs. target across categories, drift alerts, single-stock concentration warnings, lot-ordered tax notes, and strictly read-only rebalancing checklist. |
| `get_connections_status` | 1 | `country: str \| None = None` | Configured institutions grouped by `country_group`, linked Google Drive folders, `last_synced_at`, 24h freshness state, consent expiry countdowns, and `has_credentials` booleans (never secrets). |
| `sync_sources` | 1–4 | `country: str \| None = None`, `institution_ids: list[str] \| None = None`, `force: bool = False`, `skip_vpn_check: bool = False` | Runs VPN pre-flight + 24h freshness guard + on-demand read-only sync for requested scope; returns per-source `SyncResult` list. |
| `import_sheets_bootstrap` | 1 | `net_worth_json_path: str \| None = None`, `tmoap_json_path: str \| None = None`, `rebalancing_json_path: str \| None = None`, `dedup_tickers: list[str] \| None = None` | Strictly read-only one-time bootstrap from exported `gsheets readonly` JSON confined inside `${PLUGIN_DATA}/imports/` into local SQLite ledger (never mutates sheets). |
| `ingest_documents` | 1–5 | `source: Literal["gdrive","local_import","browser_download"] = "gdrive"`, `manifest: list[dict] \| None = None`, `folder_path: str \| None = None` | Strictly confined to `${PLUGIN_DATA}/imports/`; deduplicates by Drive `fileId`/`modifiedTime` + `sha256`, dispatches parsers atomically, records `ingested_documents`, returns parsed counts + any `needs_review` items. |
| `record_parsed_statement` | 1 | `document_id: int`, `record_type: Literal["property_cashflow","mortgage_update","holding_snapshot","tax_document_summary"]`, `payload: dict` | Commits user-verified structured fields extracted from a `needs_review` PDF document and marks it `parsed`. |
| `load_demo_data` | 1 | `reset: bool = True` | Switches to isolated `demo_ledger.db` and in-memory demo profile (never touching live `ledger.db` or `profile.yaml`). |
| `switch_data_mode` | 1 | `mode: Literal["live","demo"]` | Toggles active server ledger cleanly between private `ledger.db` (`live`) and isolated `demo_ledger.db` (`demo`). |
| `analyze_portfolio_performance` | 2 | `timeframe: Literal["1M","3M","YTD","1Y","3Y","5Y","ALL"] = "1Y"`, `benchmarks: list[str] \| None = None`, `currency: str = "USD"`, `risk_free_rate: float = 0.04`, `custom_benchmark: dict[str, float] \| None = None` | TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown, Alpha/Beta/Correlation vs. benchmarks (`^GSPC`, `^NDX`, `VT`, `VGK`, `AGG`, `60/40`, custom), growth-of-10k series, underwater drawdown, X-Ray (MER, yield, currency/geo/sector/concentration). |
| `analyze_tax_loss_harvesting` | 3 | `min_loss_usd: float = 500.0`, `min_loss_pct: float = 5.0`, `tax_residency_pack: str \| None = None` | Harvestable taxable lots, US IRS §1091 ±30d cross-account wash-sale flags (including IRA/Roth permanent disallowance risk per Rev. Rul. 2008-5), Spain ±2 calendar months anti-application flags, safe clearance dates, swap-pair ETF suggestions, estimated tax savings, and CPA disclaimer. |
| `simulate_tax_plan` | 3 | `tax_year: int \| None = None`, `roth_conversion_usd: float = 0.0`, `gain_harvest_target_usd: float = 0.0`, `tax_residency_pack: str \| None = None` | YTD realized ST/LT gains, dividend/interest/tax-withheld & ingested 1099/1098 totals, appreciated LT gain-harvest candidates, multi-year Roth conversion ladder to RMD age, asset location audit, FBAR/PFIC/Modelo 720 cross-border watchpoints + CPA disclaimer. |
| `analyze_spending` | 4 | `start_date: str \| None = None`, `end_date: str \| None = None`, `currency: str = "USD"`, `include_pending: bool = False` | Multi-currency checking + credit card spend by category & currency, monthly income vs. spend trend, internal transfer/FX count & volume excluded, recurring charges list, monthly burn rate, savings rate (`null` if zero income), top 25 recent transactions (`transaction_limit=25` for 1 MiB cap), and advisory disclaimer. |
| `get_real_estate_summary` | 5 | `property_id: str \| None = None`, `currency: str = "USD"` | Primary residence equity/carrying-cost/payoff cards (strictly excluded from rental NOI) + Managed/Self-Managed rental NOI, Cap Rate, ROE, LTV, DSCR, mortgage amortization payoff dates, cashflow basis, clickable Google Drive source PDF provenance + checksum status. |
| `simulate_working_years_plan` | 5 | `monthly_surplus_usd: float`, `horizon_years: int = 10`, `extra_mortgage_usd: float = 0.0` | Monthly surplus priority waterfall, highest-APR mortgage paydown vs. invest comparison, read-only RSU / single-stock diversification schedule, FI & Coast-FI targets with rental cash-flow offsets, and annual portfolio trajectory. |
| `simulate_retirement_drawdown` | 5 | `retirement_age: int \| None = None`, `life_expectancy: int \| None = None`, `annual_spend_usd: float \| None = None`, `annual_spend_eur: float \| None = None`, `strategy: Literal["fixed_real","guardrails","vpw"] = "guardrails"`, `runs: int = 2000`, `seed: int = 42`, `fx_stress_pct: float = 0.0` | Seeded Monte Carlo success probability (omitted args default to `profile.planning_assumptions`), 10/25/50/75/90 percentile fan trajectories, 4 historical sequence stress tests (1966/2000/2008/2022), mortgage payoff inflection events, and yearly cash-flow bridge (with rental NOI step-ups, pensions, and age-73 RMDs). |

### 2.2 App-Only Tools (`meta={"ui": {"visibility": ["app"]}}`)

Hidden from the LLM; invoked exclusively by the React MCP App via `app.callServerTool()`:
- `app_get_dashboard_state(tab: str, currency: str, filters: dict)` — Returns full chart/table payload for the active tab without consuming LLM context tokens (`tab="tax"` accepts `min_loss_usd`, `min_loss_pct`, `tax_residency_pack`, `roth_conversion_usd`, `gain_harvest_target_usd`, `tax_year` and returns `tlh` + `tax_plan`; `tab="spending"` accepts `window` in `30D`/`90D`/`6M`/`12M`/`ALL` or explicit `start_date`/`end_date` + `include_pending` and returns `spending` with `transaction_limit=250`; `tab="real_estate"` returns `real_estate`; `tab="planning"` accepts accumulation & drawdown filter parameters and returns both `accumulation` and `drawdown`).
- `app_save_profile_settings(section: str, payload: dict)` — Persists edits from the **Connections**, **Allocation**, or **Planning** tabs eagerly to `${PLUGIN_DATA}/profile.yaml` and SQLite.
- `app_add_gdrive_folder(folder_url_or_id: str, label: str, parser_hint: str, recursive: bool)` — Registers a linked Google Drive statement folder privately in `${PLUGIN_DATA}/profile.yaml`.
- `app_remove_gdrive_folder(folder_id: str)` — Unlinks a Google Drive folder from `profile.yaml`.
- `app_add_institution(payload: dict)` / `app_toggle_institution(institution_id: str, enabled: bool)` — Manages linked broker/bank/portal institutions and country/VPN group tags.
- `app_store_credential(connector_id: str, field: str, value: str)` — Writes a user-entered API key/token directly into OS Keyring (never passed through the LLM!).
- `app_update_category_rule(pattern: str, category: str, tx_type: str | None)` — Updates spending categorization rules from the Spending tab (validates regex syntax before persisting).

## 3. MCP App Frontend Specification (`ui/`)

### 3.1 Host Integration (`ui/src/App.tsx`)
- Uses `@modelcontextprotocol/ext-apps` (`App`, `applyDocumentTheme`, `applyHostStyleVariables`).
- Registers `ontoolinput`, `ontoolresult`, and `onhostcontextchanged` **before** calling `await app.connect()`.
- Applies host theme variables (`--color-background-*`, `--color-text-*`, `--color-border-*`, `--font-sans`) with clean light/dark CSS fallbacks.
- Inspects `app.getHostCapabilities()`:
  - When `message` is supported (`aux_pane` next to chat), shows **"Ask Advisor in Chat"** buttons (`app.sendMessage`) and **"Attach Context"** pills (`app.updateModelContext`).
  - When `message` is absent (`global` full-screen sidebar), hides chat-only action buttons gracefully and shows direct server-tool controls only.
- Uses `app.openLink({ url })` for external OAuth consent URLs, portal login URLs, and clickable Google Drive source-document PDFs.
- **Incomplete Tab-Payload Guard:** Validates every `app_get_dashboard_state` and `open_financial_dashboard` (`ontoolresult`) response against each tab's required payload keys (`overview: [net_worth]`, `allocation: [rebalancing]`, `connections: [connections]`, `analyst: [analyst]`, `tax: [tlh, tax_plan]`, `spending: [spending]`, `real_estate: [real_estate]`, `planning: [accumulation, drawdown]`). Prose-only `ontoolresult` events automatically recover via `app_get_dashboard_state` when `serverTools` is available; when expected keys remain missing or `serverTools` is unavailable, renders a source-tagged `role="alert"` banner with an exact per-action **Retry** button (plus a **Dismiss** button on action errors, preserving unrelated action errors across host updates) and suppresses contradictory empty `"Loading..."` placeholders only for active-tab load/connection failures.

### 3.2 Eight-Tab Layout
1. **Overview (`OverviewTab.tsx`):** KPI strip (Net Worth in active USD/EUR toggle, Investable Portfolio, Cash, Primary Residence Equity, Rental RE Equity, Total Debt), Stacked Historical Net Worth chart (`recharts`), Asset Mix donut, Data Freshness banner, and *"Review Net Worth in Chat"* button.
2. **Analyst & Benchmarks (`AnalystTab.tsx`):** Timeframe selector (`1M`..`ALL`), multi-select Benchmark toggles (S&P 500, Nasdaq-100, MSCI World, MSCI Europe, 60/40), Growth-of-10k line chart, Underwater Drawdown area chart, Risk KPI grid (TWR, XIRR, CAGR, Sharpe, Sortino, MaxDD, Alpha, Beta, MER), Currency/Sector/Concentration X-Ray.
3. **Allocation & Rebalancing (`AllocationTab.tsx`):** Interactive contribution/withdrawal input, Mode selector (`Cash-Only`, `Tax-Advantaged First`, `Full Tax-Aware`), Current vs. Target bar chart with drift badges, Read-Only Rebalancing Checklist table, and *"Discuss Rebalance Plan in Chat"* button.
4. **Tax & TLH (`TaxTab.tsx`):** Read-only controls (`Min Loss ($)`, `Min Loss (%)`, `Tax Residency Pack`, `Annual Roth Conversion ($)`, `Gain Harvest Target ($)`), 5-KPI summary strip, TLH opportunities table with `Ready`/`US 30d Blocked`/`ES 60d Blocked` badges, safe clearance dates, swap-pair ETF chips, and collapsible conflict rows highlighting IRA/Roth permanent disallowance risk (Rev. Rul. 2008-5); YTD realized ST/LT gains & ingested 1099/1098 statements with `canOpenLinks`-gated source PDF links; Roth conversion ladder & LT gain-harvesting table; asset location audit & FBAR/PFIC/Modelo 720 cross-border watchpoints; capability-gated *"Discuss Tax Plan in Chat"* handoff and CPA disclaimer.
5. **Spending (`SpendingTab.tsx`):** Window selector (`30D`/`90D`/`6M`/`12M`/`ALL`), `Include pending` toggle, capability-gated *"Discuss Spending in Chat"* handoff, 5-KPI summary strip (Monthly Burn Rate USD/EUR, Monthly Income, Savings Rate %, Recurring Monthly Total, Internal/FX Transfers Excluded), Category Spend & Monthly Income vs. Spend `BarChart` panels, Recurring Subscriptions table & Spend by Currency breakdown, searchable transaction table with `Show Internal Transfers` toggle, per-row `Create Rule` regex pre-fill, active rule chips, and inline category rule form calling `app_update_category_rule`.
6. **Real Estate (`RealEstateTab.tsx`):** 6-card KPI strip, dedicated **Primary Residence** cards (`Primary Residence — Excluded from Rental NOI` badge, equity, carrying cost, mortgage payoff dates), **Rental Properties** grid (`Managed` vs. `Self-Managed` + cash-flow basis badges, NOI, Cap Rate, ROE, LTV, DSCR, mortgage payoff schedules, clickable `canOpenLinks`-gated Drive source PDFs with `Checksum OK`/`Checksum Mismatch` badges), capability-gated *"Discuss Real Estate in Chat"*, and disclaimer.
7. **Planning & Drawdown (`PlanningTab.tsx`):** Dual-mode toggle (**Working Years Accumulation** vs. **Retirement Drawdown**), interactive controls (monthly surplus, horizon, extra mortgage; retirement age, life expectancy, USD + EUR annual spend, strategy `fixed_real`/`guardrails`/`vpw`, Monte Carlo runs, FX stress %), Savings Waterfall, Mortgage-vs-Invest NPV card, FI Trajectory `AreaChart`, read-only RSU Diversification table, Monte Carlo Percentile Fan Chart (`p10`–`p90`), Mortgage Payoff Inflection Points callout, Yearly Cash-Flow Bridge stacked `BarChart` (Rental Net + Pensions + Portfolio Withdrawal), 1966/2000/2008/2022 Historical Stress-Test table, and capability-gated *"Discuss Plan in Chat"*.
8. **Connections (`ConnectionsTab.tsx`):**
   - **Country / VPN Sync Bar:** Grouped buttons (**Sync GLOBAL [Drive + Market]**, **Sync US [US VPN]**, **Sync ES/EU [Spain VPN]**) with IP-country pre-flight indicator and 24h cache status (`Force Refresh` toggle).
   - **Linked Institutions List:** Broker MCPs (IBKR, Robinhood, Schwab), EU PSD2 (Enable Banking + 180-day consent bar), US Banks/Cards (SimpleFIN/Teller), Browser-Fallback Portals (with 1-click portal download launcher), and Add/Edit Institution form storing secrets directly via `app_store_credential` (bypassing LLM!). For `*_pem` fields (`private_key_pem`, `cert_pem`, `key_pem`), the keyring form supports both pasting multi-line PEM text and selecting a local `.pem`/`.key`/`.crt` file read purely client-side (capped at 256 KB, decoding UTF-8 and Windows UTF-16 BOMs strictly, rejecting empty/whitespace/binary files, normalizing BOM/CRLF, clearing secrets on masked/plaintext field-boundary switches, and warning if matching PEM boundaries are missing).
   - **Linked Google Drive Folders Panel:** Add/remove Drive folder URLs/IDs, set parser hints (`auto`, `appfolio_pdf`, `propertyware_pdf`, `broker_csv_ofx`, `mortgage_pdf`, `tax_doc_pdf`), 1-click **"Sync Drive Statements"** button, and recent `ingested_documents` provenance table with clickable Drive links and `needs_review` badge.
   - **Demo Mode & One-Time Sheets Bootstrap Panel:** Toggle Demo Dataset or launch one-time read-only spreadsheet migration.
