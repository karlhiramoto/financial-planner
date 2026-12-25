import type { CurrencyCode, FxRatesUsd } from './lib/currency';
export {
  CURRENCY_META,
  DEFAULT_FX_USD_PER_CCY,
  SUPPORTED_CURRENCIES,
  isCurrencyCode,
  type CurrencyCode,
  type CurrencyMeta,
  type FxRatesUsd,
} from './lib/currency';

export type TimeframeId = '1M' | '3M' | 'YTD' | '1Y' | '3Y' | '5Y' | 'ALL';

export type AnalystSubViewId = 'overview' | 'benchmarks' | 'tearsheet' | 'xray';

export interface AnalystTabFilters {
  timeframe: TimeframeId;
  benchmarks: string[];
  risk_free_rate: number;
  primary_benchmark?: string | null;
  custom_benchmark?: Record<string, number> | null;
}

export type TabId =
  | 'overview'
  | 'accounts'
  | 'allocation'
  | 'connections'
  | 'analyst'
  | 'tax'
  | 'spending'
  | 'real_estate'
  | 'planning';

export type AccountType =
  | 'checking'
  | 'savings'
  | 'credit_card'
  | 'taxable'
  | 'traditional_ira'
  | 'roth_ira'
  | '401k'
  | 'eu_pension'
  | 'bond'
  | 'private_note'
  | 'mortgage'
  | 'loan'
  | 'other';

export type TaxBucket =
  | 'taxable'
  | 'tax_deferred'
  | 'tax_free'
  | 'eu_pension'
  | 'cash'
  | 'debt';

export type AccountGroup = 'broker' | 'retirement' | 'bank' | 'debt';

export type AccountsGroupFilter = 'all' | 'brokers' | 'retirement' | 'banks' | 'debt';

export interface AccountTypeOption {
  value: AccountType;
  label: string;
  defaultBucket: TaxBucket;
}

export const ACCOUNT_TYPE_OPTIONS: readonly AccountTypeOption[] = [
  { value: 'taxable', label: 'Taxable Brokerage', defaultBucket: 'taxable' },
  { value: 'roth_ira', label: 'Roth IRA', defaultBucket: 'tax_free' },
  { value: 'traditional_ira', label: 'Traditional IRA', defaultBucket: 'tax_deferred' },
  { value: '401k', label: '401(k)', defaultBucket: 'tax_deferred' },
  { value: 'eu_pension', label: 'EU Pension', defaultBucket: 'eu_pension' },
  { value: 'bond', label: 'Bond Account', defaultBucket: 'taxable' },
  { value: 'checking', label: 'Checking', defaultBucket: 'cash' },
  { value: 'savings', label: 'Savings', defaultBucket: 'cash' },
  { value: 'private_note', label: 'Private Note', defaultBucket: 'cash' },
  { value: 'credit_card', label: 'Credit Card', defaultBucket: 'debt' },
  { value: 'mortgage', label: 'Mortgage', defaultBucket: 'debt' },
  { value: 'loan', label: 'Loan', defaultBucket: 'debt' },
  { value: 'other', label: 'Other', defaultBucket: 'taxable' },
];

export interface TaxBucketOption {
  value: TaxBucket;
  label: string;
}

export const TAX_BUCKET_OPTIONS: readonly TaxBucketOption[] = [
  { value: 'taxable', label: 'Taxable' },
  { value: 'tax_deferred', label: 'Tax-Deferred' },
  { value: 'tax_free', label: 'Tax-Free (Roth)' },
  { value: 'eu_pension', label: 'EU Pension' },
  { value: 'cash', label: 'Cash' },
  { value: 'debt', label: 'Debt' },
];

export const STANDARD_INVESTMENT_CATEGORIES: readonly string[] = [
  'S&P 500',
  'US Equity',
  'Growth',
  'Value',
  'Small Cap',
  'Tech',
  'Energy',
  'European Equity',
  'International Equity',
  'US Fixed Income',
  'REIT',
  'Multi-Asset',
  'Cash',
  'Single Stock',
  'Options',
  'Crypto',
];

