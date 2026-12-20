# 05 — MCP Tool Contracts & MCP App UI Specification

## 1. MCP Server Registration (`server/src/financial_planner/main.py` + `tools/*.py`)

- Server name: `"financial-planner"` (`FastMCP("financial-planner")`).
- `create_server` in `main.py` registers the UI resource and calls each tool group in `tools/<group>.py` (`tools/dashboard.py`: `open_financial_dashboard`, `app_get_dashboard_state`, `app_save_profile_settings`, `app_set_ticker_category`, `app_import_ticker_categories` and `app_reclassify_holdings`; `tools/real_estate.py`: `get_real_estate_summary`, `manage_real_estate_asset` and the eight real-estate `app_*` tools; `tools/backup.py`: `export_database_backup`, `inspect_database_backup`, `import_database_backup` and the four `app_*` backup tools; `tools/categories.py`: `app_update_category_rule`, `app_delete_category_rule`, `app_categorize_transactions` and `app_preview_category_rule`; `tools/analytics.py`: `get_net_worth_summary`, `get_accounts_overview`, `analyze_rebalancing`, `analyze_portfolio_performance`, `analyze_tax_loss_harvesting`, `simulate_tax_plan`, `analyze_spending`, `simulate_working_years_plan` and `simulate_retirement_drawdown`; `tools/institutions.py`: `app_add_gdrive_folder`, `app_remove_gdrive_folder`, `app_add_institution`, `app_toggle_institution`, `app_delete_institution`, `app_update_account` and `app_store_credential`; `tools/auth_flows.py`: `app_enable_banking_list_aspsps`, `app_enable_banking_start_auth`, `app_enable_banking_complete_auth`, `app_robinhood_start_auth`, `app_robinhood_complete_auth`, `app_plaid_start_link` and `app_plaid_complete_link`; `tools/sync.py`: `get_connections_status`, `sync_sources`, `import_sheets_bootstrap`, `ingest_documents`, `list_ingested_documents`, `update_ingested_documents_status`, `record_parsed_statement`, `record_account_balance_checkpoints`, `load_demo_data`, `switch_data_mode`, `app_list_ingested_documents`, `app_get_ingested_document_preview` and `app_update_ingested_documents_status`; `tools/updates.py`: `check_plugin_updates`, `update_plugin`, `app_check_plugin_updates` and `app_install_plugin_update`) through `register(ctx: ToolContext)`; the connections status payload shared by `open_financial_dashboard`, `get_connections_status`, `app_get_dashboard_state` and `app_import_backup` is built by `connections_payload.make_connections_payload_builder(runtime)`. Shared constants (`APP_URI`, `SERVER_API_VERSION`, `DASHBOARD_META`, `APP_ONLY_META`, `HOST_MODES`) live in `constants.py`; strict argument parsers live in `tool_args.py`; the per-process state every tool uses (`AppRuntime`) lives in `runtime.py`.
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
- **Host Modes (`create_server(host_mode=...)` / `financial-planner-mcp --host-mode`):** `"antigravity"` (default) registers every tool in §2.1 and §2.2 plus the `ui://financial-planner/dashboard.html` resource and `DASHBOARD_META`. `"claude-code"` (set by `.claude-plugin/plugin.json`) registers only the §2.1 model-facing tools, **skips every §2.2 `app_*` tool and the unrenderable `ui://` resource**, omits `DASHBOARD_META` on `open_financial_dashboard`, bounds `open_financial_dashboard(tab="accounts")` to `holdings_limit_per_account=25`, and returns chat-accurate summary text noting the interactive dashboard is Antigravity-only: Claude Code does not render MCP Apps and would otherwise expose `visibility: ["app"]` tools (including `app_store_credential`) as ordinary tools. Any other value raises `ValueError` (`argparse` rejects it at the CLI). Verified by `tests/test_host_mode.py`.
- **1 MiB Trajectory Cap Rule:** Model-facing tools return compact human-readable `content` + concise `structuredContent` summary (`< 200 KB`). Full historical time-series, transaction tables, and document lists are fetched by the UI via `visibility: ["app"]` tools (`app_*`).

## 2. Complete MCP Tool Catalog

> **Formatting note:** Tools are documented as subsections with nested bullets (one behavior per bullet) rather than wide single-line Markdown tables so parallel PRs rarely conflict.

### 2.1 Model + App Tools (Implemented Incrementally Across Phases 1–5)

- **Live profile freshness:** Every tool reading `runtime.profile` (or running `SyncOrchestrator.run_sync()`, which reads `country_groups` and `ip_preflight_enabled`) — including `open_financial_dashboard`, `get_accounts_overview`, `analyze_rebalancing`, `analyze_tax_loss_harvesting`, `simulate_tax_plan`, `simulate_working_years_plan`, `simulate_retirement_drawdown`, `get_connections_status`, `sync_sources`, backup tools, and profile-reading `app_*` tools (`app_get_dashboard_state`, `app_update_account`, `app_delete_institution`, ticker-category tools, and Real Estate refresh tools) — calls `reload_live_profile_if_changed()` before reading `runtime.profile` (inside `_lifecycle_lock` for tools acquiring `_lifecycle_lock`, preserving `_lifecycle_lock` → `_profile_lock` order), so external `profile.yaml` edits apply without restarting the server.

#### `open_financial_dashboard`
- **Phase:** 1
- **Arguments:** `tab: str = "overview"`, `currency: str | None = None`
- **Output (`structuredContent`):**
  - Opens/focuses side pane (`aux_pane`) with initial tab (including `accounts`, populating `accounts_overview`).
  - Defaults `currency` to `profile.base_currency`, reloading live `profile.yaml` if externally edited.
  - Returns data mode (`live`/`demo`), `server_api_version` (`15`), `plugin_version`, strictly-local zero-network `plugin_update` (`should_auto_check: false` in Demo Mode), `profile`, and top KPIs (`ToolResult` with concise text `content` + `structuredContent`; omits hidden `server_app_tools`).

#### `get_net_worth_summary`
- **Phase:** 1
- **Arguments:** `currency: str = "USD"`, `start_date: str | None = None`, `end_date: str | None = None`
- **Output (`structuredContent`):**
  - Latest USD/EUR net worth and asset breakdown (brokers, retirement, investable total, cash, primary residence, rental RE, debt).
  - Compact `institution_summary` per institution (`kind` in `"broker" | "retirement" | "bank" | "mixed"`, `has_broker`/`has_retirement`/`has_bank`, `brokers_usd`, `retirement_usd`, `cash_usd`, `debt_usd`, and per-group counts), FX attribution, historical snapshots (with compact `coverage` summary stripped of per-account maps), `history_coverage`, and staleness / missing-FX warnings.

#### `rebuild_net_worth_history`
- **Phase:** 5+
- **Arguments:** `start_date: str = "2020-01-01"`, `fetch_market_history: StrictBool = True`, `backfill_ibkr_flex: StrictBool = False`, `skip_vpn_check: StrictBool = False`, `overwrite_bootstrap: StrictBool = False`, `currency: str | None = None`
- **Output (`structuredContent`):**
  - Reconstructs monthly month-end (plus recent daily) historical `net_worth_snapshots` (`source="reconstructed"`) back to `start_date` with zero fabrication before coverage and per-date `coverage_json` (including `broker_values_by_account_usd` for same-store Portfolio Analyst returns).
  - Optionally fetches historical FX (`EURUSD=X`), benchmark series, and split-adjusted security prices/splits (`auto_adjust=False, actions=True`) when `fetch_market_history=True` (strictly skipped in Demo Mode), and optionally runs chunked (`<= 365d`) read-only IBKR Flex backfill with VPN pre-flight checks when `backfill_ibkr_flex=True`.
  - Replaces incomplete `computed`/`reconstructed` rows prior to today while protecting `sheets_bootstrap` and `demo` rows unless `overwrite_bootstrap=True`.

#### `get_accounts_overview`
- **Phase:** 5+
- **Arguments:** `currency: str | None = None`, `group: Literal["all","brokers","retirement","banks","debt"] = "all"`, `institution_id: str | None = None`, `include_holdings: bool = True`, `include_zero_balance: bool = True`, `holdings_limit_per_account: int | None = 25`
- **Output (`structuredContent`):**
  - Per-broker (`broker_institutions`) and per-retirement (`retirement_institutions`) groups with sub-accounts & sorted holdings (each annotated with `category_locked: bool`) bounded to `25`/account by default (strict int `1..500` or `None`, setting `holdings_truncated` while keeping full `holdings_count`) for the LLM 1 MiB trajectory cap.
  - Defaults `currency` to `profile.base_currency`, reloading live `profile.yaml` if externally edited.
  - Per-bank (`bank_institutions` with sub-accounts) balances reconciling with Net Worth, `totals`, `available_institutions`, `available_categories`, `needs_review_documents_count`, and FX metadata.

#### `analyze_rebalancing`
- **Phase:** 1
- **Arguments:** `contribution_usd: float = 0.0`, `mode: Literal["cash_only","tax_advantaged_first","full_tax_aware"] = "cash_only"`, `max_drift_pct: float | None = None`
- **Output (`structuredContent`):**
  - Reloads live `profile.yaml` if externally edited (`reload_live_profile_if_changed()`).
  - Returns current vs. target across categories (matched case-insensitively against configured targets) with configured per-category `drift_band_abs_pct`, `drift_band_rel_pct`, `has_target: bool`, `holdings_count`, and `holdings` breakdown (`ticker`, `normalized_ticker`, `name`, `value_usd`, `weight_pct`, `account_count`, `category_locked`).
  - Includes top-level `available_categories`, `uncategorized_count`, drift alerts, single-stock concentration warnings, lot-ordered tax notes, and strictly read-only rebalancing checklist.

#### `get_connections_status`
- **Phase:** 1
- **Arguments:** `country: str | None = None`
- **Output (`structuredContent`):**
  - Configured institutions grouped by `country_group`, linked Google Drive folders, `last_synced_at`, 24h freshness state, consent expiry countdowns, `has_credentials` booleans (never secrets), and strictly local (zero-network) `plugin_update` version/cache status.

#### `sync_sources`
- **Phase:** 1–4
- **Arguments:** `country: str | None = None`, `institution_ids: list[str] | None = None`, `force: bool = False`, `skip_vpn_check: bool = False`
- **Output (`structuredContent`):**
  - Runs VPN pre-flight + 24h freshness guard + on-demand read-only sync for the requested scope.
  - Automatically unblocks unpriced non-cash/non-option holdings via `market_data_global` (targeted when fresh, full when stale) or offline last-known-price fallback before persisting `net_worth_snapshots`.
  - Returns per-source `SyncResult` list.

#### `import_sheets_bootstrap`
- **Phase:** 1
- **Arguments:** `net_worth_json_path: str | None = None`, `tmoap_json_path: str | None = None`, `setup_json_path: str | None = None`, `rebalancing_json_path: str | None = None`, `dedup_tickers: list[str] | None = None`
- **Output (`structuredContent`):**
  - Strictly read-only one-time bootstrap from any non-empty subset of exported `gsheets readonly` JSON files confined inside `${PLUGIN_DATA}/imports/` into local SQLite ledger (never mutates sheets).
  - Pre-validates confinement, UTF-8 JSON readability, `rebalancing_json_path` (`parse_rebalancing_targets_with_warnings`, skipping invalid rows with warnings), and live `profile.yaml` readability before touching SQLite.
  - Runs `net_worth`, `setup` (`import_tmoap_setup_json` → `summary["setup"]`), and `tmoap` holdings imports first; re-canonicalizes imported rebalancing target categories against post-import `list_available_investment_categories()`; commits `rebalancing` targets last atomically via `mutate_active_profile(..., force_sync_targets=True)`.
  - Automatically resolves unpriced imported holdings via `market_data_global` or offline last-known-price fallback (`price_resolution`) before persisting `net_worth_snapshots`; returns `targets_imported` and any `warnings` / `rebalancing_warnings`.

#### `ingest_documents`
- **Phase:** 1–5
- **Arguments:** `source: Literal["gdrive","local_import","browser_download"] = "gdrive"`, `manifest: list[dict] | None = None`, `folder_path: str | None = None`, `portal_id: str | None = None`, `property_id: str | None = None`, `parser_hint: str | None = None`, `reprocess_needs_review: bool = False`
- **Output (`structuredContent`):**
  - Strictly confined to `${PLUGIN_DATA}/imports/`; deduplicates by Drive `fileId`/`modifiedTime` + `sha256` and infers `portal_id` from folder slug when omitted.
  - Dispatches parsers atomically (including multi-property AppFolio/Propertyware PDFs, `mortgage_csv`, `hoa_csv`/`hoa_pdf`, `pm_owner_csv`), records `ingested_documents`, and stamps `property_portals` sync status.
  - Automatically resolves unpriced holdings via `market_data_global` or offline last-known-price fallback (`price_resolution`) before persisting `net_worth_snapshots`; returns parsed counts and any `needs_review` items. Documents previously marked `ignored` are skipped as duplicates on subsequent runs until explicitly restored.

