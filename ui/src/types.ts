export type CurrencyCode = 'USD' | 'EUR';

export type TimeframeId = '1M' | '3M' | 'YTD' | '1Y' | '3Y' | '5Y' | 'ALL';

export type TabId =
  | 'overview'
  | 'allocation'
  | 'connections'
  | 'analyst'
  | 'tax'
  | 'spending'
  | 'real_estate'
  | 'planning';

export interface NetWorthSnapshot {
  as_of_date: string;
  fx_usd_per_eur: number;
  brokers_usd: number;
  cash_usd: number;
  primary_residence_net_usd: number;
  rental_real_estate_net_usd: number;
  total_debt_usd: number;
  total_usd: number;
  total_eur: number;
  source: string;
}

export interface NetWorthSummary {
  as_of_date: string;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_as_of: string;
  totals: {
    total_usd: number;
    total_eur: number;
    display_total: number;
    brokers_usd: number;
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
  history: NetWorthSnapshot[];
}

export interface RebalanceCategory {
  category: string;
  current_value_usd: number;
  current_pct: number;
  target_pct: number;
  drift_abs_pct: number;
  drift_rel_pct: number;
  drift_breached: boolean;
  action: 'Buy' | 'Sell' | 'Hold';
  trade_amount_usd: number;
  preferred_ticker: string | null;
  estimated_shares: number | null;
  post_trade_value_usd: number;
  post_trade_pct: number;
  tax_note: string;
}

export interface RebalancingPlan {
  read_only_notice: string;
  mode: 'cash_only' | 'tax_advantaged_first' | 'full_tax_aware';
  fx_usd_per_eur: number;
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

export interface ConnectionsPayload {
  data_mode: 'demo' | 'live';
  imports_dir: string;
  ip_preflight_enabled: boolean;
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
  country: string;
  countryLabel: string;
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
}

export interface BenchmarkComparison {
  symbol: string;
  label: string;
  available: boolean;
  total_return_pct: number | null;
  cagr_pct: number | null;
  volatility_pct: number | null;
  sharpe_ratio: number | null;
  max_drawdown_pct: number | null;
  beta: number | null;
  alpha_ann_pct: number | null;
  correlation: number | null;
  excess_return_pct: number | null;
  note: string | null;
}

export interface PortfolioPerformance {
  timeframe: TimeframeId;
  currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_as_of: string;
  start_date: string | null;
  end_date: string | null;
  data_points: number;
  series_frequency: string;
  risk_free_rate_pct: number;
  metrics: {
    twr_pct: number | null;
    xirr_pct: number | null;
    cagr_pct: number | null;
    volatility_pct: number | null;
    sharpe_ratio: number | null;
    sortino_ratio: number | null;
    max_drawdown_pct: number | null;
    drawdown_detail: {
      max_drawdown_pct: number;
      peak_date: string;
      trough_date: string;
      recovery_date: string | null;
      recovery_days: number | null;
    } | null;
  };
  benchmarks: BenchmarkComparison[];
  available_benchmarks: string[];
  growth_series: Array<Record<string, string | number | null>>;
  underwater_series: Array<{ date: string; drawdown_pct: number }>;
  correlation_matrix: Record<string, Record<string, number | null>>;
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
} from './components/SpendingTab';

export type { RealEstateSummaryReport } from './components/RealEstateTab';

export type {
  AccumulationPlanReport,
  DrawdownSimulationReport,
  PlanningTabFilters,
} from './components/PlanningTab';

export interface HostBridge {
  canMessage: boolean;
  canUpdateContext: boolean;
  canOpenLinks: boolean;
  callServerTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  sendMessage: (text: string) => Promise<void>;
  updateModelContext: (text: string) => Promise<void>;
  openLink: (url: string) => Promise<void>;
}

export function formatSignedCurrency(amount: number, currency: CurrencyCode, decimals = 0): string {
  const symbol = currency === 'EUR' ? '€' : '$';
  const abs = Math.abs(amount);
  const formatted = abs.toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
  return `${amount < 0 ? '-' : ''}${symbol}${formatted}`;
}

export function formatMoney(usdAmount: number, currency: CurrencyCode, fxUsdPerEur: number): string {
  const rate = fxUsdPerEur > 0 ? fxUsdPerEur : 1.1;
  const val = currency === 'EUR' ? usdAmount / rate : usdAmount;
  return formatSignedCurrency(val, currency, 0);
}