export interface TickerCategoryMapping {
  normalized_ticker: string;
  category: string;
  source: string;
  updated_at: string;
}

export interface CategoryHoldingSummary {
  ticker: string;
  normalized_ticker: string;
  name: string;
  value_usd: number;
  weight_pct: number;
  account_count: number;
  category_locked: boolean;
}

export interface AllocationTargetInput {
  category: string;
  target_pct: number;
  drift_band_abs_pct: number;
  drift_band_rel_pct: number;
  preferred_ticker: string | null;
}

export interface SetTickerCategoryRequest {
  ticker: string;
  category?: string;
  reset_to_auto?: boolean;
}

export interface SetTickerCategoryResult {
  normalized_ticker: string;
  category?: string | null;
  new_category?: string | null;
  deleted?: boolean;
  holdings_updated: number;
}

export interface ImportTickerCategoriesRequest {
  mappings?: Array<{ ticker: string; category: string }>;
  raw_text?: string;
  apply_auto_reclassify?: boolean;
}

export interface ImportTickerCategoriesResult {
  imported_count: number;
  holdings_updated: number;
  skipped_rows: number;
  warnings: string[];
  reclassified_count: number;
}

export interface ReclassifyHoldingsResult {
  updated_count: number;
  unchanged_count: number;
  locked_count: number;
  changes: Array<Record<string, unknown>>;
}

export interface InstitutionSummaryItem {
  institution_id: string;
  name: string;
  country_group: string;
  kind: 'broker' | 'retirement' | 'bank' | 'mixed';
  has_broker?: boolean;
  has_retirement?: boolean;
  has_bank?: boolean;
  brokers_usd: number;
  retirement_usd?: number;
  cash_usd: number;
  debt_usd: number;
  total_usd: number;
  accounts_count: number;
  holdings_count: number;
  broker_accounts_count?: number;
  broker_holdings_count?: number;
  retirement_accounts_count?: number;
  retirement_holdings_count?: number;
  bank_accounts_count?: number;
  debt_accounts_count?: number;
  is_fresh_24h: boolean;
  last_synced_at: string | null;
}

export interface AccountHoldingItem {
  ticker: string;
  normalized_ticker: string;
  name: string;
  asset_category: string;
  currency: string;
  quantity: number;
  market_price_local: number;
  market_value_local: number;
  market_value_usd: number;
  market_value_eur: number;
  cost_basis_local: number;
  cost_basis_usd: number;
  unrealized_gain_usd: number | null;
  unrealized_gain_pct: number | null;
  account_weight_pct: number;
  portfolio_weight_pct: number;
  as_of_date: string | null;
  source: string | null;
  expense_ratio_bps: number | null;
  dividend_yield_pct: number | null;
  category_locked?: boolean;
}

export interface AccountDetailItem {
  id: string;
  institution_id: string;
  institution_name: string;
  country_group: string;
  external_id: string | null;
  account_suffix: string | null;
  name: string;
  display_name: string | null;
  effective_name: string;
  account_type: AccountType | string;
  tax_bucket: TaxBucket | string;
  account_group: AccountGroup;
  account_type_locked: boolean;
  institution_locked: boolean;
  currency: string;
  cash_balance_local: number;
  cash_balance_usd: number;
  cash_balance_eur: number;
  holdings_value_usd: number;
  holdings_value_eur: number;
  holdings_count: number;
  holdings_truncated?: boolean;
  total_value_usd: number;
  total_value_eur: number;
  portfolio_share_pct: number;
  balance_as_of: string | null;
  holdings_as_of: string | null;
  dedup_group: string | null;
  is_dedup_primary: boolean;
  include_in_net_worth: boolean;
  active: boolean;
  excluded_from_net_worth_reason: string | null;
  holdings: AccountHoldingItem[];
}

export interface BrokerInstitutionGroup {
  institution_id: string;
  name: string;
  connector_type: string;
  country_group: string;
  last_synced_at: string | null;
  last_sync_status: string | null;
  is_fresh_24h: boolean;
  accounts_count: number;
  holdings_count: number;
  cash_usd: number;
  holdings_usd: number;
  total_usd: number;
  total_eur: number;
  share_of_brokers_pct: number;
  currencies: Record<string, number>;
  accounts: AccountDetailItem[];
}

