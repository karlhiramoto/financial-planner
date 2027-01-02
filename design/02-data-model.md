# 02 — Data Model, Profile Schema & Demo Fixture Specification

## 1. SQLite Database (`${PLUGIN_DATA}/ledger.db`)

- Engine: SQLite 3 (WAL journal mode, `PRAGMA foreign_keys = ON`).
- Schema version tracked in `schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)` (`CURRENT_SCHEMA_VERSION = 8`):
  - Opening an existing **v1** database idempotently runs `ALTER TABLE transactions ADD COLUMN category_locked INTEGER NOT NULL DEFAULT 0` and creates `idx_transactions_category`.
  - Opening an existing **v2** (or pre-existing **v3** missing the column) database idempotently checks `PRAGMA table_info(accounts)` inside `BEGIN IMMEDIATE` and adds `display_name TEXT`, `account_type_locked INTEGER NOT NULL DEFAULT 0`, `institution_locked INTEGER NOT NULL DEFAULT 0`, and `origin_institution_id TEXT` (plain nullable column, no FK cascade) when missing.
  - Opening an existing **v3** database idempotently executes `CREATE TABLE IF NOT EXISTS ticker_categories (...)` inside `BEGIN IMMEDIATE` and records version `4` in `schema_migrations`.
  - Opening an existing **v4** database idempotently checks `PRAGMA table_info(holdings)` inside `BEGIN IMMEDIATE` and adds `raw_asset_class TEXT` and `source_category TEXT` when missing, recording version `5` in `schema_migrations`.
  - Opening an existing **v5** (or older) database idempotently checks `PRAGMA table_info(properties)` and `PRAGMA table_info(mortgages)` inside `BEGIN IMMEDIATE`, creates `property_portals` and `property_ledger_entries` (+ indexes `idx_prop_ledger_prop_month`, `idx_prop_ledger_prop_date`), and adds v6 columns on `properties` (`pm_portal_id`, `hoa_portal_id`, `hoa_name`, `hoa_billing_frequency`, `hoa_paid_by`, `tax_insurance_paid_by`, `statement_match_aliases_json`) and `mortgages` (`portal_id`, `loan_suffix`, `escrow_balance`, `escrow_includes_tax`, `escrow_includes_insurance`, `active`) when missing, recording version `6` in `schema_migrations`.
  - Opening an existing **v6** (or older) database idempotently creates `account_balance_history`, `security_prices`, `security_splits`, and `property_valuations` (+ canonical indexes), adds additive v7 columns on `properties` (`acquired_date`, `purchase_price_local`, `disposed_date`), `mortgages` (`origination_date`, `original_principal`), `transactions` (`normalized_ticker`, `quantity`), and `net_worth_snapshots` (`coverage_json`) when missing, and records version `7` in `schema_migrations`.
  - Opening an existing **v7** (or older) database idempotently adds `net_worth_snapshots.retirement_usd REAL NOT NULL DEFAULT 0.0` when missing (existing rows are split on read, see `design/04-financial-engines.md` §1) and records version `8` in `schema_migrations`.
  - Canonical missing indexes from `schema.sql` (including `idx_fx_rates_pair_date` on `UPPER(base_currency), UPPER(quote_currency), as_of_date DESC`) are also created idempotently on existing databases without bumping `CURRENT_SCHEMA_VERSION`.
- Monetary values stored as `REAL` (with exact rounding at presentation/accounting boundaries) alongside explicit ISO-4217 3-letter `currency` codes (`USD`, `EUR`, `GBP`, etc.). All timestamps stored as ISO-8601 UTC strings (`YYYY-MM-DDTHH:MM:SSZ`); calendar dates as `YYYY-MM-DD`.

### 1.1 Canonical DDL (`server/src/financial_planner/db/schema.sql`)

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS institutions (
    id TEXT PRIMARY KEY,                     -- slug e.g. 'ibkr', 'schwab', 'eu_bank_a'
    name TEXT NOT NULL,
    connector_type TEXT NOT NULL,            -- ibkr_flex|ibkr_mcp|schwab_api|schwab_mcp|robinhood_mcp|enable_banking|simplefin|plaid|teller(deprecated)|gdrive_folder|browser_fallback|sheets_bootstrap|manual
    country_group TEXT NOT NULL DEFAULT 'GLOBAL', -- GLOBAL or valid ISO 3166-1 alpha-2 code (US|ES|DE|GB|...; legacy EU preserved on existing rows)
    require_vpn_match INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
    last_synced_at TEXT,
    last_sync_status TEXT,                   -- ok|skipped_fresh|error|needs_consent|vpn_mismatch
    last_sync_error TEXT,
    consent_expires_at TEXT,                 -- PSD2 180-day consent expiry or OAuth expiry
    portal_url TEXT,                         -- Official login URL for browser fallback / openLink
    config_json TEXT NOT NULL DEFAULT '{}'   -- Per-connector allowlisted & validated non-secret metadata only (e.g. Enable Banking: application_id, app_id, aspsp_name, aspsp_country, redirect_url, tx_lookback_days, pinned api_base_url; unknown keys rejected; never session_id)
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,                     -- slug or deterministic '<institution_id>:<external_id>'
    institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
    external_id TEXT,
    name TEXT NOT NULL,
    display_name TEXT,                       -- User-defined nickname; never overwritten by connectors
    account_type TEXT NOT NULL,              -- Hybrid enum (TEXT in SQLite, AccountType in Python/TS): checking|savings|credit_card|taxable|traditional_ira|roth_ira|401k|eu_pension|bond|private_note|mortgage|loan|other
    tax_bucket TEXT NOT NULL DEFAULT 'taxable', -- Hybrid enum (TEXT in SQLite, TaxBucket in Python/TS): taxable|tax_deferred|tax_free|eu_pension|cash|debt
    account_type_locked INTEGER NOT NULL DEFAULT 0, -- 1 = preserve account_type & tax_bucket across syncs
    institution_locked INTEGER NOT NULL DEFAULT 0,  -- 1 = preserve institution_id across syncs & skip auto-deactivation
    origin_institution_id TEXT,              -- Original institution slug before reassignment/auto-attach (plain nullable column, no FK cascade)
    currency TEXT NOT NULL DEFAULT 'USD',
    balance_local REAL NOT NULL DEFAULT 0.0,
    balance_as_of TEXT,
    dedup_group TEXT,                        -- Accounts sharing a dedup_group only count primary source in Net Worth
    is_dedup_primary INTEGER NOT NULL DEFAULT 1,
    include_in_net_worth INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS holdings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    normalized_ticker TEXT NOT NULL,         -- e.g. 'BME:ANA', 'VOO', 'CASH:EUR'
    name TEXT,
    asset_category TEXT NOT NULL DEFAULT 'Uncategorized',
    raw_asset_class TEXT,                    -- Original broker/statement asset class (e.g. STK, ETF, OPT, CRYPTO, BOND, CASH, MUTUAL_FUND) for Reset-to-Auto & reclassification
    source_category TEXT,                    -- Explicit non-generic source-provided category label (e.g. TMOAP/CSV/MCP/demo) preserved across Reset-to-Auto & Auto-Categorize
    currency TEXT NOT NULL DEFAULT 'USD',
    quantity REAL NOT NULL,
    cost_basis_local REAL NOT NULL DEFAULT 0.0,
    market_price_local REAL NOT NULL DEFAULT 0.0,
    market_value_local REAL NOT NULL DEFAULT 0.0,
    market_value_usd REAL NOT NULL DEFAULT 0.0,
    market_value_eur REAL NOT NULL DEFAULT 0.0,
    expense_ratio_bps REAL,                  -- Annual MER in basis points (e.g. 3.0 = 0.03%)
    dividend_yield_pct REAL,
    geography TEXT,                          -- US|EU|INTL|EM|GLOBAL
    sector TEXT,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(account_id, as_of_date, normalized_ticker)
);