#### `list_ingested_documents`
- **Phase:** 5+
- **Arguments:** `status: Literal["all","needs_review","parsed","ignored"] = "needs_review"`, `document_ids: list[StrictInt] | None = None` (`1..200` positive 64-bit IDs), `limit: StrictInt = 100` (`1..200`), `offset: StrictInt = 0` (`0..100000`), `include_preview: StrictBool = False`
- **Output (`structuredContent`):**
  - Lists ingested statement documents filtered by status and/or explicit `document_ids` with total `status_counts` (`parsed`, `needs_review`, `ignored`, `total`) and pagination metadata (`total`, `limit`, `offset`).
  - When `include_preview=True`, redacts the full stored `raw_preview_text` before truncating (`8,000` chars when fetching a single explicit `document_ids=[id]`, otherwise `1,500` chars per document, and `24,000` chars total per page, setting `preview_truncated`).

#### `update_ingested_documents_status`
- **Phase:** 5+
- **Arguments:** `document_ids: list[StrictInt]` (`1..200` positive 64-bit IDs), `action: Literal["ignore","restore"]`
- **Output (`structuredContent`):**
  - Acquires `runtime.sync_lease()` and atomically transitions `needs_review` → `ignored` (`action="ignore"`) or `ignored` → `needs_review` (`action="restore"`). Never alters `parsed` documents.
  - Returns `{action, requested_count, updated_count, skipped_count, status_counts}`.

#### `record_parsed_statement`
- **Phase:** 1
- **Arguments:** `document_id: int`, `record_type: Literal["property_cashflow","mortgage_update","property_ledger_entry","holding_snapshot","tax_document_summary","balance_checkpoint"]`, `payload: dict`
- **Output (`structuredContent`):**
  - Commits user-verified structured fields (single or batch `cashflows`/`entries`/`checkpoints` arrays, plus optional `payment_entry` on `mortgage_update`) extracted from a `needs_review` document and marks it `parsed`.
  - `holding_snapshot` also supports optional account auto-creation (`institution_id`, `account_name`, `account_type`, `tax_bucket`) when `account_id` does not yet exist, marks `browser_fallback` institutions fresh on `browser_download` commits, and supports omitted/zero price with automatic `market_data_global` / last-known-price resolution before `net_worth_snapshots` recomputation.
  - Triggers fast offline `maybe_refresh_reconstructed_history()` when reconstructed snapshots exist.

#### `record_account_balance_checkpoints`
- **Phase:** 5+
- **Arguments:** `checkpoints: list[dict[str, Any]]`
- **Output (`structuredContent`):**
  - Validates and persists `1..100` historical account balance checkpoints (`account_id`, `as_of_date`, `total_local`, optional `cash_local`/`holdings_local`/`currency`/`source`) into `account_balance_history` and runs fast offline `maybe_refresh_reconstructed_history()`.

#### `load_demo_data`
- **Phase:** 1
- **Arguments:** `reset: bool = True`
- **Output (`structuredContent`):**
  - Switches to isolated `demo_ledger.db` and in-memory demo profile (never touching live `ledger.db` or `profile.yaml`).

#### `switch_data_mode`
- **Phase:** 1
- **Arguments:** `mode: Literal["live","demo"]`
- **Output (`structuredContent`):**
  - Toggles active server ledger cleanly between private `ledger.db` (`live`) and isolated `demo_ledger.db` (`demo`).

#### `export_database_backup`
- **Phase:** 5+
- **Arguments:** `scope: Literal["full","connections_config"] = "full"`, `label: str | None = None`
- **Output (`structuredContent`):**
  - Exports a strictly secret-free portable `.zip` backup to `${PLUGIN_DATA}/backups/` containing `manifest.json` (SHA-256 checksums, schema version, row counts, `required_credentials` inventory), `profile.yaml`, and WAL-safe `ledger.db` snapshot (for `scope="full"`).
  - Never exports or reads OS Keyring secret values via chat.

#### `inspect_database_backup`
- **Phase:** 5+
- **Arguments:** `backup_path: str | None = None`
- **Output (`structuredContent`):**
  - Read-only listing (when `backup_path` omitted) or inspection of a `.zip` backup / raw legacy SQLite `.db` inside `${PLUGIN_DATA}/backups/` or `imports/`.
  - Reports schema version, pending migrations (`v0`..`v6` → `v7`), encrypted-key metadata, row/connection counts, and a live `credential_setup_checklist` vs. the target computer's OS Keyring.

#### `import_database_backup`
- **Phase:** 5+
- **Arguments:** `backup_path: str`, `import_mode: Literal["full","connections_only"] = "full"`, `confirm_replace: StrictBool = False`, `allow_demo_into_live: StrictBool = False`
- **Output (`structuredContent`):**
  - Gated by `force_ask` in `hooks/readonly_guard.py`; strictly secret-free (never accepts passphrases or decrypts `credentials.enc` via chat).
  - Returns a dry-run preview when `import_mode="full"` and `confirm_replace=False`; otherwise stages, validates SSRF/portal URLs & `property_portals` rows, auto-upgrades older schemas (`v0`..`v6` → `v7`), saves an automatic `pre-import-*.zip` safety backup, restores `ledger.db` + `profile.yaml` (or non-destructively merges connections & config), and returns the live `credential_setup_checklist`.

#### `check_plugin_updates`
- **Phase:** 5+
- **Arguments:** `force: StrictBool = False`
- **Output (`structuredContent`):**
  - Strictly read-only GitHub Releases update check (`24h` cached via `${PLUGIN_DATA}/update_state.json` + `If-None-Match` ETag unless `force=True`).
  - Returns `current_version`, `running_version`, `install_mode` (`release_managed` | `git_checkout` | `marketplace_readonly` | `unknown`), `can_self_update`, `auto_check_updates`, `latest_version`, `update_available`, `release_url`, `release_notes`, `pending_restart_version`, and `should_auto_check`.

#### `update_plugin`
- **Phase:** 5+
- **Arguments:** `confirm: StrictBool = False`, `target_version: str | None = None`
- **Output (`structuredContent`):**
  - Gated by `force_ask` in `hooks/readonly_guard.py`; requires `confirm=True` (returns a zero-network dry-check payload when `confirm=False`) and refuses while an active financial sync is running.
  - In `release_managed` mode, downloads & SHA-256-verifies `financial-planner-vX.Y.Z-plugin.zip` against `SHA256SUMS.txt`, validates zip-slip/symlink/CSP integrity, and atomically updates `${PLUGIN_ROOT}` with rollback on failure; in `git_checkout` mode, requires clean `main`, runs `git pull --ff-only`, and refreshes `dashboard.html` via local Vite or SHA-256-verified release HTML; in `marketplace_readonly` mode, returns advisory status without writing. Never touches `${PLUGIN_DATA}/ledger.db`, `profile.yaml`, `imports/`, `backups/`, or OS Keyring.

#### `analyze_portfolio_performance`
- **Phase:** 2
- **Arguments:** `timeframe: Literal["1M","3M","YTD","1Y","3Y","5Y","ALL"] = "1Y"`, `benchmarks: list[str] | None = None`, `currency: str = "USD"`, `risk_free_rate: float = 0.04`, `custom_benchmark: dict[str, float] | None = None`
- **Output (`structuredContent`):**
  - TWR, XIRR, CAGR, Volatility, Sharpe, Sortino, Max Drawdown, Alpha/Beta/Correlation vs. benchmarks (`^GSPC`, `^NDX`, `VT`, `VGK`, `AGG`, `60/40`, custom).
  - Growth-of-10k series, underwater drawdown, and Portfolio X-Ray (MER, yield, currency/geo/sector/concentration).

#### `analyze_tax_loss_harvesting`
- **Phase:** 3
- **Arguments:** `min_loss_usd: float = 500.0`, `min_loss_pct: float = 5.0`, `tax_residency_pack: str | None = None`
- **Output (`structuredContent`):**
  - Harvestable taxable lots, US IRS §1091 ±30d cross-account wash-sale flags (including IRA/Roth permanent disallowance risk per Rev. Rul. 2008-5), Spain ±2 calendar months anti-application flags, safe clearance dates, swap-pair ETF suggestions, estimated tax savings, and CPA disclaimer.

#### `simulate_tax_plan`
- **Phase:** 3
- **Arguments:** `tax_year: int | None = None`, `roth_conversion_usd: float = 0.0`, `gain_harvest_target_usd: float = 0.0`, `tax_residency_pack: str | None = None`
- **Output (`structuredContent`):**
  - YTD realized ST/LT gains, dividend/interest/tax-withheld & ingested 1099/1098 totals, appreciated LT gain-harvest candidates, multi-year Roth conversion ladder to RMD age, asset location audit, FBAR/PFIC/Modelo 720 cross-border watchpoints, and CPA disclaimer.

#### `analyze_spending`
- **Phase:** 4
- **Arguments:** `start_date: str | None = None`, `end_date: str | None = None`, `currency: str = "USD"`, `include_pending: bool = False`
- **Output (`structuredContent`):**
  - Multi-currency checking + credit card spend by category & currency, monthly income vs. spend trend, internal transfer/FX count & volume excluded, rental-linked `property_expense`/`rent` cash-flow exclusion counters (`rental_cashflow_excluded_count`, `rental_expenses_excluded_usd/eur`, `rental_income_excluded_usd/eur`), recurring charges list, monthly burn rate, and savings rate (`null` if zero income).
  - Full-window `uncategorized_summary`, ranked `uncategorized_groups`, `available_categories`, `available_properties`, `sold_properties`, top 25 recent transactions (`transaction_limit=25` for 1 MiB cap), and advisory disclaimer.

#### `get_real_estate_summary`
- **Phase:** 5
- **Arguments:** `property_id: str | None = None`, `currency: str = "USD"`, `period: str = "TTM"`
- **Output (`structuredContent`):**
  - Primary residence equity/carrying-cost/payoff cards (strictly excluded from rental NOI) + Managed/Self-Managed rental NOI, Cap Rate, ROE, Total Return ROE, LTV, and DSCR.
  - Period filter (`TTM`/`YTD`/`YYYY`/`ALL`), `available_years`, enriched 1-to-many `portals`, `sold_properties`, non-double-counting `expense_breakdown` & `cost_sources`, multi-year `annual_history`/`portfolio_annual_history`, mortgage amortization payoff dates, `recent_ledger_entries`, `bank_reconciliation`, and clickable Google Drive source PDF provenance + checksum status.

#### `manage_real_estate_asset`
- **Phase:** 5+
- **Arguments:** `action: Literal["upsert_property","upsert_mortgage","upsert_portal","record_ledger_entries"]`, `payload: dict`
- **Output (`structuredContent`):**
  - Strictly local SQLite upsert for properties (roles, aliases, cost responsibility flags), mortgages (masked `loan_suffix`, escrow metadata, portal link), 1-to-many real estate portals (PM/Mortgage/HOA), and verified HOA/mortgage/direct ledger entries; refreshes Net Worth snapshots on property/mortgage changes.
  - `upsert_property` accepts a strict-boolean `active` with the same meaning as in `app_upsert_property`.

#### `simulate_working_years_plan`
- **Phase:** 5
- **Arguments:** `monthly_surplus_usd: float`, `horizon_years: int = 10`, `extra_mortgage_usd: float = 0.0`
- **Output (`structuredContent`):**
  - Monthly surplus priority waterfall, highest-APR mortgage paydown vs. invest comparison, read-only RSU / single-stock diversification schedule, FI & Coast-FI targets with rental cash-flow offsets, and annual portfolio trajectory.

#### `simulate_retirement_drawdown`
- **Phase:** 5
- **Arguments:** `retirement_age: int | None = None`, `life_expectancy: int | None = None`, `annual_spend: float | None = None`, `annual_spend_currency: Literal["USD","EUR","GBP","CHF","JPY"] | None = None`, `annual_spend_usd: float | None = None` (deprecated fallback), `annual_spend_eur: float | None = None` (deprecated fallback), `strategy: Literal["fixed_real","guardrails","vpw"] = "guardrails"`, `runs: int = 2000`, `seed: int = 42`, `fx_stress_pct: float = 0.0`
- **Output (`structuredContent`):**
  - Seeded Monte Carlo success probability (omitted args default to `profile.planning_assumptions`), 10/25/50/75/90 percentile fan trajectories, 4 historical sequence stress tests (1966/2000/2008/2022), mortgage payoff inflection events, and yearly cash-flow bridge (with rental NOI step-ups, pensions, and age-73 RMDs).