export interface RetirementInstitutionGroup {
  institution_id: string;
  name: string;
  connector_type: string;
  country_group: string;
  last_synced_at: string | null;
  last_sync_status: string | null;
  is_fresh_24h: boolean;
  accounts_count: number;
  holdings_count: number;
  cash_usd: number;
  holdings_usd: number;
  total_usd: number;
  total_eur: number;
  share_of_retirement_pct: number;
  currencies: Record<string, number>;
  accounts: AccountDetailItem[];
}

export interface BankInstitutionGroup {
  institution_id: string;
  name: string;
  connector_type: string;
  country_group: string;
  last_synced_at: string | null;
  last_sync_status: string | null;
  is_fresh_24h: boolean;
  accounts_count: number;
  gross_cash_usd: number;
  debt_usd: number;
  net_usd: number;
  net_eur: number;
  share_of_cash_pct: number;
  currencies: Record<string, number>;
  accounts: AccountDetailItem[];
}

export interface AvailableInstitutionItem {
  id: string;
  name: string;
  connector_type: string;
  country_group: string;
}

export interface AccountsOverviewReport {
  as_of_date: string;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  fx_warnings?: string[];
  totals: {
    brokers_usd: number;
    brokers_eur: number;
    broker_holdings_usd: number;
    broker_cash_usd: number;
    retirement_usd?: number;
    retirement_eur?: number;
    retirement_holdings_usd?: number;
    retirement_cash_usd?: number;
    investable_usd?: number;
    investable_eur?: number;
    banks_gross_cash_usd: number;
    banks_gross_cash_eur: number;
    credit_card_debt_usd: number;
    standalone_loan_debt_usd: number;
    net_cash_usd: number;
    net_cash_eur: number;
    accounts_count: number;
    broker_accounts_count: number;
    retirement_accounts_count?: number;
    bank_accounts_count: number;
    debt_accounts_count: number;
    holdings_count: number;
    unique_tickers_count: number;
    broker_unique_tickers_count?: number;
    retirement_unique_tickers_count?: number;
    zero_balance_accounts_count: number;
    dedup_excluded_count: number;
  };
  broker_institutions: BrokerInstitutionGroup[];
  retirement_institutions?: RetirementInstitutionGroup[];
  bank_institutions: BankInstitutionGroup[];
  available_institutions: AvailableInstitutionItem[];
  available_categories?: string[];
  needs_review_documents_count: number;
}

export interface AccountUpdateRequest {
  account_id: string;
  display_name?: string | null;
  account_type?: AccountType;
  tax_bucket?: TaxBucket;
  institution_id?: string;
  include_in_net_worth?: boolean;
  reset_overrides?: boolean;
  currency?: CurrencyCode;
}

export interface NetWorthSnapshotCoverage {
  covered_accounts: number;
  total_accounts: number;
  covered_properties: number;
  total_properties: number;
  coverage_pct: number;
  broker_coverage_pct: number;
  missing_sources_count: number;
  investments_split_unverified?: boolean;
}

export interface NetWorthHistoryCoverage {
  has_reconstructed: boolean;
  reconstructed_count: number;
  earliest_date: string | null;
  latest_date: string | null;
  earliest_coverage_pct: number | null;
}

export interface NetWorthSnapshot {
  as_of_date: string;
  fx_usd_per_eur: number;
  fx_usd_per_display?: number;
  brokers_usd: number;
  retirement_usd?: number;
  cash_usd: number;
  primary_residence_net_usd: number;
  rental_real_estate_net_usd: number;
  total_debt_usd: number;
  total_usd: number;
  total_eur: number;
  source: string;
  coverage?: NetWorthSnapshotCoverage | null;
}