CREATE TABLE IF NOT EXISTS tax_lots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    normalized_ticker TEXT NOT NULL,
    acquired_date TEXT NOT NULL,
    quantity REAL NOT NULL,
    cost_basis_local REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    fx_rate_at_acquisition REAL,             -- USD per 1 unit of local currency
    cost_basis_usd REAL NOT NULL,
    is_open INTEGER NOT NULL DEFAULT 1,
    disposed_date TEXT,
    proceeds_usd REAL,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    external_tx_id TEXT,
    booking_date TEXT NOT NULL,
    amount_local REAL NOT NULL,              -- Negative = outflow/expense, Positive = inflow/income
    currency TEXT NOT NULL DEFAULT 'USD',
    amount_usd REAL,
    amount_eur REAL,
    merchant TEXT,
    description TEXT,
    category TEXT NOT NULL DEFAULT 'Uncategorized',
    category_locked INTEGER NOT NULL DEFAULT 0, -- 1 = explicit manual override preserved across syncs & regex rules
    tx_type TEXT NOT NULL DEFAULT 'spend',   -- spend|income|transfer|fx_conversion|dividend|interest|buy|sell|fee|tax|rent|property_expense
    is_internal_transfer INTEGER NOT NULL DEFAULT 0,
    transfer_pair_tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    is_recurring INTEGER NOT NULL DEFAULT 0,
    property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
    normalized_ticker TEXT,                  -- Optional normalized security symbol for brokerage trades
    quantity REAL,                           -- Optional positive share/unit quantity for split-aware trade replay
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(account_id, external_tx_id)
);

CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,                   -- Case-insensitive regex matching merchant or description
    category TEXT NOT NULL,
    tx_type TEXT,                            -- Optional override (e.g. 'rent', 'transfer')
    property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS property_portals (
    id TEXT PRIMARY KEY,                     -- slug e.g. 'pm_appfolio_a', 'pm_propertyware_b', 'mtg_servicer_1', 'hoa_oakridge'
    name TEXT NOT NULL,
    portal_kind TEXT NOT NULL,               -- property_manager|mortgage_servicer|hoa|tax_authority|insurance|other
    platform TEXT,                           -- appfolio|propertyware|mortgage_servicer|hoa_portal|other
    portal_url TEXT NOT NULL,
    country_group TEXT NOT NULL DEFAULT 'US',
    require_vpn_match INTEGER NOT NULL DEFAULT 1,
    parser_hint TEXT NOT NULL DEFAULT 'auto',-- auto|appfolio_pdf|propertyware_pdf|mortgage_pdf|hoa_statement|tax_doc_pdf
    last_synced_at TEXT,
    last_sync_status TEXT,
    notes TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS properties (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    property_role TEXT NOT NULL,             -- primary_residence|managed_rental|self_managed_rental
    country TEXT NOT NULL,                   -- ISO-3166 alpha-2 e.g. US, ES
    currency TEXT NOT NULL DEFAULT 'USD',
    estimated_value REAL NOT NULL DEFAULT 0.0,
    valuation_as_of TEXT,
    acquired_date TEXT,                      -- Optional YYYY-MM-DD acquisition date for historical valuation interpolation
    purchase_price_local REAL,               -- Optional purchase price in property currency (flat estimated_value if NULL)
    disposed_date TEXT,                      -- Optional YYYY-MM-DD sale/disposal date (zeroed after disposal)
    property_manager TEXT,                   -- appfolio|propertyware|self|other
    pm_portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    hoa_portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    hoa_name TEXT,
    hoa_billing_frequency TEXT NOT NULL DEFAULT 'monthly', -- monthly|quarterly|semi_annual|annual|none
    hoa_paid_by TEXT NOT NULL DEFAULT 'auto',              -- auto|owner_direct|property_manager|escrow|none
    tax_insurance_paid_by TEXT NOT NULL DEFAULT 'auto',    -- auto|escrow|property_manager|owner_direct|mixed
    statement_match_aliases_json TEXT NOT NULL DEFAULT '[]',
    monthly_rent_target REAL DEFAULT 0.0,
    annual_property_tax REAL DEFAULT 0.0,
    annual_insurance REAL DEFAULT 0.0,
    monthly_hoa REAL DEFAULT 0.0,
    active INTEGER NOT NULL DEFAULT 1        -- 0 = sold: kept for history & links, left out of Net Worth & rental analytics
);

CREATE TABLE IF NOT EXISTS mortgages (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    servicer TEXT,
    portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    loan_suffix TEXT,                        -- Masked last-4 only e.g. '...4821' (never full loan number)
    currency TEXT NOT NULL DEFAULT 'USD',
    principal_balance REAL NOT NULL DEFAULT 0.0,
    interest_rate_pct REAL NOT NULL DEFAULT 0.0,
    monthly_pi REAL NOT NULL DEFAULT 0.0,
    monthly_escrow REAL NOT NULL DEFAULT 0.0,
    escrow_balance REAL,
    escrow_includes_tax INTEGER NOT NULL DEFAULT 1,
    escrow_includes_insurance INTEGER NOT NULL DEFAULT 1,
    maturity_date TEXT,                      -- YYYY-MM-DD
    origination_date TEXT,                   -- Optional YYYY-MM-DD loan origination date for reverse amortization
    original_principal REAL,                 -- Optional original loan principal cap for reverse amortization
    balance_as_of TEXT,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS property_cashflows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    month TEXT NOT NULL,                     -- YYYY-MM
    currency TEXT NOT NULL DEFAULT 'USD',
    gross_rent REAL NOT NULL DEFAULT 0.0,
    vacancy_loss REAL NOT NULL DEFAULT 0.0,
    management_fee REAL NOT NULL DEFAULT 0.0,
    repairs_maintenance REAL NOT NULL DEFAULT 0.0,
    capex REAL NOT NULL DEFAULT 0.0,
    taxes_insurance_hoa REAL NOT NULL DEFAULT 0.0,
    utilities_other REAL NOT NULL DEFAULT 0.0,
    debt_service REAL NOT NULL DEFAULT 0.0,
    owner_draw REAL NOT NULL DEFAULT 0.0,
    beginning_reserve REAL,
    ending_reserve REAL,
    checksum_verified INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(property_id, month, source)
);

CREATE TABLE IF NOT EXISTS property_ledger_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    mortgage_id TEXT REFERENCES mortgages(id) ON DELETE SET NULL,
    entry_date TEXT NOT NULL,                -- YYYY-MM-DD
    period_month TEXT NOT NULL,              -- YYYY-MM
    entry_type TEXT NOT NULL,                -- mortgage_payment|hoa_dues|hoa_assessment|property_tax|insurance|repair|capex|utility|other_expense|rent_credit
    currency TEXT NOT NULL DEFAULT 'USD',
    amount_total REAL NOT NULL,
    principal_amount REAL NOT NULL DEFAULT 0.0,
    interest_amount REAL NOT NULL DEFAULT 0.0,
    escrow_amount REAL NOT NULL DEFAULT 0.0,
    fee_amount REAL NOT NULL DEFAULT 0.0,
    ending_balance REAL,
    payee TEXT,
    description TEXT,
    external_ref TEXT NOT NULL,              -- Deterministic SHA-256 hash or statement reference for idempotent dedup
    source TEXT NOT NULL,                    -- mortgage_pdf|mortgage_csv|hoa_csv|hoa_pdf|manual|bank_tx
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(property_id, entry_date, entry_type, external_ref)
);