### 2.2 App-Only Tools (`meta={"ui": {"visibility": ["app"]}}`)

Hidden from the LLM; invoked exclusively by the React MCP App via `app.callServerTool()`:

#### `app_get_dashboard_state`
- **Signature:** `app_get_dashboard_state(tab: str, currency: str, filters: dict)`
- **Behavior:**
  - Returns full chart/table payload for the active tab without consuming LLM context tokens.
  - Reloads live `${PLUGIN_DATA}/profile.yaml` if modified externally (atomically under `_profile_lock`, rejecting empty/truncated writes, syncing changed `allocation_targets` to SQLite, and surfacing optional `profile_reload_warning` on syntax/schema errors).
  - Includes `server_api_version` (`15`) + sorted `server_app_tools` so the UI can detect stale running server binaries.
  - Per-tab payloads:
    - `accounts`: accepts optional `group` in `all`/`brokers`/`retirement`/`banks`/`debt` (default `all`), `institution_id`, strict-boolean `include_holdings` (default `True`), and strict-boolean `include_zero_balance` (default `True`); returns `accounts_overview` with `holdings_limit_per_account=None` (unlimited holdings for the UI) plus `ticker_categories` and `available_categories`.
    - `allocation`: returns `rebalancing` plus `ticker_categories` and `available_categories`.
    - `connections`: includes `backups_dir`, `current_schema_version`, `plugin_update`, `backups`, `credential_setup_checklist`, and `credential_setup_summary`.
    - `tax`: accepts `min_loss_usd`, `min_loss_pct`, `tax_residency_pack`, `roth_conversion_usd`, `gain_harvest_target_usd`, `tax_year`; returns `tlh` + `tax_plan`.
    - `spending`: accepts `window` in `30D`/`90D`/`6M`/`12M`/`ALL` or explicit `start_date`/`end_date`, `include_pending`, and optional server-side `category` filter; returns `spending` with `transaction_limit=250`, full-window `uncategorized_summary`, `uncategorized_groups`, `available_categories`, `available_properties`, and `sold_properties`.
    - `real_estate`: accepts `period` in `TTM`/`YTD`/`YYYY`/`ALL`; returns `real_estate`.
    - `planning`: accepts accumulation & drawdown filter parameters; returns both `accumulation` and `drawdown`.

#### `app_update_account`
- **Signature:** `app_update_account(account_id: str, display_name: str | None = None, account_type: AccountType | None = None, tax_bucket: TaxBucket | None = None, institution_id: str | None = None, include_in_net_worth: bool | None = None, reset_overrides: bool = False, currency: str | None = None)`
- **Behavior:**
  - Applies sync-safe inline account metadata overrides from the **Accounts & Holdings** tab inside an atomic `BEGIN IMMEDIATE` transaction (`update_account_metadata`).
  - Strictly validates `AccountType` / `TaxBucket` enum values (emitting JSON Schema `"enum"` constraints), `StrictBool` boolean flags, trimmed non-control `display_name` (`<= 80` chars; `""` clears to `NULL`), and existing non-`market_data_global` `institution_id`.
  - Sets `account_type_locked = 1` / `institution_locked = 1` as modified, preserving `origin_institution_id` before reassigning `institution_id`; when `reset_overrides=True`, restores `origin_institution_id` (recreating `"statement_imports"` only when restoring to it without an explicit replacement `institution_id`, or retaining `institution_locked = 1` if another origin institution was deleted or a legacy migrated locked row has `origin_institution_id IS NULL`).
  - Refreshes today's `net_worth_snapshots` row, masks `external_id` on the returned `account`, and returns `{status: "ok", account, accounts_overview, net_worth}` (with `holdings_limit_per_account=None` for the UI) so both **Accounts** and **Overview** update in one round-trip.

#### `app_set_ticker_category`
- **Signature:** `app_set_ticker_category(ticker: str, category: str | None = None, reset_to_auto: StrictBool = False, currency: str | None = None, allocation_filters: dict[str, Any] | None = None)`
- **Behavior:**
  - Sets or resets a sync-safe ticker category override in `ticker_categories` from the **Accounts** or **Allocation** tab, strictly validating `StrictBool` `reset_to_auto` and `currency` (`USD`/`EUR`/`GBP`/`CHF`/`JPY` or `None`).
  - When `reset_to_auto=True`, deletes the override and immediately reclassifies matching latest holdings via `delete_ticker_category(ticker, reclassify=True)`; otherwise validates `category` (`validate_investment_category_label(..., allow_uncategorized=False)`) and persists via `set_ticker_category(ticker, category, source="user")`.
  - Returns `{status: "ok", mapping, accounts_overview, rebalancing, ticker_categories, available_categories}` (with `holdings_limit_per_account=None`) so both **Accounts** and **Allocation** refresh atomically in one round-trip.

#### `app_import_ticker_categories`
- **Signature:** `app_import_ticker_categories(mappings: list[dict[str, str]] | None = None, raw_text: str | None = None, apply_auto_reclassify: StrictBool = False, currency: str | None = None, allocation_filters: dict[str, Any] | None = None)`
- **Behavior:**
  - Validates and bulk-imports ticker → category overrides from structured `mappings` and/or copy-pasted TSV/CSV `raw_text` (`<= 256 KB`, up to `1,000` mappings, strict `StrictBool` `apply_auto_reclassify`, keeping custom-category casing consistent across the batch).
  - Parses text via `parse_ticker_category_text(...)`, persists atomically via `bulk_upsert_ticker_categories(..., source="csv_import")`, and optionally runs `reclassify_unlocked_holdings()` when `apply_auto_reclassify=True`.
  - Returns `{status: "ok", imported_count, holdings_updated, skipped_rows, warnings, reclassified_count, accounts_overview, rebalancing, ticker_categories, available_categories}`.

#### `app_reclassify_holdings`
- **Signature:** `app_reclassify_holdings(currency: str | None = None, allocation_filters: dict[str, Any] | None = None)`
- **Behavior:**
  - Runs `reclassify_unlocked_holdings()` across all latest active holdings (applying `ticker_categories` overrides where locked and re-inferring unlocked holdings via the expanded `asset_classification.py` taxonomy).
  - Returns `{status: "ok", updated_count, unchanged_count, locked_count, changes, accounts_overview, rebalancing, ticker_categories, available_categories}`.

#### `app_save_profile_settings`
- **Signature:** `app_save_profile_settings(section: str, payload: dict)`
- **Behavior:**
  - Persists edits from the **Settings & Assumptions** modal dialog (`SettingsDialog.tsx`), **Connections** tab (`PluginUpdatesCard.tsx`), or **Allocation** tab eagerly to `${PLUGIN_DATA}/profile.yaml` and SQLite.
  - Supports `section` values: `general`, `planning_assumptions`, `allocation_targets`, `swap_pairs`, and `country_groups`.
  - For `section="general"`, validates `base_currency` / `secondary_currency` (`USD`/`EUR`/`GBP`/`CHF`/`JPY`), `tax_residency_pack` (`US`/`ES`/`US_ES`/`EU_GENERIC`), `ip_preflight_enabled` (strict boolean), `auto_check_updates` (strict boolean), and `default_sync_cadence_hours` (`1..720`, updating institutions still on the previous default cadence and used as the default for newly created institutions).
  - For `section="planning_assumptions"`, merges and validates `PlanningAssumptions` (including optional ISO `birth_date` dynamically computing `effective_current_age()`, syncing `current_age` when `birth_date` is set, rejecting non-finite/boolean numbers, and enforcing `effective_age <= retirement_age < life_expectancy`).
  - For `section="swap_pairs"`, validates `payload.pairs` (up to 200 uppercase tickers, each with 1–20 unique non-self replacement tickers).
  - For `section="country_groups"`, validates `payload.groups` (up to 50 uppercase group codes, non-empty labels, 2-letter ISO `expected_ip_countries`, preserving required `GLOBAL` with empty IP list and rejecting removal/renaming of any group code still referenced by configured institutions or property portals).
  - For `section="allocation_targets"`, validates every target's `category` via `validate_investment_category_label(..., allow_uncategorized=False)` (rejecting blank, `> 80` chars, control characters, reserved sentinels, and case-insensitive duplicate categories), validates `preferred_ticker` for control characters before trimming (blank → `None`), and checks finite bounds (`target_pct` `0..100`, `drift_band_abs_pct` `0..50`, `drift_band_rel_pct` `0..200`).
  - Unconditionally syncs validated `allocation_targets` into SQLite via `replace_allocation_targets()` strictly inside `mutate_active_profile(..., force_sync_targets=True)` under `_profile_lock` (preventing concurrent-save SQLite races and `profile.yaml` ↔ SQLite divergence).
  - Returns `{status: "saved", section, profile}` (plus `rebalancing`, `available_categories`, and `ticker_categories` when `section="allocation_targets"`).

#### `app_add_gdrive_folder` & `app_remove_gdrive_folder`
- **Signatures:**
  - `app_add_gdrive_folder(folder_url_or_id: str, label: str, parser_hint: str, recursive: bool)` — Registers a linked Google Drive statement folder privately in `${PLUGIN_DATA}/profile.yaml`.
  - `app_remove_gdrive_folder(folder_id: str)` — Unlinks a Google Drive folder from `profile.yaml`.

#### `app_add_institution`, `app_toggle_institution`, & `app_delete_institution`
- **Signatures:**
  - `app_add_institution(payload: dict)`
  - `app_toggle_institution(institution_id: str, enabled: bool)`
  - `app_delete_institution(institution_id: str, delete_credentials: bool = False)`
- **Behavior:**
  - Manages linked broker/bank/portal institutions inside atomic `BEGIN IMMEDIATE` transactions.
  - Supports create/update with optional `mode: "create" | "update"`, connector-type immutability on existing rows, per-connector config key allowlisting and type validation, reserved shared keyring slug protection for `enable_banking`/`plaid`/`gdrive_oauth`, server-side config merging, and legacy `config.session_id` keyring migration.
  - Supports enable/disable and delete with cascaded account cleanup, `dedup_group` primary promotion, built-in `market_data_global` protection, pre-commit `<slug>:session_id` cleanup, and opt-in standard OS Keyring secret removal.

#### `app_enable_banking_list_aspsps`, `app_enable_banking_start_auth`, & `app_enable_banking_complete_auth`
- **Signatures:**
  - `app_enable_banking_list_aspsps(country: str = "ES", institution_id: str | None = None)`
  - `app_enable_banking_start_auth(...)`
  - `app_enable_banking_complete_auth(institution_id: str, callback_url_or_code: str)`
- **Behavior:**
  - Strictly read-only Enable Banking AIS bank discovery (`GET /aspsps`, host-pinned to `api.enablebanking.com`).
  - SCA consent initiation (`POST /auth`) with bank max-consent clamping, `psu_types` check, and mode-scoped server-side CSRF `state` + `valid_until` tracking.
  - Session exchange (`POST /sessions`) strictly requiring the full redirect URL with `code` and verified CSRF `state` via two-phase in-flight leasing so transient 5xx/timeouts remain retryable while blocking replay, normalizing `consent_expires_at` to UTC, persisting `session_id` directly in OS Keyring, and resetting `needs_consent` sync state.

#### `app_robinhood_start_auth` & `app_robinhood_complete_auth`
- **Signatures:**
  - `app_robinhood_start_auth(institution_id: str, redirect_url: str | None = None)`
  - `app_robinhood_complete_auth(institution_id: str, callback_url: str)`
- **Behavior:**
  - Strictly read-only Robinhood Official MCP OAuth 2.1 PKCE (`S256`) + RFC 7591 Dynamic Client Registration handshake (host-pinned to `agent.robinhood.com`, `robinhood.com`, `api.robinhood.com`).
  - Validates loopback `redirect_uri`, reuses registered `client_id` when redirect matches, and tracks mode-scoped PKCE verifier + CSRF `state` + RFC 9207 `issuer` with two-phase in-flight leasing so transient 429/5xx/network failures remain retryable while blocking replay.
  - Persists `oauth_token_json` + `client_id` directly in OS Keyring and resets `needs_consent` sync state without returning any secret tokens to the UI or LLM.

#### `app_plaid_start_link` & `app_plaid_complete_link`
- **Signatures:**
  - `app_plaid_start_link(institution_id: str, environment: str | None = None, update_mode: bool = False, country_codes: list[str] | None = None)`
  - `app_plaid_complete_link(institution_id: str, public_token: str | None = None)`