export interface NetWorthSummary {
  as_of_date: string;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  totals: {
    total_usd: number;
    total_eur: number;
    display_total: number;
    brokers_usd: number;
    retirement_usd?: number;
    investable_usd?: number;
    cash_usd: number;
    primary_residence_net_usd: number;
    rental_real_estate_net_usd: number;
    total_debt_usd: number;
  };
  tax_buckets_usd: Record<string, number>;
  dedup_excluded_accounts: string[];
  stale_sources: string[];
  fx_warnings?: string[];
  fx_attribution_latest_period?: {
    from_date: string;
    to_date: string;
    delta_total_usd: number;
    delta_total_eur: number;
    delta_organic_eur: number;
    delta_fx_eur: number;
  } | null;
  fx_attribution_display?: {
    currency: CurrencyCode;
    from_date: string;
    to_date: string;
    start_value: number;
    end_value: number;
    delta_total_usd: number;
    delta_total: number;
    delta_organic: number;
    delta_fx: number;
  } | null;
  institution_summary?: InstitutionSummaryItem[];
  history: NetWorthSnapshot[];
  history_coverage?: NetWorthHistoryCoverage;
}

export interface RebalanceCategory {
  category: string;
  current_value_usd: number;
  current_pct: number;
  target_pct: number;
  drift_abs_pct: number;
  drift_rel_pct: number;
  drift_band_abs_pct?: number;
  drift_band_rel_pct?: number;
  has_target?: boolean;
  drift_breached: boolean;
  action: 'Buy' | 'Sell' | 'Hold';
  trade_amount_usd: number;
  preferred_ticker: string | null;
  estimated_shares: number | null;
  post_trade_value_usd: number;
  post_trade_pct: number;
  tax_note: string;
  holdings_count?: number;
  holdings?: CategoryHoldingSummary[];
}

export interface RebalancingPlan {
  read_only_notice: string;
  mode: 'cash_only' | 'tax_advantaged_first' | 'full_tax_aware';
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  total_value_usd: number;
  contribution_usd: number;
  post_trade_total_usd: number;
  target_sum_pct: number;
  drift_alerts: string[];
  concentration_alerts: Array<{
    ticker: string;
    name: string;
    value_usd: number;
    weight_pct: number;
    limit_pct: number;
    note: string;
  }>;
  residual_drift_notes: string[];
  currency_exposure_pct: Record<string, number>;
  categories: RebalanceCategory[];
  available_categories?: string[];
  uncategorized_count?: number;
}

export interface InstitutionItem {
  id: string;
  name: string;
  connector_type: string;
  country_group: string;
  require_vpn_match: boolean;
  enabled: boolean;
  sync_cadence_hours: number;
  last_synced_at: string | null;
  last_sync_status: string | null;
  last_sync_error: string | null;
  consent_expires_at: string | null;
  portal_url: string | null;
  config?: Record<string, unknown>;
  accounts_count?: number;
  has_session_id?: boolean;
  is_fresh_24h: boolean;
  has_credentials: boolean;
}

export interface GDriveFolderItem {
  folder_id: string;
  label: string;
  recursive: boolean;
  parser_hint: string;
  enabled: boolean;
  last_synced_at: string | null;
}

export interface IngestedDocItem {
  id: number;
  source_type: string;
  external_id: string | null;
  source_url: string | null;
  filename: string;
  parser_used: string | null;
  status: string;
  ingested_at: string;
}

export interface DocumentStatusCounts {
  parsed: number;
  needs_review: number;
  ignored: number;
  total: number;
}

export interface IngestedDocPreview extends IngestedDocItem {
  mime_type?: string | null;
  extracted_summary?: Record<string, unknown> | null;
  raw_preview_text?: string | null;
  preview_truncated?: boolean;
}

export type CredentialChecklistStatus =
  | 'ready'
  | 'missing'
  | 'invalid'
  | 'config_missing'
  | 'info'
  | 'optional'
  | 'deprecated';

export type CredentialChecklistActionType =
  | 'prefill_keyring'
  | 'enable_banking_sca'
  | 'robinhood_oauth'
  | 'plaid_link'
  | 'edit_institution'
  | 'none';