CREATE TABLE IF NOT EXISTS ingested_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,               -- gdrive|local_import|browser_download|sheets_bootstrap
    external_id TEXT,                        -- Google Drive fileId or Spreadsheet ID
    source_url TEXT,                         -- Clickable https://drive.google.com/file/d/.../view
    folder_id TEXT,
    filename TEXT NOT NULL,
    mime_type TEXT,
    file_hash_sha256 TEXT NOT NULL,
    modified_time TEXT,
    parser_used TEXT,
    status TEXT NOT NULL,                    -- parsed|needs_review|ignored|skipped_duplicate|failed
    extracted_summary_json TEXT,
    raw_preview_text TEXT,                   -- Truncated text preview for needs_review chat verification
    ingested_at TEXT NOT NULL,
    UNIQUE(source_type, external_id, modified_time),
    UNIQUE(file_hash_sha256)
);

CREATE TABLE IF NOT EXISTS net_worth_snapshots (
    as_of_date TEXT PRIMARY KEY,             -- YYYY-MM-DD
    fx_usd_per_eur REAL NOT NULL,
    brokers_usd REAL NOT NULL DEFAULT 0.0,
    retirement_usd REAL NOT NULL DEFAULT 0.0,
    cash_usd REAL NOT NULL DEFAULT 0.0,
    primary_residence_net_usd REAL NOT NULL DEFAULT 0.0,
    rental_real_estate_net_usd REAL NOT NULL DEFAULT 0.0,
    total_debt_usd REAL NOT NULL DEFAULT 0.0,
    total_usd REAL NOT NULL DEFAULT 0.0,
    total_eur REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL DEFAULT 'computed', -- computed|reconstructed|sheets_bootstrap|demo
    coverage_json TEXT                       -- Optional JSON coverage metadata + broker_values_by_account_usd
);

CREATE TABLE IF NOT EXISTS account_balance_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,                -- YYYY-MM-DD
    currency TEXT NOT NULL DEFAULT 'USD',
    cash_balance_local REAL NOT NULL DEFAULT 0.0,
    holdings_value_local REAL NOT NULL DEFAULT 0.0,
    total_value_local REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL,                    -- ibkr_flex_nav|ibkr_activity_csv|manual_checkpoint|...
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(account_id, as_of_date, source)
);

