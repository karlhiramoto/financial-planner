PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS institutions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    connector_type TEXT NOT NULL,
    country_group TEXT NOT NULL DEFAULT 'GLOBAL',
    require_vpn_match INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_cadence_hours INTEGER NOT NULL DEFAULT 24,
    last_synced_at TEXT,
    last_sync_status TEXT,
    last_sync_error TEXT,
    consent_expires_at TEXT,
    portal_url TEXT,
    config_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS ingested_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    external_id TEXT,
    source_url TEXT,
    folder_id TEXT,
    filename TEXT NOT NULL,
    mime_type TEXT,
    file_hash_sha256 TEXT NOT NULL,
    modified_time TEXT,
    parser_used TEXT,
    status TEXT NOT NULL,
    extracted_summary_json TEXT,
    raw_preview_text TEXT,
    ingested_at TEXT NOT NULL,
    UNIQUE(source_type, external_id, modified_time),
    UNIQUE(file_hash_sha256)
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    institution_id TEXT NOT NULL REFERENCES institutions(id) ON DELETE CASCADE,
    external_id TEXT,
    name TEXT NOT NULL,
    display_name TEXT,
    account_type TEXT NOT NULL,
    tax_bucket TEXT NOT NULL DEFAULT 'taxable',
    account_type_locked INTEGER NOT NULL DEFAULT 0,
    institution_locked INTEGER NOT NULL DEFAULT 0,
    origin_institution_id TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    balance_local REAL NOT NULL DEFAULT 0.0,
    balance_as_of TEXT,
    dedup_group TEXT,
    is_dedup_primary INTEGER NOT NULL DEFAULT 1,
    include_in_net_worth INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS property_portals (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    portal_kind TEXT NOT NULL,
    platform TEXT,
    portal_url TEXT NOT NULL,
    country_group TEXT NOT NULL DEFAULT 'US',
    require_vpn_match INTEGER NOT NULL DEFAULT 1,
    parser_hint TEXT NOT NULL DEFAULT 'auto',
    last_synced_at TEXT,
    last_sync_status TEXT,
    notes TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS properties (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    property_role TEXT NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    estimated_value REAL NOT NULL DEFAULT 0.0,
    valuation_as_of TEXT,
    property_manager TEXT,
    pm_portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    hoa_portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    hoa_name TEXT,
    hoa_billing_frequency TEXT NOT NULL DEFAULT 'monthly',
    hoa_paid_by TEXT NOT NULL DEFAULT 'auto',
    tax_insurance_paid_by TEXT NOT NULL DEFAULT 'auto',
    statement_match_aliases_json TEXT NOT NULL DEFAULT '[]',
    monthly_rent_target REAL DEFAULT 0.0,
    annual_property_tax REAL DEFAULT 0.0,
    annual_insurance REAL DEFAULT 0.0,
    monthly_hoa REAL DEFAULT 0.0,
    acquired_date TEXT,
    purchase_price_local REAL,
    disposed_date TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS holdings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    normalized_ticker TEXT NOT NULL,
    name TEXT,
    asset_category TEXT NOT NULL DEFAULT 'Uncategorized',
    raw_asset_class TEXT,
    source_category TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    quantity REAL NOT NULL,
    cost_basis_local REAL NOT NULL DEFAULT 0.0,
    market_price_local REAL NOT NULL DEFAULT 0.0,
    market_value_local REAL NOT NULL DEFAULT 0.0,
    market_value_usd REAL NOT NULL DEFAULT 0.0,
    market_value_eur REAL NOT NULL DEFAULT 0.0,
    expense_ratio_bps REAL,
    dividend_yield_pct REAL,
    geography TEXT,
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
    fx_rate_at_acquisition REAL,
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
    amount_local REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    amount_usd REAL,
    amount_eur REAL,
    merchant TEXT,
    description TEXT,
    category TEXT NOT NULL DEFAULT 'Uncategorized',
    category_locked INTEGER NOT NULL DEFAULT 0,
    tx_type TEXT NOT NULL DEFAULT 'spend',
    is_internal_transfer INTEGER NOT NULL DEFAULT 0,
    transfer_pair_tx_id INTEGER REFERENCES transactions(id) ON DELETE SET NULL,
    is_recurring INTEGER NOT NULL DEFAULT 0,
    property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
    normalized_ticker TEXT,
    quantity REAL,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(account_id, external_tx_id)
);

CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pattern TEXT NOT NULL,
    category TEXT NOT NULL,
    tx_type TEXT,
    property_id TEXT REFERENCES properties(id) ON DELETE SET NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS mortgages (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    servicer TEXT,
    portal_id TEXT REFERENCES property_portals(id) ON DELETE SET NULL,
    loan_suffix TEXT,
    currency TEXT NOT NULL DEFAULT 'USD',
    principal_balance REAL NOT NULL DEFAULT 0.0,
    interest_rate_pct REAL NOT NULL DEFAULT 0.0,
    monthly_pi REAL NOT NULL DEFAULT 0.0,
    monthly_escrow REAL NOT NULL DEFAULT 0.0,
    escrow_balance REAL,
    escrow_includes_tax INTEGER NOT NULL DEFAULT 1,
    escrow_includes_insurance INTEGER NOT NULL DEFAULT 1,
    maturity_date TEXT,
    origination_date TEXT,
    original_principal REAL,
    balance_as_of TEXT,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS property_cashflows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    month TEXT NOT NULL,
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
    entry_date TEXT NOT NULL,
    period_month TEXT NOT NULL,
    entry_type TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    amount_total REAL NOT NULL,
    principal_amount REAL NOT NULL DEFAULT 0.0,
    interest_amount REAL NOT NULL DEFAULT 0.0,
    escrow_amount REAL NOT NULL DEFAULT 0.0,
    fee_amount REAL NOT NULL DEFAULT 0.0,
    ending_balance REAL,
    payee TEXT,
    description TEXT,
    external_ref TEXT NOT NULL,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(property_id, entry_date, entry_type, external_ref)
);

CREATE TABLE IF NOT EXISTS net_worth_snapshots (
    as_of_date TEXT PRIMARY KEY,
    fx_usd_per_eur REAL NOT NULL,
    brokers_usd REAL NOT NULL DEFAULT 0.0,
    retirement_usd REAL NOT NULL DEFAULT 0.0,
    cash_usd REAL NOT NULL DEFAULT 0.0,
    primary_residence_net_usd REAL NOT NULL DEFAULT 0.0,
    rental_real_estate_net_usd REAL NOT NULL DEFAULT 0.0,
    total_debt_usd REAL NOT NULL DEFAULT 0.0,
    total_usd REAL NOT NULL DEFAULT 0.0,
    total_eur REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL DEFAULT 'computed',
    coverage_json TEXT
);

CREATE TABLE IF NOT EXISTS account_balance_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    cash_balance_local REAL NOT NULL DEFAULT 0.0,
    holdings_value_local REAL NOT NULL DEFAULT 0.0,
    total_value_local REAL NOT NULL DEFAULT 0.0,
    source TEXT NOT NULL,
    source_document_id INTEGER REFERENCES ingested_documents(id) ON DELETE SET NULL,
    UNIQUE(account_id, as_of_date, source)
);