export interface CredentialChecklistItem {
  key_id: string;
  scope: 'shared' | 'institution';
  connector_type: string;
  secret_id: string;
  field: string;
  required: boolean;
  status: CredentialChecklistStatus;
  kind: 'keyring_key' | 'oauth_or_sca_flow' | 'institution_config' | 'antigravity_plugin';
  action_type: CredentialChecklistActionType;
  portability: 'reusable' | 'session_or_rotating' | 'plugin_signin' | 'deprecated';
  used_by_institutions: string[];
  institution_enabled: boolean;
  was_configured_on_source: boolean | null;
  included_in_encrypted_bundle: boolean;
  hint: string;
}

export interface CredentialChecklistSummary {
  total: number;
  ready: number;
  missing: number;
  invalid: number;
  config_missing: number;
  info: number;
  optional: number;
  deprecated: number;
  action_required: number;
}

export interface BackupFileSummary {
  filename: string;
  location: 'backups' | 'imports';
  path: string;
  size_bytes: number;
  modified_at: string;
  kind: 'zip_backup' | 'raw_sqlite';
  export_scope: 'full' | 'connections_config' | null;
  schema_version: number | null;
  source_data_mode: 'live' | 'demo' | null;
  has_encrypted_credentials: boolean;
  is_pre_import_backup: boolean;
}

export interface BackupInspectionReport {
  status: 'ok';
  source_kind: 'zip_backup' | 'raw_sqlite';
  filename: string;
  size_bytes: number;
  export_scope: 'full' | 'connections_config';
  exported_at: string | null;
  app_version: string | null;
  source_data_mode: 'live' | 'demo' | 'unknown';
  active_data_mode: 'live' | 'demo';
  compatible: boolean;
  needs_app_upgrade: boolean;
  detected_schema_version: number;
  current_schema_version: number;
  migration_required: boolean;
  pending_migrations: string[];
  can_full_restore: boolean;
  can_connections_only: boolean;
  has_encrypted_credentials: boolean;
  encrypted_credentials_count: number;
  encrypted_credential_keys: string[];
  keyring_status?: KeyringStatus;
  summary: Record<string, number>;
  connections_preview: {
    institutions: Array<{
      id: string;
      name: string;
      connector_type: string;
      country_group: string;
      enabled: boolean;
      require_vpn_match: boolean;
    }>;
    gdrive_folders: Array<{
      folder_id: string;
      label: string;
      parser_hint: string;
    }>;
    country_groups: string[];
  };
  credential_setup_checklist: CredentialChecklistItem[];
  credential_setup_summary: CredentialChecklistSummary;
  warnings: string[];
}

export interface BackupImportResult {
  status: 'imported';
  import_mode: 'full' | 'connections_only' | 'credentials_only';
  filename: string;
  pre_import_backup_path: string | null;
  migrations_applied: string[];
  from_schema_version: number;
  to_schema_version: number;
  legacy_sessions_scrubbed: number;
  imported_summary: Record<string, number>;
  conflicts: string[];
  credentials_imported: number;
  credentials_skipped_existing: number;
  encrypted_credentials_skipped: boolean;
  keyring_status?: KeyringStatus;
  credential_setup_checklist: CredentialChecklistItem[];
  credential_setup_summary: CredentialChecklistSummary;
  warnings: string[];
}

export interface PluginUpdateStatus {
  current_version: string;
  running_version: string;
  install_mode: 'release_managed' | 'git_checkout' | 'marketplace_readonly' | 'unknown';
  can_self_update: boolean;
  auto_check_updates: boolean;
  ui_bundle_present: boolean;
  last_checked_at: string | null;
  latest_version: string | null;
  latest_tag: string | null;
  update_available: boolean;
  release_url: string | null;
  release_notes: string;
  published_at: string | null;
  pending_restart_version: string | null;
  should_auto_check: boolean;
  cached?: boolean;
  message?: string;
}

export interface PluginUpdateInstallResult {
  status: 'updated' | 'up_to_date' | 'managed_by_marketplace';
  install_mode: PluginUpdateStatus['install_mode'];
  previous_version: string;
  new_version: string;
  file_count?: number;
  sha256?: string;
  ui_updated: boolean;
  ui_method?: string;
  venv_prewarmed?: boolean;
  restart_required: boolean;
  release_url?: string | null;
  message: string;
  warnings?: string[];
  plugin_update?: PluginUpdateStatus;
}