CREATE TABLE IF NOT EXISTS security_prices (
    symbol TEXT NOT NULL,                    -- Canonical Yahoo symbol (normalize_ticker_for_yahoo)
    as_of_date TEXT NOT NULL,                -- YYYY-MM-DD
    close_price REAL NOT NULL,               -- Split-adjusted, unadjusted-for-dividends Close (auto_adjust=False)
    adj_close REAL,                          -- Optional dividend-adjusted Close for total-return cross-checks
    currency TEXT NOT NULL DEFAULT 'USD',
    source TEXT NOT NULL DEFAULT 'yfinance',
    PRIMARY KEY(symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS security_splits (
    symbol TEXT NOT NULL,
    split_date TEXT NOT NULL,                -- YYYY-MM-DD
    ratio REAL NOT NULL,                     -- e.g. 4.0 for 4:1 forward split, 0.1 for 1:10 reverse split
    source TEXT NOT NULL DEFAULT 'yfinance',
    PRIMARY KEY(symbol, split_date)
);

CREATE TABLE IF NOT EXISTS property_valuations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,                -- YYYY-MM-DD
    currency TEXT NOT NULL DEFAULT 'USD',
    value_local REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'manual',   -- manual|appraisal|purchase|...
    notes TEXT,
    UNIQUE(property_id, as_of_date)
);

CREATE TABLE IF NOT EXISTS fx_rates (
    as_of_date TEXT NOT NULL,
    base_currency TEXT NOT NULL,             -- e.g. EUR
    quote_currency TEXT NOT NULL,            -- e.g. USD
    rate REAL NOT NULL,                      -- quote per 1 base (e.g. 1.14 USD per 1 EUR)
    source TEXT NOT NULL,
    PRIMARY KEY(as_of_date, base_currency, quote_currency)
);

CREATE TABLE IF NOT EXISTS benchmark_prices (
    symbol TEXT NOT NULL,                    -- ^GSPC, ^NDX, VT, VGK, AGG, CPI_US, etc.
    as_of_date TEXT NOT NULL,
    adj_close REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source TEXT NOT NULL,
    PRIMARY KEY(symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS allocation_targets (
    category TEXT PRIMARY KEY,
    target_pct REAL NOT NULL,                -- 0..100 (sum of all rows should equal 100.0)
    drift_band_abs_pct REAL NOT NULL DEFAULT 2.0,
    drift_band_rel_pct REAL NOT NULL DEFAULT 20.0,
    preferred_ticker TEXT
);

CREATE TABLE IF NOT EXISTS ticker_categories (
    normalized_ticker TEXT PRIMARY KEY,      -- Canonical normalized ticker (via normalize_ticker_for_yahoo)
    category TEXT NOT NULL,                  -- Sync-safe investment category override
    source TEXT NOT NULL DEFAULT 'user',     -- user|sheets_setup|csv_import
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scope_type TEXT NOT NULL,                -- country|institution|gdrive|market|all
    scope_value TEXT NOT NULL,
    detected_ip_country TEXT,
    status TEXT NOT NULL,                    -- ok|partial|blocked_vpn|error
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_holdings_account_date ON holdings(account_id, as_of_date);
CREATE INDEX IF NOT EXISTS idx_tax_lots_ticker_open ON tax_lots(normalized_ticker, is_open);
CREATE INDEX IF NOT EXISTS idx_transactions_date ON transactions(booking_date);
CREATE INDEX IF NOT EXISTS idx_transactions_account_date ON transactions(account_id, booking_date);
CREATE INDEX IF NOT EXISTS idx_transactions_category ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_ingested_docs_hash ON ingested_documents(file_hash_sha256);
CREATE INDEX IF NOT EXISTS idx_benchmark_symbol_date ON benchmark_prices(symbol, as_of_date);
CREATE INDEX IF NOT EXISTS idx_prop_ledger_prop_month ON property_ledger_entries(property_id, period_month);
CREATE INDEX IF NOT EXISTS idx_prop_ledger_prop_date ON property_ledger_entries(property_id, entry_date);
CREATE INDEX IF NOT EXISTS idx_acct_bal_hist_acct_date ON account_balance_history(account_id, as_of_date);
CREATE INDEX IF NOT EXISTS idx_sec_prices_sym_date ON security_prices(symbol, as_of_date);
CREATE INDEX IF NOT EXISTS idx_prop_val_prop_date ON property_valuations(property_id, as_of_date);
CREATE INDEX IF NOT EXISTS idx_fx_rates_pair_date ON fx_rates(UPPER(base_currency), UPPER(quote_currency), as_of_date DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_dedup_primary
    ON accounts(dedup_group)
    WHERE dedup_group IS NOT NULL AND is_dedup_primary = 1 AND active = 1;
```

### 1.2 Hybrid Account Enum Architecture (`server/src/financial_planner/db/enums.py`)

Account classification follows a **Hybrid Enum Architecture** combining additive SQLite storage with strict typed application boundaries:

- **SQLite Layer:** `accounts.account_type` and `accounts.tax_bucket` remain plain `TEXT` columns (no rigid SQLite `CHECK` constraints), staying consistent with all other categorical columns in `schema.sql` and avoiding risky foreign-key table rebuilds on live `ledger.db` upgrades or future enum additions.
- **Python Layer (`db/enums.py`):** Single source of truth using Python 3.12+ `StrEnum` classes that serialize seamlessly as strings to SQLite/JSON and generate JSON Schema `"enum"` constraints in FastMCP/Pydantic:
  - `AccountType`: `checking`, `savings`, `credit_card`, `taxable`, `traditional_ira`, `roth_ira`, `401k`, `eu_pension`, `bond`, `private_note`, `mortgage`, `loan`, `other`.
  - `TaxBucket`: `taxable`, `tax_deferred`, `tax_free`, `eu_pension`, `cash`, `debt`.
  - `AccountGroup`: `broker`, `bank`, `debt`.
  - Centralizes `BROKER_ACCOUNT_TYPES`, `CASH_ACCOUNT_TYPES`, `CREDIT_CARD_TYPES`, `STANDALONE_DEBT_TYPES`, and `DEFAULT_TAX_BUCKET_BY_TYPE` (re-exported from `engines/net_worth.py` and `db/repository.py` for backward compatibility).
  - Exposes `parse_account_type(raw, strict=True)`, `parse_tax_bucket(raw, strict=True, default=TaxBucket.TAXABLE)`, and `classify_account_group(raw)`: **strict** (`ValueError`) on write/edit boundaries (`update_account_metadata`, `app_update_account`), while fallback reads (`strict=False`, as used by `compute_accounts_overview`) normalize unknown `account_type` values to `AccountType.OTHER` (`"other"`) and unknown `tax_bucket` values to the fallback `TaxBucket` (default `"taxable"`) so unexpected legacy rows never crash analytics.
- **Frontend Layer (`ui/src/types.ts`):** Mirrors `AccountType`, `TaxBucket`, and `AccountGroup` as exact TypeScript string unions alongside `ACCOUNT_TYPE_OPTIONS` (value, human label, default tax bucket) and `TAX_BUCKET_OPTIONS` powering inline Account Edit selectors.

### 1.3 Sync-Safe Account Overrides & Lock Semantics (`db/repository.py`)

- **`upsert_account()`:** Connector syncs preserve manual user overrides while continuing to refresh balances, names, and timestamps:
  - On initial `INSERT`, initializes `origin_institution_id` to `data.get("origin_institution_id") or data["institution_id"]` and supports an optional initial `institution_locked = 1` (default `0`) for newly auto-attached statement imports.
  - On `ON CONFLICT(id) DO UPDATE`:
    - `institution_id = CASE WHEN accounts.institution_locked = 1 THEN accounts.institution_id ELSE excluded.institution_id END`
    - `origin_institution_id`: preserves any existing non-blank `accounts.origin_institution_id`; when `NULL`/blank, backfills from `COALESCE(NULLIF(TRIM(excluded.origin_institution_id), ''), excluded.institution_id)` **except** on legacy `accounts.institution_locked = 1` rows where that incoming origin equals the current locked `accounts.institution_id` (leaving `origin_institution_id` `NULL` so follow-up re-imports under the locked destination cannot falsely stamp it as origin, while still allowing a distinct origin connector to backfill it).
    - `account_type = CASE WHEN accounts.account_type_locked = 1 THEN accounts.account_type ELSE excluded.account_type END`
    - `tax_bucket = CASE WHEN accounts.account_type_locked = 1 THEN accounts.tax_bucket ELSE excluded.tax_bucket END`
    - Never overwrites `display_name`, `account_type_locked`, or `institution_locked`.
- **`deactivate_missing_institution_accounts()`:** Includes `AND institution_locked = 0` so reassigning or auto-attaching an imported/manual statement account to an automated institution (e.g., attaching an OFX account to a synced Plaid/Enable Banking bank) never causes subsequent automated syncs to deactivate it.
- **`get_account(account_id, conn=None)` & `update_account_metadata(...)`:**
  - Executes atomically inside `immediate_transaction()`.
  - Supports partial updates for `display_name` (trimmed; empty string `""` clears to `NULL`; max 80 characters; rejects control characters), `account_type` / `tax_bucket` (strict enum validation; auto-derives default `tax_bucket` via `DEFAULT_TAX_BUCKET_BY_TYPE` when `account_type` changes without an explicit `tax_bucket`; sets `account_type_locked = 1`), `institution_id` (validates target institution exists and is not `market_data_global`; captures `origin_institution_id = institution_id` only when `origin_institution_id IS NULL AND institution_locked = 0` before switching `institution_id` and setting `institution_locked = 1`), `include_in_net_worth` (`StrictBool`), and `reset_overrides=True`:
    - Clears `display_name = NULL` and `account_type_locked = 0`.
    - When `origin_institution_id` is set and differs from the current `institution_id`: if `origin_institution_id` exists in `institutions` (and is not `market_data`), restores `institution_id = origin_institution_id` and clears `institution_locked = 0`; else if `origin_institution_id == "statement_imports"`, restores `institution_id = "statement_imports"` and clears `institution_locked = 0` — recreating the default `"statement_imports"` institution (`gdrive_folder`, `GLOBAL`) **only** when restoring to it without an explicit replacement `institution_id` (preventing phantom empty `"statement_imports"` rows); else (when a non-`statement_imports` origin institution was deleted), keeps the current `institution_id` and retains `institution_locked = 1` so an automated target institution's sync cannot deactivate the account.
    - When `origin_institution_id IS NULL` on a legacy migrated row with `institution_locked = 1`, retains `institution_locked = 1` (matching the deleted-origin safety policy); otherwise (when not moved away from its known origin institution) clears `institution_locked = 0`.
- **Nickname Propagation:** `list_accounts()` exposes `display_name`, `account_type_locked`, `institution_locked`, and `origin_institution_id` as normalized values/booleans, and `list_latest_holdings()` projects `COALESCE(NULLIF(TRIM(a.display_name), ''), a.name) AS account_name` so downstream analytics reflect user nicknames consistently.

### 1.4 Sync-Safe Ticker Category Overrides & Reclassification (`db/repository.py`)

- **`upsert_holding(data, *, conn=None, respect_ticker_overrides=True)` Override & Source-Metadata Precedence:** Normalizes `data["normalized_ticker"]` via `normalize_ticker_for_yahoo()` and, when `respect_ticker_overrides=True`, queries `ticker_categories` for the canonical ticker. If an override row exists, its `category` is written unconditionally to `holdings.asset_category` so automated broker syncs (IBKR, Schwab, Robinhood, Plaid, SimpleFIN), CSV/OFX statement imports, and daily `market_data` holding carry-forward refreshes can never clobber user or imported ticker categorizations. Also accepts optional `raw_asset_class` (trimmed uppercase or `None`) and `source_category` (validated non-generic source label via `extract_explicit_source_category()` or `None`), preserving both on `ON CONFLICT(account_id, as_of_date, normalized_ticker) DO UPDATE` via `COALESCE(excluded.raw_asset_class, holdings.raw_asset_class)` and `COALESCE(excluded.source_category, holdings.source_category)` so original connector asset classes and explicit source categories survive subsequent syncs and daily `market_data` carry-forward refreshes.
- **Atomic Override CRUD & Bulk Operations (all executed inside `immediate_transaction()` / passed `conn`):**
  - `list_ticker_categories(*, conn=None) -> list[dict]` (ordered by `normalized_ticker ASC`) and `get_ticker_category_map(*, conn=None) -> dict[str, str]`.
  - `set_ticker_category(ticker, category, *, source="user", conn=None)`: validates and canonicalizes the category via `validate_investment_category_label(..., allow_uncategorized=False, known_categories=list_available_investment_categories(conn=c))` (rejecting blank, `> 80` chars, control characters, `'Uncategorized'`, `'__custom__'`, and `'__auto__'`, while keeping custom-category casing consistent across tickers), upserts into `ticker_categories`, and updates `holdings.asset_category` on all latest-date holdings across active accounts whose `normalize_ticker_for_yahoo(normalized_ticker)` matches the canonical ticker (handling legacy share-class rows such as `BRK B` ↔ `BRK-B` cleanly without primary-key collisions); returns `{"normalized_ticker", "category", "source", "holdings_updated"}`.
  - `delete_ticker_category(ticker, *, reclassify=True, conn=None)`: deletes the override row from `ticker_categories` and, when `reclassify=True`, immediately re-infers `asset_category` on matching latest-date holdings using each holding's stored `raw_asset_class` and `source_category` (`extract_explicit_source_category(h.get("source_category"))`) passed into `infer_asset_category(ticker, raw_asset_class=effective_raw, description=name, currency=currency, existing_category=stored_source)`. When an override was deleted (`deleted=True`), only `stored_raw` is passed (never feeding the deleted override's own category back in); when `not deleted` and `stored_raw is None`, pre-v5 legacy rows still fall back to `_preserved_raw_asset_class(current_category, canon_ticker, ticker_asset_categories)` (`"options"` → `"OPT"`, `"crypto"` → `"CRYPTO"`, `"cash"` → `"CASH"`, `"us fixed income"` → `"FIXED_INCOME"` when `canon not in TICKER_ASSET_CATEGORIES`). As a result, crypto (`raw_asset_class="CRYPTO"`), bond CUSIPs (`raw_asset_class="BOND"`), unlisted MMFs (`raw_asset_class="CASH"`), and source-categorized holdings (`source_category="Emerging Markets"`) all reset cleanly to their true source classification while overridden known ETFs (e.g., `VOO` → `"Crypto"`) reset cleanly back to `"S&P 500"`; returns `{"normalized_ticker", "deleted", "new_category", "holdings_updated"}`.
  - `bulk_upsert_ticker_categories(mappings, *, source="user", conn=None)`: validates and atomically upserts up to `1,000` ticker → category mappings (maintaining a mutable `batch_known` list seeded from `list_available_investment_categories(conn=c)` so intra-batch custom categories keep identical casing) and propagates them across all matching latest-date holdings; returns `{"imported_count", "holdings_updated", "mappings"}`.
- **`reclassify_unlocked_holdings(*, account_id=None, conn=None)`:** Atomically scans latest active holdings (optionally scoped to one `account_id`) — applying `ticker_categories` overrides where present and re-evaluating unlocked holdings in strict precedence order:
  1. If `stored_source = extract_explicit_source_category(h.get("source_category"))` is set, preserves `stored_source` (protecting TMOAP Portfolio, generic CSV, broker MCP, and demo explicit source categories).
  2. Else if `source_category IS NULL` **and `raw_asset_class IS NULL` (`stored_raw is None`)** and the current stored `asset_category` is a non-generic custom label not in `STANDARD_INVESTMENT_CATEGORIES` (case-insensitive), preserves that pre-v5 legacy custom label untouched (requiring `stored_raw is None` ensures post-v5 unlocked broker rows with populated `raw_asset_class` reclassify cleanly even after `delete_ticker_category(..., reclassify=False)`).
  3. Else computes `effective_raw` from stored `raw_asset_class` (falling back to `_preserved_raw_asset_class(current_category, canon_ticker, ticker_asset_categories)` on pre-v5 legacy rows when `canon not in TICKER_ASSET_CATEGORIES` so unlisted money-market funds, individual bond CUSIPs, options, and crypto stay preserved while mislabeled known ETFs/funds still reclassify accurately) and re-infers via `infer_asset_category(..., existing_category=None)`. Returns `{"updated_count", "unchanged_count", "locked_count", "changes"}`.
- **`list_available_investment_categories(*, conn=None)` & Demo Isolation:** Returns a case-insensitively deduplicated ordered union of `allocation_targets`, `STANDARD_INVESTMENT_CATEGORIES`, `ticker_categories`, and distinct `holdings.asset_category` values (excluding blank and `'Uncategorized'`). `clear_all_data()` clears `ticker_categories` alongside all other tables to guarantee full demo-mode isolation.

## 2. Private User Profile Schema (`${PLUGIN_DATA}/profile.yaml`)

Validated via Pydantic (`server/src/financial_planner/profile.py`). Never committed to git:

```yaml
base_currency: USD                    # USD | EUR | GBP | CHF | JPY
secondary_currency: EUR               # USD | EUR | GBP | CHF | JPY
tax_residency_pack: US_ES           # US | ES | US_ES | EU_GENERIC
ip_preflight_enabled: true          # Warn/block if outbound IP country != institution country_group
auto_check_updates: true            # Default for new profiles: 24h GitHub Releases check after opening dashboard in Live Mode (existing profile.yaml false values preserved; server startup & Demo Mode stay zero-network)
default_sync_cadence_hours: 24

country_groups:
  US:
    label: "United States"
    expected_ip_countries: ["US"]
  ES:
    label: "Spain / EU"
    expected_ip_countries: ["ES"]
  GLOBAL:
    label: "Global (No VPN Required)"
    expected_ip_countries: []

allocation_targets:
  - { category: "S&P 500", target_pct: 25.0, drift_band_abs_pct: 2.0, preferred_ticker: "VOO" }
  - { category: "US Equity", target_pct: 10.0, drift_band_abs_pct: 2.0, preferred_ticker: "VTI" }
  - { category: "Growth", target_pct: 10.0, drift_band_abs_pct: 2.0, preferred_ticker: "SCHG" }
  - { category: "Value", target_pct: 5.0, drift_band_abs_pct: 2.0, preferred_ticker: "VBR" }
  - { category: "Small Cap", target_pct: 5.0, drift_band_abs_pct: 2.0, preferred_ticker: "VTWO" }
  - { category: "Tech", target_pct: 5.0, drift_band_abs_pct: 2.0, preferred_ticker: "QQQ" }
  - { category: "International Equity", target_pct: 15.0, drift_band_abs_pct: 2.0, preferred_ticker: "VEA" }
  - { category: "European Equity", target_pct: 10.0, drift_band_abs_pct: 2.0, preferred_ticker: "VGK" }
  - { category: "US Fixed Income", target_pct: 10.0, drift_band_abs_pct: 2.0, preferred_ticker: "BND" }
  - { category: "REIT", target_pct: 5.0, drift_band_abs_pct: 1.5, preferred_ticker: "VNQ" }

swap_pairs:
  # Same-category replacement ETFs tracking distinct indices (IRS §1091 wash-sale safe)
  VOO: ["RSP", "XLG"]
  SPY: ["RSP", "XLG"]
  VTI: ["ITOT", "SCHB"]
  ITOT: ["VTI", "SCHB"]
  SCHB: ["VTI", "ITOT"]
  QQQ: ["VGT", "XLK", "FTEC"]
  VUG: ["SCHG", "IWF", "VOOG"]
  SCHG: ["VUG", "IWF", "VOOG"]
  VBR: ["AVUV", "IWN", "SLYV"]
  VTWO: ["VB", "IJR", "SCHA"]
  XLE: ["VDE", "FENY"]
  VEA: ["IXUS", "IEFA"]
  VGK: ["IEUR", "EZU"]
  VNQ: ["SCHH", "IYR"]
  BND: ["AGG", "SCHZ"]

gdrive_folders:
  # User adds real Drive folder IDs here privately via Connections tab (never in git)
  # - folder_id: "1AbC..."
  #   label: "Rental Owner Statements"
  #   recursive: true
  #   parser_hint: "auto"   # auto|appfolio_pdf|propertyware_pdf|broker_csv_ofx|bank_csv_ofx|mortgage_pdf|hoa_statement|tax_doc_pdf
  #   institution_id: null
  #   property_id: null

planning_assumptions:
  birth_date: null                    # optional ISO YYYY-MM-DD; when set, dynamically derives effective current_age
  current_age: 42
  retirement_age: 55
  life_expectancy: 92
  annual_spend: 90000                 # single annual retirement spend amount (single-sided legacy annual_spend_usd/eur preserves exact currency; dual-sided auto-combines into base_currency)
  annual_spend_currency: USD          # USD | EUR | GBP | CHF | JPY
  expected_equity_return_real: 0.055
  expected_bond_return_real: 0.018
  equity_volatility: 0.16
  bond_volatility: 0.06
  inflation_rate: 0.025
  withdrawal_strategy: "guardrails"   # fixed_real | guardrails | vpw
  social_security_age: 67
  social_security_annual_usd: 28000
  eu_pension_age: 65
  eu_pension_annual_eur: 14000
  rental_vacancy_rate: 0.05           # 0..0.50 long-run stabilized rental vacancy rate (forward planning models only)
  rental_maintenance_pct: 0.08        # 0..0.50 long-run stabilized maintenance & repairs reserve % of gross rent
  rental_capex_pct: 0.05              # 0..0.50 long-run stabilized CapEx reserve % of gross rent
  rental_management_fee_pct: 0.0      # 0..0.30 fallback PM management fee % of projected EGI (collected rent after vacancy) when no observed PM fee exists
  rental_real_growth_rate: 0.0        # -0.05..0.10 annual real rent growth above inflation
  effective_income_tax_rate: 0.22     # 0..0.60 effective ordinary income tax rate (private pensions, govt pensions, positive net rental income)
  capital_gains_tax_rate: 0.15        # 0..0.50 long-term capital gains tax rate (embedded taxable/other gains & accumulation RSU/invest models)
```

## 3. Deduplication & Account Overlap Rules

When an asset appears in two sources (e.g., a private fixed-income note listed in both a Cash tracker and a Portfolio tracker, or a broker migrated from Google Sheets bootstrap to live IBKR Flex sync):
1. Assign both accounts the same `dedup_group` string.
2. Mark the authoritative live account `is_dedup_primary = 1` and the legacy/shadow account `is_dedup_primary = 0`.
3. `engines/net_worth.py` sums only rows where `include_in_net_worth = 1 AND is_dedup_primary = 1`, ensuring zero double-counting while preserving historical auditability (`upsert_account` preserves user-configured `include_in_net_worth`, `dedup_group`, and `is_dedup_primary` across syncs unless explicitly supplied).
4. When `delete_institution()` or sync deactivation (`deactivate_missing_institution_accounts()`) removes or deactivates an active `is_dedup_primary = 1` member of a `dedup_group`, `ensure_dedup_group_primaries()` promotes another active member inside the same `BEGIN IMMEDIATE` transaction (and `prepare_account_reactivation()` demotes reactivated members if another active primary exists). Standalone closed/inactive accounts remain included in historical spending analysis (`engines/spending.py`) unless superseded by an active primary in the same `dedup_group`.

## 4. Anonymized Demo Seed (`server/src/financial_planner/demo_seed.py`)

Provides an immediately runnable, deterministic fictional household for open-source users and automated tests:
- **Reference date:** `seed_demo_data(reference_date=None)` dates every seeded snapshot (holdings, account balances, current FX rate) and every relative date on `util/dates.py::utc_today()`, the UTC calendar day, never the local `date.today()`. This keeps demo snapshots on the same day as statements and connector syncs recorded "today" (`utc_now_iso()[:10]`), so post-write price resolution still finds them between local midnight and UTC midnight.
- **6 fictional institutions** across `US`, `ES`, and `GLOBAL` (`demo_ibkr`, `demo_schwab`, `demo_robinhood`, `demo_us_bank`, `demo_eu_bank`, `demo_gdrive_docs`).
- **11 accounts** covering `taxable`, `traditional_ira`, `roth_ira`, `eu_pension`, `checking` (USD & EUR), `credit_card`, plus a `dedup_group` primary/shadow fixed-yield note pair.
- **14 holdings** (each seeded with `source_category` matching its explicit demo category so demo classifications remain stable across Auto-Categorize) + **6 explicit demo allocation targets** (`S&P 500` 30%, `US Fixed Income` 15%, `International Equity` 20%, `European Equity` 15%, `Growth` 10%, `REIT` 10%, assigned in `seed_demo_data()` and hydrated from `demo_ledger.db` in `ensure_demo_profile_defaults()` when reopening an existing demo DB so user customizations survive restarts) + **9 open tax lots** covering 100% of taxable holdings (including 2 deliberate unrealized loss lots on `VNQ` & `BND`, 1 short-term concentrated `ACME` lot, and 1 recent IRA `BND` DRIP transaction with `normalized_ticker`/`quantity` to prove cross-account wash-sale detection) + **1 closed YTD long-term lot** and YTD dividend/interest/withholding transactions.
- **3 properties**: 1 `primary_residence` (EUR), 1 `managed_rental` (USD, 3 months of AppFolio-style `property_cashflows` averaging `$1,383/mo` NOI with PM `debt_service = 0` so the owner pays the mortgage once directly + 3 monthly `mortgage_payment` `property_ledger_entries` + 6 matching `demo_us_checking` rental-linked bank transactions — 3 owner draws and 3 direct mortgage payments — for `bank_reconciliation` and Spending rental-cashflow exclusion, with `demo_mtg_us1` escrow disabled to match PM-paid taxes/insurance/HOA), 1 `self_managed_rental` (EUR) + 3 mortgages with origination/maturity dates + 3 fictional real estate portals (`demo_pm_appfolio`, `demo_mtg_servicer`, `demo_hoa_portal`) linked to `demo_us_rental_1` + **2 parsed synthetic tax forms** (`1099-DIV` and `1098`) in `ingested_documents` (`DEMO_SEED_VERSION = 10`, which caps demo property `acquired_date` and mortgage `origination_date` years at `<= 2019` with fixed-term `maturity_date` derivation — 23y / 30y / 16y; horizon ends `2033-11-01` for `demo_mtg_eu1`, `2041-06-01` for `demo_mtg_primary`, and `2049-09-01` for `demo_mtg_us1` — so `rebuild_net_worth_history(start_date="2020-01-01")` stays smooth in 2027+ with zero debt sawtooth, while retaining v9's 37-month synthetic monthly `security_prices` for the 10 demo holdings tickers anchored backwards from their exact current seeded prices to power Current-Mix Holdings Risk & per-holding Beta/Volatility, v8's tax forms, and v7's quarterly historical + current `GBP/USD`, `CHF/USD`, and `JPY/USD` FX series alongside `EUR/USD`).
- **23 quarterly historical Net Worth snapshots** anchored backwards from current seeded balances (with reverse-amortized mortgage balances via `reconstruct_mortgage_balance_history`, a realistic ~14% mid-period drawdown, and smooth transition to the live computed today snapshot persisted on `activate_demo_mode`) + matching **`account_balance_history`** checkpoints and **`property_valuations`** rows (including quarterly pre-Q0 checkpoints from `2019-12-31` so `rebuild_net_worth_history(start_date="2020-01-01")` reconstructs smoothly with zero pre-Q0 coverage cliff and zero mortgage sawtooth) + **73 monthly benchmark points** (`^GSPC`, `^NDX`, `VT`, `VGK`, `AGG`) using differentiated macro + idiosyncratic factors through the current date + **6 months of multi-category USD/EUR transactions** (with recurring bills, an uncategorized triage item, 1 pending credit-card authorization, rental-linked bank transactions for `demo_us_rental_1`, `category_rules`, and `transfer_pair_tx_id`-linked internal FX transfers) + a fresh `sync_runs` record.
- **Seed Versioning & Auto-Refresh (`DEMO_SEED_VERSION`):** `seed_demo_data()` runs atomically inside a cross-process SQLite `BEGIN IMMEDIATE` transaction (`LedgerRepository.immediate_transaction()`) and stamps `PRAGMA user_version` on `demo_ledger.db` with `DEMO_SEED_VERSION` after populating all demo tables (while `clear_all_data()` resets `user_version = 0`). When `activate_demo_mode(reset=False)` / `switch_data_mode("demo")` opens an older (`user_version < DEMO_SEED_VERSION`) or incomplete (empty `accounts`) `demo_ledger.db`, it automatically re-seeds the isolated demo DB under `BEGIN IMMEDIATE`, persists today's computed net worth snapshot, and attaches in-memory demo profile defaults strictly after SQLite commits (never touching live `ledger.db` or `profile.yaml`); current or newer demo DBs (`user_version >= DEMO_SEED_VERSION`) preserve customizations (including customized `allocation_targets`) across restarts and builds sharing `${PLUGIN_DATA}`.

## 5. Portable Backup Format & Unified Legacy Schema Migrations (`db/migrations.py`, `backup.py`)

- **Unified Migration Registry (`server/src/financial_planner/db/migrations.py`):** Single source of truth for `CURRENT_SCHEMA_VERSION = 8`, splitting `schema.sql` cleanly into topological `CREATE TABLE IF NOT EXISTS` statements, ordered idempotent column migrations (`v0`/`v1` → `v2` → `v3` → `v4` → `v5` → `v6` → `v7` → `v8`), and `CREATE [UNIQUE] INDEX IF NOT EXISTS` statements (preventing future index-on-new-column migration failures). Raises `UnsupportedSchemaVersionError` before mutating if `max(schema_migrations.version) > CURRENT_SCHEMA_VERSION`. `inspect_sqlite_database()` inspects candidate SQLite files strictly read-only (`?mode=ro`), rejecting triggers, views, virtual tables, unknown non-canonical tables, missing core tables (`institutions`, `accounts`), integrity errors, and FK violations while reporting exact `pending_migrations` and surfacing `property_portals.portal_url` rows for `http://`/`https://` URL validation before restore.
- **Portable `.zip` Backup Bundle (`format_version = 1`, stored in `${PLUGIN_DATA}/backups/` with `0600` POSIX permissions):**
  - `manifest.json`: `format="financial-planner-backup"`, `format_version=1`, `export_scope` (`"full"` | `"connections_config"`), `exported_at`, `app_version`, `schema_version`, `source_data_mode`, `contains_secrets: false`, `has_encrypted_credentials`, `files` (SHA-256 + byte lengths), table row `summary`, `connections_config` (sanitized institutions + `gdrive_folders`), and `required_credentials` (key identifiers + `was_configured_on_source` booleans — never secret values).
  - `ledger.db` (`scope="full"` only): WAL-consistent single-file SQLite snapshot generated via `LedgerRepository.snapshot_to_file()` (`sqlite3.Connection.backup()`, `DELETE` journal mode, `PRAGMA integrity_check == ok`, legacy `config_json.session_id` scrubbed + `VACUUM`). Preserves allowlisted user + system-managed config keys (`EXPORTABLE_SYSTEM_CONFIG_KEYS_BY_CONNECTOR`, e.g. Plaid `plaid_item_id`, `plaid_institution_name`, `transactions_cursor`); `connections_config` exports and `connections_only` imports strip ledger-coupled cursor keys (`transactions_cursor`, `plaid_item_id`) AND Google Drive incremental cursors (`gdrive_folders[].last_synced_at`, `property_id`) so fresh machines start clean initial syncs (while preserving existing local `last_synced_at`/`property_id` on existing folders during `connections_only` merges, resetting Plaid cursors/item metadata when a Plaid institution's `environment` switches, and clearing item-coupled Plaid metadata/sync timestamps if `connections_only` or `credentials_only` overwrites a Plaid `access_token` with a different token).
  - `profile.yaml`: Validated `UserProfile` YAML (`country_groups`, `gdrive_folders`, `allocation_targets`, `swap_pairs`, `planning_assumptions`, `ip_preflight_enabled`, `default_sync_cadence_hours`).
  - `credentials.enc` *(opt-in, UI-only)*: Passphrase-encrypted `Scrypt + AES-256-GCM` envelope containing referenced OS Keyring entries (fails loudly if 0 keys exist).
- **Raw Legacy SQLite Import, Mode Isolation & Atomic Restore:** `inspect_backup_source()` and `import_backup_source()` also accept raw `.db`/`.sqlite`/`.sqlite3` files directly, upgrading older schemas (`v0`..`v7` → `v8`) in an isolated staging dir, enforcing Demo Mode synthetic-data isolation (refusing Live `.zip` and raw `.db` imports while in Demo Mode; requiring `allow_demo_into_live=True` for Demo → Live), saving an automatic secret-free `pre-import-*.zip` safety backup first (automatically pruned to the newest `MAX_PRE_IMPORT_BACKUPS = 5` files and budgeted separately in `list_available_backups()` so safety snapshots never crowd out user backups), restoring via `LedgerRepository.restore_from_file()` (SQLite Online Backup API → `WAL` mode, avoiding Windows `WinError 32` locked-file replace issues, with automatic rollback if `profile.yaml` persistence fails), syncing raw `.db` `allocation_targets` into `profile.yaml`, and returning a live `credential_setup_checklist` evaluated against the target computer's OS Keyring.