- **Behavior:**
  - Strictly read-only Plaid Hosted Link handshake (host-pinned to `production.plaid.com` / `sandbox.plaid.com` and `https://hosted.plaid.com` / `*.plaid.com`), resolving shared `plaid:client_id` + `plaid:secret`/`plaid:sandbox_secret` with per-institution overrides.
  - Supports both new bank linking with `optional_products` fallback and **Update Mode** login repair without consuming another slot of Plaid's 10-Item free Trial cap.
  - Tracks mode-scoped pending `link_token` leases so unfinished/transient polls remain retryable, exchanges `public_token` via `/item/public_token/exchange` into OS Keyring `<inst_id>:access_token`, resets `transactions_cursor` when a new Item replaces a prior Item, and clears `needs_consent` sync state without returning any secret tokens to the UI or LLM.
  - Both completion paths (Hosted Link poll and manual `public_token`) apply one config transition, `tools.auth_flows._apply_plaid_link_to_config`. The Item counts as changed when Plaid returns no `item_id`, a different one, or the environment changed. A changed Item drops `transactions_cursor`, `pending_residual_cash_reconcile`, any stored `plaid_item_id` when Plaid returned none, and the stored bank name (unless Plaid just reported one), and clears `last_synced_at`, `last_sync_status`, and `last_sync_error`; an unchanged Item preserves `last_synced_at` and non-`needs_consent` sync errors while clearing only a stale `needs_consent` status/error. An environment change also drops a canonical Plaid `api_base_url`.

#### `app_store_credential`
- **Signature:** `app_store_credential(connector_id: str, field: str, value: str)`
- **Behavior:** Writes a user-entered API key/token directly into OS Keyring (never passed through the LLM!).

#### `app_update_category_rule`
- **Signature:** `app_update_category_rule(pattern: str, category: str, tx_type: str | None = None, rule_id: int | None = None, priority: int | None = None, enabled: bool = True, property_id: str | None = None)`
- **Behavior:**
  - Creates or edits a spending categorization rule Unicode case-insensitively (`casefold()`) from the Spending tab.
  - Strictly validates 64-bit `StrictInt` IDs, `StrictBool`, multiplicative ReDoS-safe regex syntax, canonical non-reserved category label rejecting `'Uncategorized'` / `'__custom__'`, priority `1..10000` (preserving existing priority when omitted on upsert), allowed banking `tx_type`, and optional `property_id` of an existing property, active or sold, for `property_expense`/`rent` rules.
  - Resets stale non-locked primary matches (including any deduplicated legacy rows) when an enabled rule changes, and immediately runs `apply_categorization_and_dedup` inside `BEGIN IMMEDIATE`.

#### `app_delete_category_rule`
- **Signature:** `app_delete_category_rule(rule_id: int, recategorize: bool = True)`
- **Behavior:**
  - Deletes a category rule atomically (validating positive 64-bit `StrictInt` and `StrictBool`).
  - When `recategorize=True` on an enabled rule, resets non-locked matching primary banking rows and re-runs `apply_categorization_and_dedup` so lower-priority rules or built-in fallbacks reclaim them without touching manual overrides, shadow/brokerage rows, paired internal transfers, or pending `tx_type`.

#### `app_categorize_transactions`
- **Signature:** `app_categorize_transactions(transaction_ids: list[int], category: str, tx_type: str | None = None, lock: bool = True, property_id: str | None = None)`
- **Behavior:**
  - Directly categorizes one or up to 500 banking transactions (validating positive 64-bit `StrictInt`s, `StrictBool`, and optional `property_id` of an existing property, active or sold, for `property_expense`/`rent` tagging).
  - Strictly rejects brokerage accounts, `buy`/`sell`/`dividend`/`interest` rows, reserved `'__custom__'`, and locked `'Uncategorized'`, preserving `pending` and paired `is_internal_transfer` `tx_type` with explicit skip counts.
  - Sets `category_locked = 1` on manual overrides (clearing stale `property_id`/`is_recurring` as appropriate) so future syncs/rules preserve them, or unlocks (`lock=False`, `category="Uncategorized"`) resetting non-spend/income `tx_type` (while preserving positive credit-card refunds on `spend`) and re-running automatic categorization.

#### `app_preview_category_rule`
- **Signature:** `app_preview_category_rule(pattern: str, window: str | None = None, start_date: str | None = None, end_date: str | None = None, include_pending: bool = False)`
- **Behavior:** Read-only dry run compiling `pattern` with Python `re` across primary banking transactions in the active window, returning `valid`, `error`, `match_count`, `uncategorized_match_count`, `already_categorized_match_count`, `locked_match_count`, and up to 5 sample rows.

#### `app_list_backups`
- **Signature:** `app_list_backups()`
- **Behavior:** Lists saved `.zip` / `.db` backup files in `${PLUGIN_DATA}/backups/` and top-level `imports/` (newest 50 user backups plus up to 5 pre-import safety snapshots), returning `backups_dir`, `current_schema_version`, `max_upload_bytes` (`5 MiB`), `backups`, and live `credential_setup_checklist`.

#### `app_export_backup`
- **Signature:** `app_export_backup(scope: Literal["full","connections_config"] = "full", label: str | None = None, include_encrypted_credentials: StrictBool = False, passphrase: str | None = None)`
- **Behavior:** Exports a portable `.zip` backup directly from the Connections tab UI, optionally bundling `credentials.enc` (`Scrypt + AES-256-GCM`) strictly outside LLM context (never returning secret values or passphrases).

#### `app_inspect_backup`
- **Signature:** `app_inspect_backup(backup_path: str | None = None, archive_base64: str | None = None, filename: str | None = None)`
- **Behavior:** Read-only inspection of either a disk backup inside `backups/`/`imports/` or a UI-uploaded `.zip`/`.db` file (`<= 5 MiB` raw), returning schema upgrade steps, warnings, encrypted-key summary, and live `credential_setup_checklist`.

#### `app_import_backup`
- **Signature:** `app_import_backup(backup_path: str | None = None, archive_base64: str | None = None, filename: str | None = None, import_mode: Literal["full","connections_only"] = "full", passphrase: str | None = None, overwrite_existing_credentials: StrictBool = False, allow_demo_into_live: StrictBool = False, credentials_only: StrictBool = False)`
- **Behavior:** Imports a `.zip` backup or raw legacy `.db` (auto-upgrading `v0`..`v6` → `v7` with automatic `pre-import-*.zip` safety backup), optionally decrypting & restoring `credentials.enc` directly into OS Keyring (or unlocking keys only when `credentials_only=True`), and returning refreshed `connections`, `backups`, and live `credential_setup_checklist`.

#### `app_upsert_property` & `app_delete_property`
- **Signatures:**
  - `app_upsert_property(payload: dict, currency: str | None = None, period: str = "TTM")`
  - `app_delete_property(property_id: str, currency: str | None = None, period: str = "TTM")`
- **Behavior:** Creates, edits, or deletes a primary or rental property from the Real Estate tab, refreshing Net Worth snapshots and returning updated `{real_estate, net_worth}` in one round-trip.
  - `payload.active` (strict boolean) marks a property as sold (`false`) or reactivates it (`true`). `{"id": ..., "active": false}` alone is enough for an existing property.
  - Omitting `active` creates an active property, or keeps the stored state on an edit, so editing a sold property never returns it to Net Worth.

#### `app_upsert_mortgage` & `app_delete_mortgage`
- **Signatures:**
  - `app_upsert_mortgage(payload: dict, currency: str | None = None, period: str = "TTM")`
  - `app_delete_mortgage(mortgage_id: str, currency: str | None = None, period: str = "TTM")`
- **Behavior:** Creates, edits, or deletes a mortgage (with masked `loan_suffix`, escrow metadata, and optional `portal_id` link), refreshing Net Worth snapshots and returning `{real_estate, net_worth}`.

#### `app_upsert_property_portal` & `app_delete_property_portal`
- **Signatures:**
  - `app_upsert_property_portal(payload: dict, currency: str | None = None, period: str = "TTM")`
  - `app_delete_property_portal(portal_id: str, currency: str | None = None, period: str = "TTM")`