export type KeyringState = 'unlocked' | 'locked' | 'unavailable' | 'in_memory';

export interface KeyringStatus {
  available: boolean;
  state: KeyringState;
  backend: string;
  reason: string | null;
  unlock_hint: string | null;
}

export interface ConnectionsPayload {
  data_mode: 'demo' | 'live';
  imports_dir: string;
  backups_dir?: string;
  current_schema_version?: number;
  ip_preflight_enabled: boolean;
  keyring_status?: KeyringStatus;
  plugin_update?: PluginUpdateStatus | null;
  country_groups: Record<string, { label: string; expected_ip_countries: string[] }>;
  institutions: InstitutionItem[];
  institutions_by_country: Record<string, InstitutionItem[]>;
  shared_enable_banking?: {
    has_private_key: boolean;
    has_app_id: boolean;
    ready: boolean;
  };
  shared_plaid?: {
    has_client_id: boolean;
    has_secret: boolean;
    has_sandbox_secret?: boolean;
    client_id_valid?: boolean;
    secret_valid?: boolean;
    sandbox_secret_valid?: boolean;
    production_ready?: boolean;
    sandbox_ready?: boolean;
    ready: boolean;
  };
  gdrive_folders: GDriveFolderItem[];
  gdrive_standalone_oauth_configured: boolean;
  recent_documents: IngestedDocItem[];
  document_status_counts?: DocumentStatusCounts;
  backups?: BackupFileSummary[];
  credential_setup_checklist?: CredentialChecklistItem[];
  credential_setup_summary?: CredentialChecklistSummary;
}

export type SyncItemStatus =
  | 'ok'
  | 'skipped_fresh'
  | 'needs_consent'
  | 'vpn_mismatch'
  | 'error';

export type SyncOverallStatus = 'ok' | 'partial' | 'blocked_vpn';

export interface SyncSourceResult {
  institution_id: string;
  status: SyncItemStatus;
  accounts_updated: number;
  holdings_updated: number;
  transactions_added: number;
  documents_ingested: number;
  warnings: string[];
  error: string | null;
  synced_at: string;
}

export interface SyncTargetPreview {
  institution_id: string;
  name: string;
  connector_type: string;
  is_fresh_24h: boolean;
  require_vpn_match: boolean;
  has_credentials: boolean;
}

export interface SyncSessionState {
  id: number;
  phase: 'running' | 'completed' | 'error';
  scopeType?: 'country' | 'institution';
  country: string;
  countryLabel: string;
  institutionId?: string | null;
  institutionName?: string | null;
  force: boolean;
  ipPreflightEnabled: boolean;
  startedAtMs: number;
  finishedAtMs: number | null;
  targets: SyncTargetPreview[];
  overallStatus: SyncOverallStatus | null;
  detectedIpCountry: string | null;
  results: SyncSourceResult[];
  errorMessage: string | null;
}

export interface XRaySlice {
  name: string;
  value_usd: number;
  weight_pct: number;
}

export interface TopHoldingItem {
  ticker: string;
  name: string;
  category: string;
  currency: string;
  quantity: number;
  value_usd: number;
  weight_pct: number;
  unrealized_gain_usd: number | null;
  unrealized_gain_pct: number | null;
  expense_ratio_bps: number | null;
  dividend_yield_pct: number | null;
  geography: string;
  sector: string;
  trailing_beta?: number | null;
  trailing_volatility_pct?: number | null;
  trailing_r_squared_pct?: number | null;
}

export interface BenchmarkComparison {
  symbol: string;
  label: string;
  available: boolean;
  observations?: number;
  total_return_pct: number | null;
  cagr_pct: number | null;
  volatility_pct: number | null;
  sharpe_ratio: number | null;
  max_drawdown_pct: number | null;
  beta: number | null;
  alpha_ann_pct: number | null;
  alpha_t_stat?: number | null;
  correlation: number | null;
  r_squared_pct?: number | null;
  low_r_squared?: boolean;
  tracking_error_pct?: number | null;
  information_ratio?: number | null;
  treynor_ratio?: number | null;
  up_capture_pct?: number | null;
  down_capture_pct?: number | null;
  capture_ratio?: number | null;
  up_periods?: number;
  down_periods?: number;
  batting_average_pct?: number | null;
  excess_return_pct: number | null;
  note: string | null;
}