CREATE TABLE IF NOT EXISTS security_prices (
    symbol TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    close_price REAL NOT NULL,
    adj_close REAL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source TEXT NOT NULL,
    PRIMARY KEY(symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS security_splits (
    symbol TEXT NOT NULL,
    split_date TEXT NOT NULL,
    ratio REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'yfinance',
    PRIMARY KEY(symbol, split_date)
);

CREATE TABLE IF NOT EXISTS property_valuations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    as_of_date TEXT NOT NULL,
    value_local REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source TEXT NOT NULL DEFAULT 'manual',
    notes TEXT,
    UNIQUE(property_id, as_of_date)
);

CREATE TABLE IF NOT EXISTS fx_rates (
    as_of_date TEXT NOT NULL,
    base_currency TEXT NOT NULL,
    quote_currency TEXT NOT NULL,
    rate REAL NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY(as_of_date, base_currency, quote_currency)
);

CREATE TABLE IF NOT EXISTS benchmark_prices (
    symbol TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    adj_close REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    source TEXT NOT NULL,
    PRIMARY KEY(symbol, as_of_date)
);

CREATE TABLE IF NOT EXISTS allocation_targets (
    category TEXT PRIMARY KEY,
    target_pct REAL NOT NULL,
    drift_band_abs_pct REAL NOT NULL DEFAULT 2.0,
    drift_band_rel_pct REAL NOT NULL DEFAULT 20.0,
    preferred_ticker TEXT
);

CREATE TABLE IF NOT EXISTS ticker_categories (
    normalized_ticker TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    detected_ip_country TEXT,
    status TEXT NOT NULL,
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