- **Behavior:** Creates, edits (including 1-to-many `linked_property_ids` assignment for Property Manager and HOA portals, which leaves sold properties' links untouched), or deletes a real estate portal (unlinking properties/mortgages cleanly) and returns `{real_estate, net_worth}`.

#### `app_upsert_property_ledger_entry` & `app_delete_property_ledger_entry`
- **Signatures:**
  - `app_upsert_property_ledger_entry(payload: dict, currency: str | None = None, period: str = "TTM")`
  - `app_delete_property_ledger_entry(entry_id: int, currency: str | None = None, period: str = "TTM")`
- **Behavior:** Records or deletes observed mortgage payment, HOA dues/assessment, or direct property expense entries from the Real Estate tab, refreshes reconstructed history when present, and returns refreshed `{real_estate, net_worth}`.

#### `app_rebuild_net_worth_history`
- **Signature:** `app_rebuild_net_worth_history(start_date: str = "2020-01-01", fetch_market_history: StrictBool = True, overwrite_bootstrap: StrictBool = False, currency: str | None = None)`
- **Behavior:** Invoked by the Overview tab's **Rebuild History** button; fetches optional GLOBAL historical market prices/FX (skipped in Demo Mode), runs `rebuild_net_worth_history()`, and returns `{status, rebuild_report, net_worth}`.

#### `app_upsert_balance_checkpoint`
- **Signature:** `app_upsert_balance_checkpoint(account_id: str, as_of_date: str, total_local: float, currency: str | None = None, display_currency: str | None = None, source: str = "manual_checkpoint")`
- **Behavior:** Records a single verified historical account balance checkpoint from the Overview tab's **History Coverage & Gaps** panel, triggers offline `maybe_refresh_reconstructed_history()`, and returns `{status, net_worth}`.

#### `app_list_ingested_documents`
- **Signature:** `app_list_ingested_documents(status: Literal["all","needs_review","parsed","ignored"] = "needs_review", limit: StrictInt = 100, offset: StrictInt = 0)`
- **Behavior:** Paginated document list for the Connections tab's statement review queue (`IngestedDocumentsCard.tsx`), returning `{status_filter, status_counts, total, limit, offset, documents}`.

#### `app_get_ingested_document_preview`
- **Signature:** `app_get_ingested_document_preview(document_id: StrictInt)`
- **Behavior:** Returns sanitized metadata, `extracted_summary`, and bounded redacted `raw_preview_text` (up to `8,000` chars with `preview_truncated`) for inline inspection in the Connections tab.

#### `app_update_ingested_documents_status`
- **Signature:** `app_update_ingested_documents_status(document_ids: list[StrictInt], action: Literal["ignore","restore"])`
- **Behavior:** Dismisses `needs_review` documents (`ignore`) or restores `ignored` documents (`restore`) from the Connections tab UI without altering `parsed` records.

#### `app_check_plugin_updates`
- **Signature:** `app_check_plugin_updates(force: StrictBool = False)`
- **Behavior:** App-only counterpart to `check_plugin_updates`; powers both the **Check for Updates** button (`force=True`) and the non-blocking 24h background check (`force=False`, enabled by default in Live Mode and toggleable off in Connections) in `App.tsx`, returning `{status: "ok", plugin_update}`.

#### `app_install_plugin_update`
- **Signature:** `app_install_plugin_update(target_version: str | None = None)`
- **Behavior:** App-only counterpart to `update_plugin` (also listed in `LOCAL_FORCE_ASK_TOOLS` to protect against LLM invocation); invoked after two-step inline confirmation in `PluginUpdatesCard.tsx`, returning `{status, install_mode, previous_version, new_version, ui_updated, restart_required, message, plugin_update}`.

## 3. MCP App Frontend Specification (`ui/`)

### 3.1 Host Integration (`ui/src/App.tsx`)
- Uses `@modelcontextprotocol/ext-apps` (`App`, `applyDocumentTheme`, `applyHostStyleVariables`).
- Registers `ontoolinput`, `ontoolresult`, and `onhostcontextchanged` **before** calling `await app.connect()`.
- Applies host theme variables (`--color-background-*`, `--color-text-*`, `--color-border-*`, `--font-sans`) with clean light/dark CSS fallbacks.
- Inspects `app.getHostCapabilities()`:
  - When `message` is supported (`aux_pane` next to chat), shows **"Ask Advisor in Chat"** buttons (`app.sendMessage`) and **"Attach Context"** pills (`app.updateModelContext`).
  - When `message` is absent (`global` full-screen sidebar), hides chat-only action buttons gracefully and shows direct server-tool controls only.
- Uses `app.openLink({ url })` for external OAuth consent URLs, portal login URLs, and clickable Google Drive source-document PDFs.
- **Incomplete Tab-Payload Guard:** Validates every `app_get_dashboard_state` and `open_financial_dashboard` (`ontoolresult`) response against each tab's required payload keys (`EXPECTED_TAB_KEYS`: `overview: [net_worth]`, `accounts: [accounts_overview]`, `allocation: [rebalancing]`, `connections: [connections]`, `analyst: [analyst]`, `tax: [tlh, tax_plan]`, `spending: [spending]`, `real_estate: [real_estate]`, `planning: [accumulation, drawdown]`). Prose-only `ontoolresult` events automatically recover via `app_get_dashboard_state` when `serverTools` is available; when expected keys remain missing or `serverTools` is unavailable, renders a source-tagged `role="alert"` banner with an exact per-action **Retry** button (plus a **Dismiss** button on action errors, preserving unrelated action errors across host updates) and suppresses contradictory empty `"Loading..."` placeholders only for active-tab load/connection failures.
- **Header Version Chip, Update Indicator, Data Refresh, Settings Dialog & Stale-Server Detection:** The top header's left brand group displays `Financial Planner`, the `Read-Only` badge, a static `v<version>` chip (`header-version-badge`, backed by `pluginUpdate.running_version` → server `plugin_version` → Vite build-time `__APP_VERSION__` from `ui/package.json` so it renders immediately on first paint and keeps the `McpApp` client version in lockstep), and — in Live Mode whenever GitHub Releases reports a newer version or an installed update awaits restart — a clickable amber indicator pill (`header-update-badge`: `v<latest> available` or `Restart for v<pending>`) that navigates straight to **Connections** (omitted in Demo Mode where installation is disabled). Both `open_financial_dashboard` and `app_get_dashboard_state` include top-level `plugin_version` and strictly-local zero-network `plugin_update` (via shared `read_local_plugin_update`) so the header chip and the non-blocking 24h ETag-cached background check work across all tabs in both Push and Pull launch modes. The right action group includes a **Refresh** button and a **Settings** gear button (`SettingsDialog.tsx`) beside the dynamic **Base / Secondary Display Currency** toggle pills (`USD ($)`, `EUR (€)`, `GBP (£)`, `CHF`, `JPY (¥)`). Clicking **Settings** opens a native modal `<dialog closedby="any">` (with pointer-bounds light-dismiss fallback) offering 4 sections—**General & Sync** (`base_currency`, `secondary_currency`, `tax_residency_pack`, `ip_preflight_enabled`, `default_sync_cadence_hours`), **Planning & Retirement** (`birth_date` with live age derivation, `current_age`, `retirement_age`, `life_expectancy`, single `annual_spend` + `annual_spend_currency` selector, `withdrawal_strategy`, real equity/bond returns, volatilities, inflation, and Social Security / EU pension inputs), **Tax & Swap Pairs** (`swap_pairs`), and **VPN Country Groups** (`country_groups`)—plus quick-navigation links to **Allocation Targets** and **Google Drive Folders**, backed by `app_save_profile_settings` and a Demo Mode isolation notice. Refresh re-fetches the active tab via `app_get_dashboard_state` (preserving active filters and currency, tracking per-tab load timestamps, using `aria-disabled` + `aria-describedby` to preserve keyboard focus and expose unavailable reasons, guarding against rapid double-clicks, clearing refresh state immediately if superseded by a tab switch or currency toggle, and respecting `prefers-reduced-motion`). Every `open_financial_dashboard` / `app_get_dashboard_state` response and every `callServerTool` failure is checked for UI-newer-than-server skew (`server_api_version < 15`, missing tools in `server_app_tools` including `app_update_account`, the 8 real-estate `app_*` CRUD tools, `app_set_ticker_category`, `app_import_ticker_categories`, `app_reclassify_holdings`, `app_list_backups`, `app_export_backup`, `app_inspect_backup`, `app_import_backup`, `app_rebuild_net_worth_history`, `app_upsert_balance_checkpoint`, `app_check_plugin_updates`, and `app_install_plugin_update`, legacy pre-current full responses lacking `server_api_version`, or runtime missing-tool errors matching local MCP tool names including `get_accounts_overview`, `manage_real_estate_asset`, `export_database_backup`/`inspect_database_backup`/`import_database_backup`, `rebuild_net_worth_history`, `record_account_balance_checkpoints`, `check_plugin_updates`, and `update_plugin`); when detected, an amber `role="alert"` `aria-atomic="true"` **MCP Server Restart Required** banner with **Re-check** and focus-restoring **Dismiss** controls directs the user to restart `financial-planner_planner` in Antigravity MCP Servers settings (or reload the window) and auto-clears once an up-to-date server responds. (Server-newer-than-cached-UI skew is handled by reopening the pane to re-fetch `ui://financial-planner/dashboard.html`.)
- **Data-Mode Reset Path:** Every data-mode change goes through shared `App.tsx` reset helpers so the paths cannot drift:
  - `switchDataMode(target)` backs both **Load Isolated Demo Data** (`load_demo_data({ reset: true })`) and **Switch to Live Ledger** (`switch_data_mode({ mode: "live" })`). After the tool succeeds it clears Planning edits, resets Spending filters, Real Estate and mode-scoped state, sets the mode, and re-fetches the active tab. On failure it shows a mode-specific error banner whose **Retry** re-runs the same switch.
  - `clearModeScopedState(mode)` sets the mode ref, clears the sync session, and drops accounts, rebalancing, ticker and available categories, and the Allocation simulator (`resetAllocationFilters`: zero `cash_only` contribution).
  - `resetSpendingFilters(window?)` keeps the window and pending toggle but drops the `category` filter (a host `tool_result` mode change forces `90D`). `resetRealEstate()` returns the period to `TTM` and drops the loaded summary.
  - A host-pushed `data_mode` change in `applyPayload` uses the same helpers. Backup import calls `resetSpendingFilters`, `resetRealEstate`, `resetAllocationFilters`, and `clearSyncSession` on `full` restores only (leaving `dataModeRef` unchanged); `connections_only` keeps Spending filters, Real Estate period, and Allocation filters, and `credentials_only` leaves tab state untouched.
- **Mutation Response Guard:** Every dashboard mutation handler in `App.tsx` (`app_update_account`, the real-estate `app_*` CRUD tools, `app_set_ticker_category`, `app_import_ticker_categories`, `app_reclassify_holdings`, `app_save_profile_settings` for allocation targets, `app_rebuild_net_worth_history`, and `app_upsert_balance_checkpoint`) shares one guard:
  - `beginMutation(unavailableMessage, currencyOverride?)` throws the handler's own message unless the host is connected with server tools, claims a new request sequence, cancels any manual refresh, and returns a token holding the data mode, request currency, and sequence.
  - `mutationOutcome(token, extraStale?)` classifies the response: `dropped` if the UI unmounted or the data mode changed (ignored, no refetch); `stale` if a newer request, a different display currency, or the extra condition (Real Estate: the period changed) superseded it; otherwise `current`.
  - A `stale` response is discarded and `refetchActiveTabIf(tabs)` reloads the active tab only when it shows affected data: Accounts or Overview for account edits, Real Estate or Overview for real-estate edits, and Accounts or Allocation for category and allocation-target edits. A `current` response is applied, and the active tab is refetched only if the response omitted its payload.
- **Sticky Bottom Expandable Sync Status Drawer (`SyncStatusDrawer.tsx`):** Country-group and single-institution sync orchestration (`sync_sources` with `country` or `institution_ids`) and session state are lifted out of the Connections tab into the `ui/src/hooks/useSyncSession.ts` hook that `App.tsx` calls (App passes in its shared connection, data-mode, currency, active-tab, and tab-fetch refs; the hook returns the drawer state, sync and Browser Sync handlers, and the `clearSyncSession` used by the Data-Mode Reset Path) so clicking any country-group sync button or per-row **Sync** button on the **Connections** tab opens a non-blocking sticky bottom status drawer (`position: sticky; bottom: 0` inside `.fp-shell`) that persists across scrolling and tab switches. While `sync_sources` runs, the drawer renders an animated indeterminate progress bar (respecting `prefers-reduced-motion`), live ticking elapsed timer, VPN pre-flight / Force pills, and an instant preview list of enabled target institutions (`Syncing…`, `Fresh (<24h) · will skip`, `Manual / portal download` / `Manual import` / `Drive statement sync` for non-automated connectors, or `Needs setup`). When `sync_sources` resolves, the active tab is always refreshed via `app_get_dashboard_state` (even if the returned payload is incomplete/missing `results`), and the drawer transitions to a tone-coded summary (`ok`, `info` when all fresh `<24h` / manual-only, `warn` for partial/needs-auth/empty, `danger` for VPN block/errors via a freshly mounted, collapse-invariant `role="alert"`), detected IP pill, final duration, aggregate update totals, and a keyboard-scrollable (`tabIndex={0}`, `aria-busy` scoped to the body rather than the live-region ancestor) per-institution breakdown showing status badges (`Synced`, `Skipped (<24h)`, `Manual`, `Needs Auth`, `VPN Blocked`, `Error`), account/holding/transaction/document counts, warnings, and full-width wrapped errors. Supports Expand/Collapse (`aria-expanded`), Escape collapse/dismiss (stopping propagation only when the drawer handles the key), focus-restoring Dismiss once finished, 1-click **Browser Sync** chat handoff buttons on enabled `browser_fallback` result rows (including `needs_consent`, `vpn_mismatch`, `skipped_fresh`, and `ok`) when `bridge.canMessage` is true (defaulting to an external browser window rather than prefixing `/browser`, with shared re-entrant double-click gating, live↔demo mode-switch cancellation, and inline `role="status"` confirmation), unavailable-tool gating when host `serverTools` are disconnected/disabled, pending-request concurrency gating across `live` ↔ `demo` mode switches (keeping sync buttons disabled until the prior server request settles), and automatic drawer reset on mode switches so cross-mode sync results never leak.

### 3.2 Nine-Tab Layout
1. **Overview (`OverviewTab.tsx`):** KPI strip (Total Net Worth in active USD/EUR toggle, Brokers, Retirement, Cash & Banks, Primary Residence Equity, Rental RE Equity, Total Debt), Stacked Historical Net Worth chart (`recharts`, stacking `Brokers`, `Retirement`, `Cash`, `PrimaryRE`, `RentalRE`) with timeframe window pills (`6M`/`1Y`/`3Y`/`5Y`/`ALL`), **Rebuild History** button (`app_rebuild_net_worth_history`), coverage-aware tooltip (displaying `Brokers`, `Retirement`, `Cash`, `Primary RE`, `Rental RE`, `Total`, per-date `Coverage %`, covered/total accounts & properties, and `reconstructed` badge when partial), footnote naming the last visible snapshot that still combines Brokers & Retirement (rows without `coverage`, such as Sheets imports), and collapsible **History Coverage & Gaps** panel with inline **Add Historical Balance Checkpoint** form (`app_upsert_balance_checkpoint`), Asset Mix donut + compact color-coded inline legend (`Brokers` `#0d9488`, `Retirement` `#ec4899`, `Cash & Liquid` `#3b82f6`, `Primary Residence Equity` `#8b5cf6`, `Rental RE Equity` `#f59e0b`), compact clickable **"Accounts by Institution"** summary card (split into **Brokers**, **Retirement**, and **Banks & Cash** lists displaying institution name, per-group account/holding counts, freshness dot, and group balance in active currency — clicking any institution jumps straight to the **Accounts** tab pre-filtered to that institution and group; a bank row with both bank and debt accounts uses `All` so neither is hidden), Data Freshness banner, and *"Review Net Worth in Chat"* button.
2. **Accounts & Holdings (`AccountsTab.tsx` + shared `TickerCategoryManager.tsx`):** Per-broker, per-retirement, and per-bank explorer positioned 2nd right after Overview:
   - **Top Control Bar:** Group filter pills (`All`, `Brokers`, `Retirement`, `Banks & Cash`, `Debt`), Institution `<select>` (pre-selected on Overview institution click-through alongside the clicked group, which resets to `All` on the next institution change unless the user picked a pill; cleared on mode switch), live search box (matching institution name, account nickname/synced name, last-4 suffix, or holding ticker/security name), `Hide $0 accounts` toggle, `Expand All` / `Collapse All` buttons, **Auto-Categorize** (`app_reclassify_holdings`), **Manage Categories** (toggling collapsible `TickerCategoryManager.tsx`), and capability-gated *"Discuss Accounts in Chat"* button (`bridge.canMessage`).
   - **Shared Ticker Category Manager (`TickerCategoryManager.tsx`):** Reusable collapsible panel available in both **Accounts** and **Allocation** tabs featuring: (a) a Quick Override Form (`Ticker`, `Category` `<select>` with `+ Custom category…` inline input, **Save Override** calling `app_set_ticker_category`); (b) a collapsible **Paste from Spreadsheet (`Setup` Tab)** section accepting copy-pasted TSV/CSV (`Ticker\tCurrency\tCategory` or `Ticker,Category`) with an *"Also auto-categorize remaining unlocked holdings"* toggle, **Import** button (`app_import_ticker_categories`), and inline summary/warning/error alerts; (c) a searchable table of active `ticker_categories` showing Ticker, Category, Source badge (`Manual`, `Sheet Setup`, `CSV Import`), and **Reset to Auto** button; and (d) a 1-click **Auto-Categorize Unlocked Holdings** button.
   - **Summary KPI Strip & Unparsed Statements Banner:** KPI cards for **Brokers** (total, holdings + cash split, broker account & unique ticker counts), **Retirement** (total, holdings + cash split, retirement account & unique ticker counts), **Banks & Cash** (gross cash, net of credit cards, bank & account counts), and **Credit Cards & Loans** (debt total & count), plus an optional banner when `needs_review_documents_count > 0` with one-click **"Review in Connections"** navigation.
   - **Brokers & Retirement Sections (Institution → Sub-Account → Holdings):** Separate expandable sections for **Brokers** (`% of Brokers`) and **Retirement** (`% of Retirement`) sharing one institution/sub-account/holdings renderer (country group badge, freshness pill, account/holding counts, currency pills, USD/EUR total, plus empty-state helper for 0-account institutions) containing sub-account panels (effective name with subtle raw synced name if nicknamed, type & tax-bucket badges, last-4 suffix, `as_of` date, uninvested cash, account total, inline **Edit** button, full **Holdings Table** showing Ticker, Security, inline editable Category, Qty, Price, Value, `% Acct`, `% Portfolio`, Cost Basis / Unrealized P&L, and `Holdings + Cash = Account Total` footer). When `canEdit` is true, each holding's Category cell renders a compact accessible `<select className="fp-select fp-select--compact">` (`aria-label`) listing the current category, `available_categories`, and `+ Custom category…` (opening an inline input + `Save`/`Cancel` supporting `Enter`/`Escape`), shows a subtle lock indicator and accessible **Reset to Auto** icon button whenever `category_locked` is `true`, guards against per-ticker double-clicks, and surfaces inline status/error feedback without collapsing cards (falling back to a read-only badge when `canEdit` is false).
   - **Banks & Cash Section (Bank → Sub-Account Table):** Expandable cards per bank (country badge, freshness pill, account count, native currency subtotals, converted USD/EUR total, `% of Cash`) containing a sub-account table (`Account`, `Type`, `Native Balance`, `Value (USD/EUR)`, `As Of`, `Net Worth Status`, **Edit**).
   - **Inline Sync-Safe Account Edit Form:** Available on both broker and bank sub-accounts to edit custom nickname (`display_name`), `account_type` (auto-syncing default `tax_bucket` on change), `tax_bucket`, parent institution (`institution_id` from `available_institutions`), and `include_in_net_worth`, plus `Save`, `Cancel`, and `Reset Sync Overrides` calling `app_update_account` and refreshing both **Accounts** and **Overview** live with inline error reporting.
3. **Analyst & Benchmarks (`AnalystTab.tsx`):** Timeframe selector (`1M`..`ALL`), multi-select Benchmark toggles (S&P 500, Nasdaq-100, MSCI World, MSCI Europe, 60/40), Growth-of-10k line chart, Underwater Drawdown area chart, Risk KPI grid (TWR, XIRR, CAGR, Sharpe, Sortino, MaxDD, Alpha, Beta, MER), Currency/Sector/Concentration X-Ray.
4. **Allocation & Rebalancing (`AllocationTab.tsx`):**
   - **Top Simulator & Management Bar:** Interactive contribution/withdrawal input, Mode selector (`Cash-Only`, `Tax-Advantaged First`, `Full Tax-Aware`), **Edit Targets**, **Manage Categories** (toggling shared `TickerCategoryManager.tsx`), **Auto-Categorize** (`app_reclassify_holdings`), and capability-gated *"Discuss Rebalance Plan in Chat"* button.
   - **Classification Hint Banner & Inline Target Allocation % Editor:** Displays an actionable hint banner (with 1-click **Auto-Categorize** / **Manage Categories** buttons and a Dismiss control for intentional single-category portfolios) whenever `uncategorized_count > 0` or 100% of a multi-ticker portfolio is collapsed into a single category. Toggling **Edit Targets** (`aria-controls`, focus-restoring on close) opens a collapsible editor hydrating each configured target's `drift_band_abs_pct`, `drift_band_rel_pct`, and `has_target` (preserving configured `0%` targets; `+ Add Target` defaults `2%` / `20%`) with editable rows (`Category`, `Target %`, `Abs Drift %`, `Preferred Ticker`, Remove, with responsive visible field labels at `<= 560px`), quick-add pills for held categories currently without a target, a live Total `%` badge (amber warning when `!= 100%` or invalid + 1-click **Normalize to 100%** helper using Largest Remainder / Hamilton apportionment over `1,000` integer tenths to guarantee an exact `100.0%` sum across 1–100 rows), client-side validation, and **Save Targets** calling `app_save_profile_settings(section="allocation_targets")`.
   - **Multi-Category Chart & Expandable Rebalancing Action Checklist:** Current vs. Target `BarChart` automatically angles and truncates X-axis labels (`angle={-30}`, `textAnchor="end"`, ~18-char `tickFormatter`, increased chart height) when more than 6 categories are present so 10–15+ categories never collide, and passes `Target: null` for untargeted categories (`has_target === false`, with `Tooltip` formatting non-numeric target values as `Unset`) so untargeted bars never look like explicit `0.0%` targets. In the **Read-Only Rebalancing Action Checklist** table, untargeted categories (`has_target === false`) render `Unset` in the `Target %` column and `—` in the `Drift` column (paired with `Hold` and the `No target configured` note, while breached `Hold` rows with no `tax_note` render `Drift outside band (no trade)` instead of `Within band`). Each category row is expandable (`aria-expanded` toggle with holding count pill) to inspect its underlying holdings (`Ticker`, `Security`, `Value`, `% Portfolio`) and recategorize any ticker inline (`app_set_ticker_category`) — immediately syncing `accountsOverview`, `rebalancing`, `tickerCategories`, and `availableCategories` across both tabs in `App.tsx` (and resetting cleanly on `live` ↔ `demo` switches).
5. **Tax & TLH (`TaxTab.tsx`):** Read-only controls (`Min Loss ($)`, `Min Loss (%)`, `Tax Residency Pack`, `Annual Roth Conversion ($)`, `Gain Harvest Target ($)`), 5-KPI summary strip, TLH opportunities table with `Ready`/`US 30d Blocked`/`ES 60d Blocked` badges, safe clearance dates, swap-pair ETF chips, and collapsible conflict rows highlighting IRA/Roth permanent disallowance risk (Rev. Rul. 2008-5); YTD realized ST/LT gains & ingested 1099/1098 statements with `canOpenLinks`-gated source PDF links; Roth conversion ladder & LT gain-harvesting table; asset location audit & FBAR/PFIC/Modelo 720 cross-border watchpoints; capability-gated *"Discuss Tax Plan in Chat"* handoff and CPA disclaimer.
6. **Spending (`SpendingTab.tsx`):** Window selector (`30D`/`90D`/`6M`/`12M`/`ALL`), `Include pending` toggle, capability-gated *"Discuss Spending in Chat"* handoff, 5-KPI summary strip (Monthly Burn Rate USD/EUR, Monthly Income, Savings Rate %, Recurring Monthly Total, Internal/FX Transfers Excluded — plus an excluded rental cash flows subtitle when `rental_cashflow_excluded_count > 0`), prominent **Uncategorized Spending Triage** card (shown whenever uncategorized spend `> 0`, with categorization coverage bar, ranked full-window merchant groups displaying originating connection & account `From:` metadata from `sources`/`accounts`, preset/`+ Custom` category & type pickers, conditional inline **Triage Property** selector populated from `available_properties` and `sold_properties` (labelled `(sold)`) when `tx_type` is `property_expense` or `rent`, 1-click **Save Rule**, **Only These (N)** manual override, **Edit Regex** preserving any selected property, **Filter Uncategorized**, and capability-gated **Suggest Rules in Chat**), Category Spend & Monthly Income vs. Spend `BarChart` panels, Recurring Subscriptions table, Spend by Currency breakdown, clickable Top Categories filter rows, searchable transaction table with server-side **Uncategorized Only** toggle, **Filter by Category** selector, `Show Internal Transfers` toggle, multi-select bulk categorization bar (including a conditional **Bulk Property** selector populated from the same list when `tx_type` is `property_expense` or `rent`, plus linked property badges on tagged transaction rows and a `Rental (Excluded)` badge on rows with `is_rental_excluded`), inline per-row category dropdown (`+ Custom...`, `Manual` unlock toggle, `Transfer`/`Restore` toggle; keeping protected brokerage transfer legs with `can_categorize=false` read-only and excluded from bulk selection), smart-pattern `Create Rule` pre-fill, and upgraded Category Rule Editor & Manager with category `<datalist>` suggestions, conditional **Rule Property** selector (same list, so editing a sold rental's rule keeps its link) for `property_expense`/`rent` rules, **Test** live regex match preview (`app_preview_category_rule`), **Edit** (`rule_id`), and 2-step inline-confirmed **Delete** (`app_delete_category_rule`).
7. **Real Estate (`RealEstateTab.tsx`):** Period selector pills (`TTM`, `YTD`, dynamic `available_years`, `ALL`), inline **Add/Edit Property** and **Add/Edit Real Estate Portal** (1-to-many linked properties for AppFolio/Propertyware/Mortgage/HOA portals with `Open`, capability-gated `Sync Statements`, `Edit`, and 2-step inline `Delete`), 6-card KPI strip (with Total Return ROE including principal paydown), Multi-Year Portfolio BarChart (`>= 2` years), dedicated **Primary Residence** cards (`Primary Residence — Excluded from Rental NOI` badge, equity, carrying cost, inline mortgage CRUD & payoff dates), **Rental Properties** grid (`Managed` vs. `Self-Managed` + cash-flow basis badges, inline Property/Mortgage/HOA-Expense CRUD, transparent `expense_breakdown` + `cost_sources` badges, `bank_reconciliation` cross-check banner, Annual History Schedule E table, clickable `canOpenLinks`-gated Drive source PDFs with `Checksum OK`/`Checksum Mismatch` badges, and Mortgage/HOA/Direct Payment Ledger with inline delete; **Mark as sold** next to a Delete confirmation that warns linked bank transactions return to personal spending), a **Sold Properties** card with inline `Sale Date` (`disposed_date`) + **Save Date** and **Reactivate** (shown when `sold_properties` is non-empty; its slugs are refused by Add Property), capability-gated *"Discuss Real Estate in Chat"*, and disclaimer.
8. **Planning & Drawdown (`PlanningTab.tsx`):** Dual-mode toggle (**Working Years Accumulation** vs. **Retirement Drawdown**), active age / DOB badge and **Edit Assumptions** quick-link to `SettingsDialog`, interactive controls (monthly surplus, horizon, extra mortgage; retirement age, life expectancy, single Annual Spend + Spend Currency selector across `USD`/`EUR`/`GBP`/`CHF`/`JPY`, strategy `fixed_real`/`guardrails`/`vpw`, Monte Carlo runs, FX stress %), Savings Waterfall, Mortgage-vs-Invest NPV card, FI Trajectory `AreaChart`, read-only RSU Diversification table, Monte Carlo Percentile Fan Chart (`p10`–`p90`), Mortgage Payoff Inflection Points callout, Yearly Cash-Flow Bridge stacked `BarChart` (Rental Net + Pensions + Portfolio Withdrawal), 1966/2000/2008/2022 Historical Stress-Test table, and capability-gated *"Discuss Plan in Chat"*.
9. **Connections (`ConnectionsTab.tsx`):**
   - **Country / VPN Sync Bar:** Dynamically displays **Sync &lt;CODE&gt; (&lt;Label&gt;)** buttons only for countries that have at least one configured institution with that `country_group` (plus any in-flight `syncingCountry`), preserving configured `country_groups` order and appending custom ISO 3166-1 alpha-2 codes sorted alphabetically (falling back to the offline ISO country name map in `ui/src/lib/isoCountries.ts`, e.g. `Sync DE (Germany)`), with an IP-country pre-flight indicator, spinning icon + `aria-busy` on the actively syncing group, 24h cache status (`Force Refresh` toggle), a muted empty-state hint when 0 institutions exist, and lifted sync execution feeding the persistent sticky bottom `SyncStatusDrawer`.
   - **Linked Institutions List:** Clickable, accessible column-header sorting (`institutionTableSort.ts`, `aria-sort="ascending" | "descending" | "none"` on `<th>` with native `<button>` headers and active/inactive sort icons; defaults to **Country** ascending [case-insensitive natural order]; supports **Country**, **Institution**, **Connector**, **Status** [attention-first severity order: `error` → `vpn_mismatch` → `needs_consent` → `pending` → `skipped_fresh` → `ok`, sharing `normalizeInstitutionStatus` with the rendered badge], **Freshness / Consent** [urgency & sync-health tiers: consent expired → consent `<14d` → `Never` → stale → within cadence, ordered by expiry/sync timestamp and sharing timestamp/label helpers with the rendered cell], and **Auth** [`Needs Setup` ↔ `Ready`]; **Actions** remains non-sortable). Covers Broker MCPs (IBKR, Robinhood with inline **Authorize OAuth / Re-Authorize** PKCE + DCR panel and unfunded MCP sub-account + Trade Approvals ON safety checklist, Schwab), EU PSD2 (Enable Banking + shared `enable_banking` key readiness badge + 180-day consent bar + inline **Authorize/Renew SCA** panel), US/CA Banks & Cards (SimpleFIN Bridge; **Plaid** + shared `plaid` key readiness badge + inline **Connect Plaid** / **Repair / Re-Link** Hosted Link + Update Mode panel; legacy `teller` rows flagged `Discontinued` and excluded from new-institution selection), Browser-Fallback Portals (with 1-click **Browser Sync** invoking `buildBrowserSyncPrompt` — defaulting to an external browser window without the `/browser` embedded-webview prefix — directly in `aux_pane` chat when `canMessage` is true, or opening an inline copyable browser sync command + VPN reminder + **Open Portal** helper subpanel in `global` full-screen view, plus `canOpenLinks`-gated **Portal** launcher), Google Drive statement rows (`gdrive_folder` **Sync** triggering read-only Drive sync in `aux_pane` or the inline copyable command helper in `global`), per-row **Sync** on enabled automated API/MCP/`market_data` rows (calling `sync_sources({ institution_ids: [id], force })` respecting **Force refresh (<24h)** and updating `SyncStatusDrawer`; omitted on `manual`/`sheets_bootstrap`/discontinued `teller` rows), per-row **Edit**, **Disable/Enable**, and inline-confirmed **Delete** actions (protecting built-in `market_data_global`), and Add/Edit Institution form with a live per-connector **Next Steps to Link** explainer (`institutionGuides.ts` `getInstitutionLinkingGuide`, which derives the shared slug display, country, save-action, reserved-slug warning and US country hint once as a `GuideBase` and dispatches to one builder per connector type in `components/guides/`: `ibkr.ts`, `schwab.ts`, `robinhood.ts`, `enableBanking.ts`, `simplefin.ts`, `plaid.ts`, `teller.ts`, `browserFallback.ts`, `gdriveFolder.ts`, `sheetsBootstrap.ts`, `manual.ts`, `marketData.ts`, and `custom.ts` for any other type, with shared helpers in `shared.ts`) that updates dynamically as the user selects a connector type (`ibkr_flex`, `ibkr_mcp`, `schwab_api`, `schwab_mcp`, `robinhood_mcp`, `enable_banking`, `simplefin`, `plaid`, `browser_fallback`, plus edit-only connector fallbacks including discontinued `teller`) — interpolating the normalized slug, country/VPN group hints (deriving EU sync actions from configured `country_groups`), reserved shared-slug warnings (`enable_banking`/`plaid`/`gdrive_oauth`), live `shared_enable_banking` and `shared_plaid` readiness status (distinguishing unverified `(stored)` vs. verified `(set)` keys), `imports_dir` manual drop path, safety notes, `canOpenLinks`-gated setup portal launchers (surfacing open failures inline inside the guide), and one-click **Pre-fill** OS Keyring shortcuts (which preserve any non-reserved keyring slug when the Add Institution slug is empty/reserved, clear reserved shared slugs like `enable_banking`/`plaid`/`gdrive_oauth` when pre-filling per-institution connectors, safely clear/re-mask secrets when switching to a different non-empty slug or field, and move focus to the next required keyring input) alongside the **Store API Token in OS Keyring** form calling `app_store_credential` (bypassing LLM!). The keyring form provides a structured credential field selector (including `client_id`, `secret`, `sandbox_secret`, `client_secret`, and `*_pem` fields, plus custom field input committed on blur), a show/hide eye toggle (`aria-pressed`, `aria-controls`, `autoComplete="new-password"`, `spellCheck={false}`) on masked secret fields that auto-remasks on field switch (including custom field renames), mode switch, and successful save (while keeping visibility intact on validation/save error so typos can be corrected), and, for `*_pem` fields (`private_key_pem`, `cert_pem`, `key_pem`), supports both pasting multi-line PEM text and selecting a local `.pem`/`.key`/`.crt`/`.txt` file read purely client-side (guards in `ui/src/lib/pem.ts`: capped at 256 KiB, decoding UTF-8 and Windows UTF-16 BOMs strictly, flagging BOM-less UTF-16 and binary/DER files, rejecting empty/whitespace/control-character payloads on both paste and file load, normalizing BOM/CRLF, clearing secrets on masked/plaintext field-boundary commits, warning on encrypted PEM keys or missing matching PEM boundaries, and providing 1-step Undo when a file load replaces pasted text).
   - **Add / Edit Institution Form (`connections/InstitutionForm.tsx` + `connections/useInstitutionForm.ts`):** Slug, display name, connector type, and country / VPN group (the default `US`/`ES`/`GLOBAL` groups plus valid non-`EU` configured `country_groups`, trimmed and uppercased, plus **Other (2-letter ISO code)…** which reveals an auto-uppercased 2-letter ISO 3166-1 alpha-2 input validated offline against all 249 official codes via `ui/src/lib/isoCountries.ts` with a live country-name preview and inline error alert; `EU` is removed from Add Institution and any legacy non-ISO country row (`EU`, `UK`, `LATAM`, etc.) is shown as `Country: <CODE> (Legacy)` only while editing that row (resetting cleanly to `US` if `leaveEditMode` fires after a backup restore); `app_add_institution` enforces the same `GLOBAL` / ISO 3166-1 alpha-2 validation server-side via `server/src/financial_planner/iso_countries.py` while preserving legacy rows on update and `resolve_expected_ip_countries` preserves the legacy `EU` IP-country fallback during VPN pre-flight), then the connector's own fields: the IBKR Flex Query ID or an optional MCP endpoint URL, the Enable Banking bank name, bank country (uppercased as typed), redirect URL, **Transaction History Lookback** select (`Default (90 days)`, `180`, `365`, `730` days, preserving any existing custom numeric value while editing; create sends `tx_lookback_days` as a `Number` when non-default, edit sends `null` to reset to the default), application ID and masked session ID (with `type="password"`, secret-input hardening attributes `autoComplete="new-password"` / `spellCheck={false}` / password-manager ignore flags, and a Show/Hide toggle that auto-remasks on reset, edit start, connector switch, data-mode switch, and successful save), or the Plaid environment. Picking **GLOBAL** turns **Require VPN match** off and disables it, and switching connector clears every connector-specific field and the guide link error. **Save** sends `app_add_institution` with the trimmed slug, name and fields, a blank portal as `null`, `require_vpn_match: false` for `GLOBAL`, and on create every non-blank connector field (Plaid always sends its environment). A row **Edit** (or the checklist **Edit Connection**) prefills the form from the institution's config (legacy `app_id`, uppercased bank country, case-insensitive Plaid environment, blank session ID), locks the slug and connector, focuses the name, closes the delete confirmation and other panels, and clears the tab banner; **Save Changes** sends only the config keys that changed (a new application ID also clears the legacy `app_id`), and **Cancel Edit** restores a blank Add form. A save ignores a blank slug or name and further submits while in flight, clears the tab banner, reports its outcome there, refreshes, and resets the form unless another edit, Cancel Edit, or backup restore started meanwhile. Switching `live` ↔ `demo` or reloading Demo Mode in place (driven authoritatively by `App`'s `dataMode` + monotonic `dataModeResetSeq` on server switch success, even if the follow-up tab refresh fails, while leaving unsaved edits intact when `load_demo_data` itself fails) resets the form, exits edit mode, unlocks submit, and drops late-settling in-flight saves (including `live` → `demo` → `live` ABA round-trips via `saveSeqRef`) and setup-link rejections; while a mode switch is in flight (`modeSwitching`), `InstitutionForm` locks submits and the session-ID reveal toggle, and while an institution save is in flight, the Demo/Live mode buttons are disabled; clicking **Load Isolated Demo Data** or **Switch to Live Ledger** immediately re-masks the session ID even while pending or on error. Deleting the edited institution resets the form; a `full` or `connections_only` backup restore leaves edit mode while keeping non-secret typed values and clearing/re-masking the `session_id` secret (whereas `credentials_only` preserves edit mode and re-masks `session_id`). `InstitutionForm` receives narrowed `canOpenLinks: boolean` and also hosts the **Next Steps to Link** guide described above.
   - **OS Keyring Credential Form (`connections/CredentialForm.tsx` + `connections/useCredentialForm.ts`):** The **Store API Token in OS Keyring (Bypasses LLM)** form. It takes an institution slug, a known field or **Custom field...** (committed trimmed on blur or Enter; a `*_pem` name switches to PEM mode), and a masked secret with a **Show secret** toggle; `*_pem` fields use a PEM textarea with a local `.pem`/`.key`/`.crt`/`.txt` file picker (256 KiB cap, empty / binary / BOM-less UTF-16 / whitespace-only rejection, BOM and CRLF normalization, encrypted-key and missing-marker warnings), **Undo** of a file that replaced earlier text, and **Clear**. A newer file, typing, Clear, Undo, a field switch, or unmount cancels a pending read and drops its late result. **Save to Keyring** requires a slug, field, and non-empty value (UTF-8 size checked), rejects control characters in PEM text, sends the trimmed slug and field and the trimmed (PEM-normalized) value to `app_store_credential`, clears the tab banner, ignores further edits while saving, and refreshes on success. A field switch clears the value and re-masks the secret; renaming the custom field re-masks it and also clears the value when the name moves in or out of PEM mode or a file is loaded; a successful save clears the value and re-masks. `ConnectionsTab.tsx` re-masks it on data-mode switches (including the **Load Isolated Demo Data** / **Switch to Live Ledger** buttons) and calls `handlePreFillKeyring` from the linking guide's **Pre-fill** shortcuts and `prefillCredentialFromChecklist` from the credential checklist's **Pre-fill Keyring** action.
   - **Enable Banking SCA Panel (`connections/EnableBankingAuthPanel.tsx` + `connections/useEnableBankingAuth.ts`):** The inline **Authorize SCA** / **Renew SCA** panel opened from an `enable_banking` row. It opens with the ASPSP country from the row's trimmed, uppercased `config.aspsp_country`, else its country group when that is a two-letter code other than `EU`/`US`/`GLOBAL`, else `ES`; the bank name and redirect URL from `config.aspsp_name` / `config.redirect_url`; and 180 consent days. **Load Banks** calls `app_enable_banking_list_aspsps({ country, institution_id })` (trimmed, uppercased, `ES` when blank) and offers the banks as datalist suggestions, reporting the count under the server-echoed country; editing the country clears the list. Step 1 rejects consent days outside 1-180 without calling the server, then calls `app_enable_banking_start_auth` with the trimmed bank, uppercased country, trimmed redirect URL or `null`, and integer days; the bank login link shows with a `canOpenLinks`-gated **Open Bank Login** button (a failure shows in the tab banner), and the status reports the server's bank name, effective days and consent end date. Step 2 `app_enable_banking_complete_auth` sends the trimmed pasted redirect URL or code; success closes the panel, posts the tab-level status with the authorized account count and consent expiry (`up to 180d` when not returned), and refreshes. The hook owns the panel state, in-flight guards, and per-request sequence counters that drop late responses. `ConnectionsTab.tsx` resets it through one `resetEnableBankingAuthState` when another inline panel opens, on Edit Institution, deletion of its institution, backup/credential imports, or a data-mode change, and focuses its heading when it opens.
   - **Robinhood OAuth Panel (`connections/RobinhoodAuthPanel.tsx` + `connections/useRobinhoodAuth.ts`):** The inline **Authorize OAuth / Re-Authorize** panel opened from a `robinhood_mcp` row: the unfunded MCP sub-account + Trade Approvals ON safety checklist, Step 1 `app_robinhood_start_auth` (redirect URL defaulting to the row's trimmed `config.redirect_url` or `http://localhost:8766/callback`, sent trimmed or `null`) with a `canOpenLinks`-gated **Open Robinhood Login** button and a read-only authorization URL, and Step 2 `app_robinhood_complete_auth` with the pasted callback URL. Success closes the panel, posts the tab-level status naming the uppercased country group, and refreshes. The hook owns the panel state, in-flight guards, and per-step sequence counters that drop late responses; `ConnectionsTab.tsx` still closes the other inline panels (Enable Banking, Plaid, delete confirmation, sync helper) when it opens, resets it when they open, when editing or deleting the target institution, on backup/credential imports, or when the data mode changes, and focuses its heading.
   - **Plaid Hosted Link Panel (`connections/PlaidLinkPanel.tsx` + `connections/usePlaidLink.ts`):** The inline **Connect Plaid** / **Repair / Re-Link** panel opened from a `plaid` row. It opens in the row's trimmed, case-insensitive `config.environment` (`sandbox`, else `production`), with **Repair Login (Update Mode)** checked when the institution already has credentials (shown only then). Step 1 `app_plaid_start_link({ institution_id, environment, update_mode })` returns a `hosted_link_url` (a blank one is an error) shown with a `canOpenLinks`-gated **Open Plaid Link** button, its expiry, and the optional-products-skipped note. Changing the environment clears the link and leaves Update Mode when it moves off the institution's linked environment; turning Update Mode on restores that environment and clears the manual token. Step 2 `app_plaid_complete_link` sends the trimmed optional manual `public_token` (disabled in Update Mode) or `null`, and asks for Step 1 first when neither a link nor a token is present. Success closes the panel, posts the tab-level repair status, or link status (with the bank name and linked-account count when returned), naming the uppercased country group, and refreshes. The hook owns the panel state, in-flight guards that lock both steps, and per-step sequence counters that drop late responses; it follows the live payload, closing the panel when its institution disappears and leaving Update Mode (dropping a pending or generated repair link) when the institution loses its credentials. `ConnectionsTab.tsx` still closes the other inline panels when it opens, resets it when they open, on Edit Institution, deletion of its institution, backup/credential imports, or a data-mode change, and focuses its heading.
   - **Linked Google Drive Folders Panel (`connections/DriveFoldersCard.tsx`):** Add/remove Drive folder URLs/IDs (input trimmed; blank label defaults to `Financial Statements`; always `recursive`), set parser hints (`auto`, `appfolio_pdf`, `propertyware_pdf`, `broker_csv_ofx`, `bank_csv_ofx`, `mortgage_pdf`, `hoa_statement`, `tax_doc_pdf`), and a 1-click **"Sync Drive Statements"** button when the host can message chat. The card owns its form state; the Drive sync-to-chat pending state stays in `ConnectionsTab.tsx` because the per-row Drive **Sync** button shares it.
   - **Recent Ingested Documents & Provenance (`connections/IngestedDocumentsCard.tsx`):** Interactive statement review queue backed by `document_status_counts`, `app_list_ingested_documents`, `app_get_ingested_document_preview`, and `app_update_ingested_documents_status`. Provides status filter pills (`Needs Review`, `All`, `Parsed`, `Ignored`, defaulting to `Needs Review` when pending items exist), client-side filename/source/parser search, pagination, inline redacted preview inspection with a capability-gated **Review in Chat** handoff, single and bulk **Dismiss** (`needs_review` → `ignored`) / **Restore** (`ignored` → `needs_review`) actions, and an **Open** source link when the host can open links; omitted when nothing has been ingested.
   - **Database Backup, Export & Import Panel (`BackupRestoreCard.tsx`):** Two-column export & import workflow inside **Connections** displaying active mode (`Live Ledger` vs. `Demo Mode`), current schema version (`Schema v8`), selectable `backups_dir` path with **Copy Path** helper, expandable live **Current Machine Credential Readiness** table, **Export & Create Backup** form (`Full Database + Connections & Profile` vs. `Connections & Config Only`, optional label, and opt-in passphrase-encrypted `credentials.enc` checkbox with masked passphrase + confirmation inputs auto-cleared after export/mode switch), **Import / Restore Backup** panel (local file picker up to `5 MiB` for `.zip` and legacy `.db` + Saved Local Backups list from `${PLUGIN_DATA}/backups/`), **Inspection Preview** (schema auto-upgrade steps, unsupported-newer-schema block, Demo-into-Live opt-in guard, Live/raw-DB-into-Demo synthetic-data block, Import Mode selector including `Full Restore`, `Connections & Config Only`, and `Unlock Encrypted Keys Only`, inline 2-step confirmation — closing open OAuth/SCA/Plaid auth dialogs across all import modes including `credentials_only`), and actionable **Required Keys Setup Checklist** with 1-click `Pre-fill Keyring`, `Authorize SCA`, `Authorize OAuth`, `Connect Plaid`, and `Edit Connection` shortcuts.
   - **Demo Mode & One-Time Sheets Bootstrap Panel:** Toggle Demo Dataset or launch one-time read-only spreadsheet migration.
   - **Plugin Version & Updates Panel (`PluginUpdatesCard.tsx`):** Displays installed plugin version, install mode (`Managed Release`, `Git Checkout`, `Marketplace Managed`), last-checked timestamp, update/restart status badges, collapsible release notes + `canOpenLinks`-gated GitHub Release link, manual **Check for Updates** (`app_check_plugin_updates`), inline 2-step confirmed **Install Update** (`app_install_plugin_update`) with post-update restart guidance banner, and an **Automatically check for updates every 24h** checkbox (`app_save_profile_settings(section="general", payload={auto_check_updates})`, defaulting to `true` in Live Mode and disabled in Demo Mode; when enabled in Live Mode, `App.tsx` triggers one non-blocking silent `app_check_plugin_updates(force=False)` after render if the 24h cache is stale and shows both the clickable amber header pill and an `aria-hidden` indicator dot on the **Connections** tab when an update or restart is pending).

### 3.3 Shared UI Helpers, Hooks, Primitives & Tab Subdirectories (`ui/src/lib/`, `ui/src/hooks/`, `ui/src/components/`)
- `ui/src/lib/currency.ts` is the zero-import leaf module holding `CurrencyCode`, `FxRatesUsd`, `CurrencyMeta`, `SUPPORTED_CURRENCIES`, `CURRENCY_META`, `DEFAULT_FX_USD_PER_CCY`, and `isCurrencyCode` (re-exported by `ui/src/types.ts` to keep `lib/format.ts` and `types.ts` free of circular initialization).
- `ui/src/lib/format.ts` holds display and input-guard helpers (re-exported from `ui/src/types.ts` for backward compatibility where previously defined there):
  - `formatSignedCurrency`, `resolveCurrencyFxRate`, `convertUsdToDisplay`, and `formatMoney`: convert and format USD amounts into any of the 5 display currencies (`USD`, `EUR`, `GBP`, `CHF`, `JPY`) with finite-positive FX fallback (`DEFAULT_FX_USD_PER_CCY`).
  - `resolveFx(rate, ...fallbacks)`: returns the first finite `> 0` rate across `rate` and any fallback candidates, else `DEFAULT_FX_USD_PER_EUR` (`1.1`, matching the server). Replaces `fx || 1.1`, `fx > 0 ? fx : 1.1`, and multi-candidate chains in `TaxTab`/`PlanningTab`.
  - `formatPct(val, decimals = 1, signed = false)`: renders `—` for `null`, `undefined`, `NaN`, and `±Infinity`, clamps `decimals` (`0..20`), and suppresses `-0.0%` / `+0.0%` rounded-zero sign artifacts.
  - `formatLocalAmount(amount, code, decimals = 0)`: trims/normalizes blank or whitespace codes to `USD`, renders `$`/`€`/`£`/`CHF `/`¥` for supported display currencies (`USD`, `EUR`, `GBP`, `CHF`, `JPY`), otherwise a trailing ISO code, renders `—` for non-finite/nullish amounts, clamps `decimals` (`0..20`, whole yen for `JPY`), and suppresses `-` on rounded-zero values.
  - `resolveFxRates(fxRatesUsd, ...eurFallbacks)`, `formatFxPairLabel(currency, fxRates)`, and `formatCompactCurrency(value, currency)`: build 5-currency USD-per-unit FX maps with deterministic fallbacks matching the server (`DEFAULT_FX_USD_PER_CCY`), format market-convention FX pair labels (`EUR/USD`, `GBP/USD`, `CHF/USD`, `USD/JPY`), and format chart axis ticks across all 5 currencies.
  - `formatBytes(bytes)`: 1024-based `B` / `KB` / `MB` formatting returning `—` for negative or non-finite values and promoting values that round to `1024.0 KB` into `1.00 MB`.
  - `errMsg` and `CONTROL_CHAR_RE`.
- `ui/src/lib/url.ts`, `ui/src/lib/numbers.ts`, and `ui/src/lib/clipboard.ts` provide zero-import leaf helpers for strict HTTP/HTTPS URL validation (`isSafeHttpUrl`, re-exported by `types.ts`), bounded finite numeric form parsing (`parseValidatedNumber`), and sandbox-safe clipboard copying (`copyTextToClipboard`, used by `BackupRestoreCard.tsx`).
- `ui/src/lib/dashboardContract.ts` holds the pure payload and server-compatibility helpers that `App.tsx` uses (re-exporting the previously public helpers for tests; `KNOWN_LOCAL_TOOL_RE` stays module-private):
  - Tab payload contract: `EXPECTED_TAB_KEYS`, `TAB_LABELS`, `isTabId`, `getMissingTabKeys`, `buildIncompletePayloadMessage`, `isPlainObject`, and `extractStructured`.
  - Tab filter arguments: `buildTaxFiltersArg` and `buildSpendingFiltersArg`.
  - Stale-server detection: `EXPECTED_SERVER_API_VERSION`, `REQUIRED_APP_TOOLS`, `KNOWN_LOCAL_TOOL_RE`, `RESTART_SERVER_GUIDANCE`, `extractMissingServerTool`, `buildStaleServerMessage`, and `detectStaleServerPayload`. `server/tests/test_docs_integrity.py` reads the first three from this file's source text.
- `ui/src/lib/pem.ts` holds the client-side credential payload guards used by the Connections tab keyring form (`connections/useCredentialForm.ts`; pure, no network or storage):
  - Limits: `MAX_SECRET_UTF8_BYTES` (256 KiB, also applied to non-PEM secrets on save) and `DISALLOWED_CONTROL_RE` (C0/C1 controls except tab, LF, and CR).
  - Field and text handling: `isPemCredentialField` (`*_pem`) and `normalizePemText` (leading BOM strip, CRLF/CR to LF).
  - `inspectPemBlocks`: linear BEGIN/END scan requiring matching labels and a non-empty body, flagging `ENCRYPTED` labels and `Proc-Type: 4,ENCRYPTED` headers.
  - File bytes: `readFileBytes` (`File.arrayBuffer` with a `FileReader` fallback), `decodePemBytes` (UTF-16LE/BE and UTF-8 BOMs, strict UTF-8), and `looksLikeBomlessUtf16`.
- `ui/src/hooks/useAsyncLifecycle.ts` (`useMountedRef`) and `ui/src/hooks/useChatHandoff.ts` (`useChatHandoff` with live `bridge` ref, synchronous re-entrancy lock, unmount + optional `resetKey` guards, and `errMsg` fallback) share async lifecycle and chat-handoff safety across tabs (`AllocationTab.tsx`, `accounts/InlineAccountEditForm.tsx`).
- `ui/src/components/common/FeedbackBanner.tsx` provides an accessible dismissible banner (`role="alert"` for `danger`, `role="status"` for `warning`/`info`, mapped to `.fp-alert--danger` / `.fp-alert--warn` / `.fp-alert--row`).
- `ui/src/components/LoadingCard.tsx` (`<LoadingCard message="…" />`) is the shared `fp-card` + `fp-muted` placeholder that each of the 9 tabs returns while its required payload(s) are absent (both payloads for Tax and Planning); each tab keeps its own message text.
- Large tabs decompose their pure types, formatting/validation helpers, and focused subcomponents into sibling subdirectories (`ui/src/components/accounts/`, `ui/src/components/connections/`, `ui/src/components/realEstate/`, `ui/src/components/spending/`) while keeping each top-level tab file as the stable public entry point (re-exporting public types for backward compatibility).
- Tabs (including `ConnectionsTab` PEM uploads and `OverviewTab` historical snapshots) and `App.tsx` import formatting helpers from `ui/src/lib/format.ts` instead of keeping private copies. Every EUR display conversion routes through `resolveFx` / `resolveCurrencyFxRate`, so a zero, negative, or non-finite `fx_usd_per_eur` in a payload falls back to `1.1`. Thin local wrappers are allowed when a tab needs different defaults (for example `AnalystTab`'s `fmtPct` is `formatPct(val, 2, signed)`).