export interface ReturnDistributionStats {
  observations: number;
  positive_periods_pct: number | null;
  best_period_pct: number | null;
  best_period_date: string | null;
  worst_period_pct: number | null;
  worst_period_date: string | null;
  avg_up_period_pct: number | null;
  avg_down_period_pct: number | null;
  gain_loss_ratio: number | null;
  skewness: number | null;
  var_95_pct: number | null;
  cvar_95_pct: number | null;
  var_eligible: boolean;
  min_var_samples: number;
}

export interface AnalystFxAttribution {
  display_currency: CurrencyCode;
  local_usd_twr_pct: number;
  display_twr_pct: number;
  fx_return_pct: number;
  fx_impact_pct: number;
}

export interface CalendarYearReturnRow {
  year: number;
  is_partial: boolean;
  is_ytd: boolean;
  portfolio_pct: number | null;
  benchmarks: Record<string, number | null>;
}

export interface MonthlyReturnCell {
  year: number;
  month: number;
  return_pct: number;
}

export interface RollingMetricPoint {
  date: string;
  volatility_pct: number | null;
  sharpe_ratio: number | null;
  beta: number | null;
  alpha_ann_pct: number | null;
  r_squared_pct: number | null;
}

export interface ConcentrationMetrics {
  herfindahl_index: number;
  hhi_score: number;
  effective_holdings_count: number;
  top_5_weight_pct: number;
  top_10_weight_pct: number;
  tier: string;
}

export interface HoldingsRiskSummary {
  available: boolean;
  benchmark_symbol: string;
  benchmark_label: string;
  coverage_pct: number;
  covered_holdings_count: number;
  total_holdings_count: number;
  observations: number;
  lookback_start: string | null;
  lookback_end: string | null;
  volatility_pct: number | null;
  weighted_avg_holding_vol_pct: number | null;
  diversification_benefit_pct: number | null;
  beta: number | null;
  r_squared_pct: number | null;
  correlation: number | null;
  note: string | null;
}

export interface PortfolioPerformance {
  timeframe: TimeframeId;
  currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  start_date: string | null;
  end_date: string | null;
  data_points: number;
  series_frequency: string;
  stats_frequency?: string;
  stats_observations?: number;
  resampled_for_stats?: boolean;
  primary_benchmark?: string | null;
  risk_free_rate_pct: number;
  metrics: {
    twr_pct: number | null;
    xirr_pct: number | null;
    cagr_pct: number | null;
    timing_gap_pct?: number | null;
    volatility_pct: number | null;
    sharpe_ratio: number | null;
    sortino_ratio: number | null;
    calmar_ratio?: number | null;
    ulcer_index_pct?: number | null;
    ulcer_performance_index?: number | null;
    omega_ratio?: number | null;
    max_drawdown_pct: number | null;
    drawdown_detail: {
      max_drawdown_pct: number;
      peak_date: string;
      trough_date: string;
      recovery_date: string | null;
      recovery_days: number | null;
    } | null;
    return_distribution?: ReturnDistributionStats | null;
  };
  fx_attribution?: AnalystFxAttribution | null;
  benchmarks: BenchmarkComparison[];
  available_benchmarks: string[];
  growth_series: Array<Record<string, string | number | null>>;
  underwater_series: Array<{ date: string; drawdown_pct: number; [symbol: string]: string | number | null }>;
  calendar_returns?: CalendarYearReturnRow[];
  monthly_returns?: MonthlyReturnCell[];
  rolling_window_label?: string | null;
  rolling_benchmark?: string | null;
  rolling_series?: RollingMetricPoint[];
  correlation_matrix: Record<string, Record<string, number | null>>;
  correlation_labels?: Record<string, string>;
  xray: {
    total_investable_usd: number;
    total_investable_eur: number;
    holdings_count: number;
    weighted_expense_ratio_bps: number;
    mer_coverage_pct?: number;
    estimated_annual_fee_usd: number;
    weighted_dividend_yield_pct: number;
    yield_coverage_pct?: number;
    estimated_annual_dividends_usd: number;
    concentration?: ConcentrationMetrics;
    holdings_risk?: HoldingsRiskSummary;
    currency_breakdown: XRaySlice[];
    geography_breakdown: XRaySlice[];
    sector_breakdown: XRaySlice[];
    asset_category_breakdown: XRaySlice[];
    concentration_alerts: Array<{
      ticker: string;
      name: string;
      value_usd: number;
      weight_pct: number;
      limit_pct: number;
      note: string;
    }>;
    top_holdings: TopHoldingItem[];
  };
  warnings: string[];
  advisory_disclaimer: string;
}

export type {
  TaxLossHarvestingReport,
  TaxPlanSimulation,
  TaxTabFilters,
} from './components/TaxTab';

export type {
  SpendingAnalysisReport,
  SpendingTabFilters,
} from './components/spending/types';

export type {
  BankReconciliationSummary,
  PortfolioAnnualHistoryRow,
  PropertyAnnualHistoryRow,
  PropertyCostSources,
  PropertyExpenseBreakdown,
  PropertyLedgerEntryItem,
  PropertyPortalItem,
  RealEstateSummaryReport,
} from './components/realEstate/types';

export type {
  AccumulationPlanReport,
  DrawdownCashflowRow,
  DrawdownSimulationReport,
  PlanningTabFilters,
  SafeWithdrawalGuide,
  SafeWithdrawalTier,
} from './components/PlanningTab';
export type { WithdrawalStrategyId } from './components/planning/strategyGuides';

export interface CountryGroupConfigItem {
  label: string;
  expected_ip_countries: string[];
}

export interface PlanningAssumptionsConfig {
  birth_date: string | null;
  current_age: number;
  retirement_age: number;
  life_expectancy: number;
  annual_spend: number;
  annual_spend_currency: CurrencyCode;
  expected_equity_return_real: number;
  expected_bond_return_real: number;
  equity_volatility: number;
  bond_volatility: number;
  inflation_rate: number;
  withdrawal_strategy: 'fixed_real' | 'guardrails' | 'vpw';
  social_security_age: number;
  social_security_annual_usd: number;
  eu_pension_age: number;
  eu_pension_annual_eur: number;
  rental_vacancy_rate?: number;
  rental_maintenance_pct?: number;
  rental_capex_pct?: number;
  rental_management_fee_pct?: number;
  rental_real_growth_rate?: number;
  effective_income_tax_rate?: number;
  capital_gains_tax_rate?: number;
}

export interface UserProfileConfig {
  base_currency: CurrencyCode;
  secondary_currency: CurrencyCode;
  tax_residency_pack: 'US' | 'ES' | 'US_ES' | 'EU_GENERIC';
  ip_preflight_enabled: boolean;
  /** Edited exclusively via ConnectionsTab -> PluginUpdatesCard (not duplicated in SettingsDialog). */
  auto_check_updates?: boolean;
  default_sync_cadence_hours: number;
  country_groups: Record<string, CountryGroupConfigItem>;
  allocation_targets?: AllocationTargetInput[];
  swap_pairs: Record<string, string[]>;
  planning_assumptions: PlanningAssumptionsConfig;
}

export type SettingsSectionId = 'general' | 'planning' | 'swap_pairs' | 'country_groups';

export interface HostBridge {
  canMessage: boolean;
  canUpdateContext: boolean;
  canOpenLinks: boolean;
  callServerTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  sendMessage: (text: string) => Promise<void>;
  updateModelContext: (text: string) => Promise<void>;
  openLink: (url: string) => Promise<void>;
}

// Runtime formatting and URL helpers live in `lib/format.ts` and `lib/url.ts`;
// re-exported here for backward compatibility across tabs and tests.
export {
  convertUsdToDisplay,
  formatMoney,
  formatSignedCurrency,
  resolveCurrencyFxRate,
} from './lib/format';
export { isSafeHttpUrl } from './lib/url';
