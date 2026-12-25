import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  App,
  detectStaleServerPayload,
  EXPECTED_SERVER_API_VERSION,
  extractMissingServerTool,
  extractStructured,
  getMissingTabKeys,
  isTabId,
  REQUIRED_APP_TOOLS,
} from '../App';
import {
  AccountsOverviewReport,
  AccumulationPlanReport,
  ConnectionsPayload,
  DrawdownSimulationReport,
  HostBridge,
  NetWorthSummary,
  PortfolioPerformance,
  RealEstateSummaryReport,
  RebalancingPlan,
  SpendingAnalysisReport,
  TaxLossHarvestingReport,
  TaxPlanSimulation,
} from '../types';
import { legendLabels } from './fixtures';

const SAMPLE_NW: NetWorthSummary = {
  as_of_date: '2026-11-27',
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  totals: {
    total_usd: 1140000,
    total_eur: 1000000,
    display_total: 1140000,
    brokers_usd: 750000,
    cash_usd: 80000,
    primary_residence_net_usd: 200000,
    rental_real_estate_net_usd: 110000,
    total_debt_usd: 300000,
  },
  tax_buckets_usd: { taxable: 500000, tax_free: 250000 },
  dedup_excluded_accounts: ['Demo Shadow Copy'],
  stale_sources: [],
  history: [
    {
      as_of_date: '2026-09-30',
      fx_usd_per_eur: 1.12,
      brokers_usd: 720000,
      cash_usd: 75000,
      primary_residence_net_usd: 195000,
      rental_real_estate_net_usd: 105000,
      total_debt_usd: 305000,
      total_usd: 1095000,
      total_eur: 977679,
      source: 'demo',
    },
  ],
};

const EMPTY_NW: NetWorthSummary = {
  ...SAMPLE_NW,
  totals: {
    total_usd: 0,
    total_eur: 0,
    display_total: 0,
    brokers_usd: 0,
    cash_usd: 0,
    primary_residence_net_usd: 0,
    rental_real_estate_net_usd: 0,
    total_debt_usd: 0,
  },
  history: [],
};

const SAMPLE_REBAL: RebalancingPlan = {
  read_only_notice: 'Read-only rebalancing plan. No trades have been placed or drafted.',
  mode: 'cash_only',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  total_value_usd: 100000,
  contribution_usd: 10000,
  post_trade_total_usd: 110000,
  target_sum_pct: 100,
  drift_alerts: ['S&P 500: 60.0% vs target 50.0% (drift +10.0%)'],
  concentration_alerts: [],
  residual_drift_notes: ['US Fixed Income: $1,500 overweight remains in taxable accounts.'],
  currency_exposure_pct: { USD: 100 },
  categories: [
    {
      category: 'S&P 500',
      current_value_usd: 60000,
      current_pct: 60,
      target_pct: 50,
      drift_abs_pct: 10,
      drift_rel_pct: 20,
      drift_breached: true,
      action: 'Hold',
      trade_amount_usd: 0,
      preferred_ticker: 'VOO',
      estimated_shares: null,
      post_trade_value_usd: 60000,
      post_trade_pct: 54.55,
      tax_note: '',
    },
    {
      category: 'International Equity',
      current_value_usd: 40000,
      current_pct: 40,
      target_pct: 50,
      drift_abs_pct: -10,
      drift_rel_pct: -20,
      drift_breached: true,
      action: 'Buy',
      trade_amount_usd: 10000,
      preferred_ticker: 'VEA',
      estimated_shares: 185.19,
      post_trade_value_usd: 50000,
      post_trade_pct: 45.45,
      tax_note: 'Deploy new cash (zero tax drag)',
    },
  ],
};

const SAMPLE_CONNECTIONS: ConnectionsPayload = {
  data_mode: 'demo',
  imports_dir: '/tmp/imports',
  ip_preflight_enabled: true,
  country_groups: {
    GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
    US: { label: 'United States', expected_ip_countries: ['US'] },
  },
  institutions: [
    {
      id: 'demo_ibkr',
      name: 'Demo Global Broker',
      connector_type: 'ibkr_flex',
      country_group: 'US',
      require_vpn_match: true,
      enabled: true,
      sync_cadence_hours: 24,
      last_synced_at: '2026-11-27T12:00:00Z',
      last_sync_status: 'vpn_mismatch',
      last_sync_error: 'VPN pre-flight blocked: connect US VPN.',
      consent_expires_at: new Date(Date.now() + 7 * 86400_000).toISOString(),
      portal_url: 'https://portal.example.com',
      is_fresh_24h: false,
      has_credentials: true,
    },
  ],
  institutions_by_country: {},
  gdrive_folders: [
    {
      folder_id: 'DEMO_FOLDER_RENTALS',
      label: 'Demo Rental Owner Statements',
      recursive: true,
      parser_hint: 'appfolio_pdf',
      enabled: true,
      last_synced_at: '2026-11-27T12:00:00Z',
    },
  ],
  gdrive_standalone_oauth_configured: false,
  recent_documents: [],
};

const SAMPLE_ANALYST: PortfolioPerformance = {
  timeframe: '1Y',
  currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  start_date: '2025-11-27',
  end_date: '2026-11-27',
  data_points: 5,
  series_frequency: 'quarterly',
  risk_free_rate_pct: 4.0,
  metrics: {
    twr_pct: 14.5,
    xirr_pct: 14.2,
    cagr_pct: 14.5,
    volatility_pct: 11.2,
    sharpe_ratio: 0.94,
    sortino_ratio: 1.48,
    max_drawdown_pct: -4.2,
    drawdown_detail: {
      max_drawdown_pct: -4.2,
      peak_date: '2026-03-31',
      trough_date: '2026-06-30',
      recovery_date: '2026-09-30',
      recovery_days: 183,
    },
  },
  benchmarks: [
    {
      symbol: '^GSPC',
      label: 'S&P 500',
      available: true,
      total_return_pct: 12.0,
      cagr_pct: 12.0,
      volatility_pct: 13.5,
      sharpe_ratio: 0.62,
      max_drawdown_pct: -6.1,
      beta: 0.82,
      alpha_ann_pct: 3.9,
      correlation: 0.91,
      excess_return_pct: 2.5,
      note: null,
    },
  ],
  available_benchmarks: ['^GSPC', '^NDX', 'VT', 'VGK', 'AGG', '60/40'],
  growth_series: [
    { date: '2025-11-27', portfolio: 10000, '^GSPC': 10000 },
    { date: '2026-11-27', portfolio: 11450, '^GSPC': 11200 },
  ],
  underwater_series: [
    { date: '2025-11-27', drawdown_pct: 0 },
    { date: '2026-06-30', drawdown_pct: -4.2 },
    { date: '2026-11-27', drawdown_pct: 0 },
  ],
  correlation_matrix: { Portfolio: { Portfolio: 1, '^GSPC': 0.91 } },
  xray: {
    total_investable_usd: 750000,
    total_investable_eur: 657895,
    holdings_count: 6,
    weighted_expense_ratio_bps: 6.4,
    estimated_annual_fee_usd: 480,
    weighted_dividend_yield_pct: 2.15,
    estimated_annual_dividends_usd: 16125,
    currency_breakdown: [
      { name: 'USD', value_usd: 650000, weight_pct: 86.7 },
      { name: 'EUR', value_usd: 100000, weight_pct: 13.3 },
    ],
    geography_breakdown: [{ name: 'US', value_usd: 550000, weight_pct: 73.3 }],
    sector_breakdown: [{ name: 'Broad', value_usd: 500000, weight_pct: 66.7 }],
    asset_category_breakdown: [{ name: 'S&P 500', value_usd: 300000, weight_pct: 40.0 }],
    concentration_alerts: [
      {
        ticker: 'ACME',
        name: 'Acme Tech Corp',
        value_usd: 118250,
        weight_pct: 15.8,
        limit_pct: 10.0,
        note: 'Single-stock weight exceeds 10% threshold.',
      },
    ],
    top_holdings: [
      {
        ticker: 'VOO',
        name: 'Vanguard S&P 500 ETF',
        category: 'S&P 500',
        currency: 'USD',
        quantity: 560,
        value_usd: 313600,
        weight_pct: 41.8,
        unrealized_gain_usd: 92400,
        unrealized_gain_pct: 41.8,
        expense_ratio_bps: 3.0,
        dividend_yield_pct: 1.3,
        geography: 'US',
        sector: 'Broad',
      },
    ],
  },
  warnings: [],
  advisory_disclaimer: 'Analytical planning estimates only.',
};

const ANALYST_TWO_BENCHMARKS: PortfolioPerformance = {
  ...SAMPLE_ANALYST,
  benchmarks: [
    ...SAMPLE_ANALYST.benchmarks,
    { ...SAMPLE_ANALYST.benchmarks[0], symbol: '^NDX', label: 'Nasdaq-100' },
  ],
};

const SAMPLE_TLH: TaxLossHarvestingReport = {
  as_of_date: '2026-11-27',
  tax_residency_pack: 'US_ES',
  fx_usd_per_eur: 1.14,
  min_loss_usd: 500,
  min_loss_pct: 5,
  read_only_notice: 'Read-only tax-loss harvesting analysis. No trades have been placed or drafted.',
  summary: {
    total_taxable_lots: 6,
    harvestable_lots_count: 2,
    clean_harvestable_count: 1,
    wash_sale_blocked_count: 1,
    total_harvestable_loss_usd: 9910,
    clean_harvestable_loss_usd: 4960,
    estimated_tax_savings_usd: 744,
  },
  opportunities: [
    {
      lot_id: 1,
      account_id: 'demo_ibkr_taxable',
      account_name: 'Demo Global Broker',
      ticker: 'VNQ',
      acquired_date: '2024-03-10',
      holding_period: 'long_term',
      holding_days: 992,
      quantity: 400,
      cost_basis_usd: 40000,
      market_value_usd: 35040,
      unrealized_gain_usd: -4960,
      unrealized_gain_pct: -12.4,
      wash_sale_risk: false,
      regla_antiaplicacion_risk: false,
      conflicting_transactions: [],
      safe_after_date: null,
      status: 'ready',
      swap_candidates: ['SCHH', 'IYR'],
      estimated_tax_savings_usd: 744,
      note: 'Ready for manual tax-loss harvest.',
    },
    {
      lot_id: 2,
      account_id: 'demo_ibkr_taxable',
      account_name: 'Demo Global Broker',
      ticker: 'BND',
      acquired_date: '2024-05-01',
      holding_period: 'long_term',
      holding_days: 940,
      quantity: 500,
      cost_basis_usd: 40950,
      market_value_usd: 36000,
      unrealized_gain_usd: -4950,
      unrealized_gain_pct: -12.09,
      wash_sale_risk: true,
      regla_antiaplicacion_risk: true,
      conflicting_transactions: [
        {
          tx_id: 10,
          account_id: 'demo_schwab_ira',
          account_name: 'Demo Traditional IRA',
          account_bucket: 'tax_deferred',
          booking_date: '2026-11-17',
          tx_type: 'dividend',
          description: 'DRIP reinvest BND',
          rule: 'US_IRS_1091_30D+ES_ANTI_APLICACION_60D',
          safe_after_date: '2027-01-17',
        },
      ],
      safe_after_date: '2027-01-17',
      status: 'wash_sale_blocked',
      swap_candidates: ['AGG', 'SCHZ'],
      estimated_tax_savings_usd: 742.5,
      note: 'IRA wash-sale conflict (Rev. Rul. 2008-5).',
    },
  ],
  warnings: [],
  advisory_disclaimer: 'Informational planning estimate only — consult a qualified CPA.',
};

const SAMPLE_TAX_PLAN: TaxPlanSimulation = {
  tax_year: 2026,
  tax_residency_pack: 'US_ES',
  fx_usd_per_eur: 1.14,
  ytd_summary: {
    realized_st_gain_usd: 600,
    realized_lt_gain_usd: 1400,
    dividends_usd: 850,
    interest_usd: 210,
    taxes_withheld_usd: 125,
    ingested_tax_forms: [],
  },
  gain_harvest_candidates: [],
  roth_conversion_plan: {
    requested_conversion_usd: 0,
    tax_deferred_balance_usd: 193860,
    current_age: 42,
    rmd_start_age: 73,
    years_until_rmd: 31,
    estimated_conversion_tax_usd: 0,
    projected_annual_schedule: [],
  },
  asset_location_audit: [],
  cross_border_watchpoints: [
    {
      code: 'FBAR',
      jurisdiction: 'US',
      severity: 'high',
      triggered: true,
      title: 'US FBAR (FinCEN Form 114) Foreign Accounts',
      detail: 'Aggregate non-US accounts exceed $10,000.',
      threshold_usd: 10000,
      observed_usd: 125000,
    },
  ],
  advisory_disclaimer: 'Informational planning estimate only — consult a qualified CPA.',
};

const SAMPLE_SPENDING: SpendingAnalysisReport = {
  start_date: '2026-08-29',
  end_date: '2026-11-27',
  months_covered: 3.0,
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  include_pending: false,
  summary: {
    total_spend_usd: 9000,
    total_spend_eur: 7894.74,
    total_income_usd: 21000,
    total_income_eur: 18421.05,
    net_savings_usd: 12000,
    monthly_burn_usd: 3000,
    monthly_burn_eur: 2631.58,
    monthly_income_usd: 7000,
    savings_rate_pct: 57.14,
    internal_transfers_excluded_count: 2,
    internal_transfers_excluded_usd: 2280,
    recurring_monthly_usd: 114,
  },
  by_category: [
    {
      category: 'Groceries',
      total_usd: 3000,
      total_eur: 2631.58,
      monthly_avg_usd: 1000,
      share_pct: 33.33,
      tx_count: 12,
    },
  ],
  by_currency: [
    { currency: 'EUR', spend_local: 5000, spend_usd: 5700, share_pct: 63.33 },
    { currency: 'USD', spend_local: 3300, spend_usd: 3300, share_pct: 36.67 },
  ],
  monthly_trend: [
    { month: '2026-10', spend_usd: 3000, income_usd: 7000, net_usd: 4000, spend_eur: 2631.58, income_eur: 6140.35 },
  ],
  recurring_charges: [
    {
      merchant: 'Cloud Hosting EU',
      category: 'Subscriptions',
      cadence: 'monthly',
      avg_amount_usd: 114,
      annualized_usd: 1368,
      occurrences: 3,
      last_date: '2026-11-15',
    },
  ],
  transactions: [
    {
      id: 101,
      account_id: 'demo_es_checking',
      account_name: 'Demo EU Checking',
      booking_date: '2026-11-20',
      merchant: 'Demo Market',
      description: 'Weekly groceries',
      category: 'Groceries',
      tx_type: 'spend',
      amount_local: -120,
      currency: 'EUR',
      amount_usd: -136.8,
      amount_eur: -120,
      is_internal_transfer: false,
      is_recurring: false,
    },
  ],
  transactions_total_count: 1,
  category_rules: [{ id: 1, pattern: 'Demo Market', category: 'Groceries', tx_type: null, priority: 10 }],
  warnings: [],
  advisory_disclaimer: 'Spending analytics are deterministic estimates.',
};

const SAMPLE_REAL_ESTATE: RealEstateSummaryReport = {
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  summary: {
    total_real_estate_value_usd: 950000,
    total_mortgage_debt_usd: 350000,
    primary_residence_equity_usd: 350000,
    rental_equity_usd: 250000,
    rental_annual_noi_usd: 26000,
    rental_annual_debt_service_usd: 13000,
    rental_annual_net_cashflow_usd: 13000,
    portfolio_cap_rate_pct: 6.5,
    portfolio_roe_pct: 5.2,
    rental_count: 1,
    primary_residence_count: 1,
  },
  primary_residences: [
    {
      id: 'demo_primary_home',
      name: 'Demo Primary Residence (EUR)',
      property_role: 'primary_residence',
      country: 'ES',
      currency: 'EUR',
      estimated_value_local: 482456,
      estimated_value_usd: 550000,
      mortgage_balance_usd: 200000,
      equity_usd: 350000,
      ltv_pct: 36.36,
      annual_carrying_cost_usd: 14000,
      mortgages: [],
      excluded_from_rental_noi: true,
    },
  ],
  rentals: [
    {
      id: 'demo_us_rental',
      name: 'Demo US Managed Rental',
      property_role: 'managed_rental',
      property_manager: 'AppFolio',
      country: 'US',
      currency: 'USD',
      estimated_value_local: 400000,
      estimated_value_usd: 400000,
      mortgage_balance_usd: 150000,
      equity_usd: 250000,
      ltv_pct: 37.5,
      cashflow_basis: 'observed_statements',
      months_observed: 3,
      annual_gross_rent_usd: 32000,
      annual_operating_expenses_usd: 6000,
      annual_noi_usd: 26000,
      annual_capex_usd: 0,
      annual_debt_service_usd: 13000,
      annual_net_cashflow_usd: 13000,
      cap_rate_pct: 6.5,
      cash_on_equity_roe_pct: 5.2,
      dscr: 2.0,
      mortgages: [],
      recent_statements: [],
    },
  ],
  warnings: [],
  advisory_disclaimer: 'Real estate estimates only.',
};

const SAMPLE_ACCUMULATION: AccumulationPlanReport = {
  inputs: { monthly_surplus_usd: 3500, horizon_years: 10, extra_mortgage_usd: 0 },
  summary: {
    current_investable_usd: 750000,
    monthly_surplus_usd: 3500,
    annual_spend_usd: 92880,
    rental_offset_annual_usd: 13000,
    fi_target_usd: 1997000,
    coast_fi_target_usd: 1050000,
    years_to_fi: 12,
    fi_age: 54,
    emergency_fund_target_usd: 46440,
    emergency_fund_current_usd: 80000,
    emergency_fund_gap_usd: 0,
  },
  waterfall: [
    { step: 'tax_advantaged_retirement', label: 'Tax-Advantaged Retirement', monthly_usd: 2500, share_pct: 71.4, note: 'Max caps.' },
    { step: 'taxable_index', label: 'Taxable Index', monthly_usd: 1000, share_pct: 28.6, note: 'Low-cost ETFs.' },
  ],
  mortgage_vs_invest: {
    target_mortgage_id: 1,
    property_name: 'Demo US Managed Rental',
    mortgage_apr_pct: 4.25,
    extra_monthly_usd: 0,
    interest_saved_usd: 0,
    months_shaved: 0,
    projected_invest_value_usd: 0,
    net_invest_advantage_usd: 0,
    recommendation: 'Enter extra mortgage payment to compare.',
  },
  diversification_schedule: [],
  trajectory: [
    { year: 2026, age: 42, projected_portfolio_usd: 750000, fi_target_usd: 1997000, progress_pct: 37.6 },
    { year: 2036, age: 52, projected_portfolio_usd: 1750000, fi_target_usd: 1997000, progress_pct: 87.6 },
  ],
  warnings: [],
  advisory_disclaimer: 'Accumulation model estimate only.',
  fx_usd_per_eur: 1.14,
};

const SAMPLE_DRAWDOWN: DrawdownSimulationReport = {
  inputs: {
    retirement_age: 55,
    life_expectancy: 92,
    annual_spend: 90000,
    annual_spend_currency: 'USD',
    strategy: 'guardrails',
    runs: 2000,
    fx_stress_pct: 0,
  },
  summary: {
    success_probability_pct: 91.5,
    median_ending_balance_usd: 2100000,
    p10_ending_balance_usd: 450000,
    p90_ending_balance_usd: 5200000,
    starting_portfolio_at_retirement_usd: 1850000,
    initial_withdrawal_rate_pct: 3.9,
    fx_usd_per_eur_stressed: 1.14,
    mortgage_payoff_events: [],
  },
  trajectories: [
    { year: 2039, age: 55, p10_usd: 1600000, p25_usd: 1750000, p50_usd: 1850000, p75_usd: 1950000, p90_usd: 2100000 },
  ],
  cashflow_bridge: [
    {
      year: 2039,
      age: 55,
      total_spend_usd: 92880,
      rental_net_usd: 13000,
      pensions_usd: 0,
      rmd_usd: 0,
      portfolio_withdrawal_usd: 79880,
      mortgage_payoff_note: null,
    },
  ],
  historical_stress: [
    { scenario: '2008 Global Financial Crisis', start_year: 2008, survived: true, ending_balance_usd: 950000, min_balance_usd: 620000, depletion_age: null },
  ],
  warnings: [],
  advisory_disclaimer: 'Monte Carlo planning estimate only.',
  fx_usd_per_eur: 1.14,
};

const SAMPLE_ACCOUNTS: AccountsOverviewReport = {
  as_of_date: '2026-11-27',
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  fx_warnings: [],
  totals: {
    brokers_usd: 750000,
    brokers_eur: 657894.74,
    broker_holdings_usd: 745000,
    broker_cash_usd: 5000,
    banks_gross_cash_usd: 80000,
    banks_gross_cash_eur: 70175.44,
    credit_card_debt_usd: 0,
    standalone_loan_debt_usd: 0,
    net_cash_usd: 80000,
    net_cash_eur: 70175.44,
    accounts_count: 2,
    broker_accounts_count: 1,
    bank_accounts_count: 1,
    debt_accounts_count: 0,
    holdings_count: 1,
    unique_tickers_count: 1,
    zero_balance_accounts_count: 0,
    dedup_excluded_count: 0,
  },
  broker_institutions: [
    {
      institution_id: 'demo_ibkr',
      name: 'Demo Global Broker',
      connector_type: 'ibkr_flex',
      country_group: 'US',
      last_synced_at: '2026-11-27T12:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 1,
      holdings_count: 1,
      cash_usd: 5000,
      holdings_usd: 745000,
      total_usd: 750000,
      total_eur: 657894.74,
      share_of_brokers_pct: 100,
      currencies: { USD: 750000 },
      accounts: [
        {
          id: 'demo_ibkr_taxable',
          institution_id: 'demo_ibkr',
          institution_name: 'Demo Global Broker',
          country_group: 'US',
          external_id: 'U1234',
          account_suffix: '...1234',
          name: 'Demo Taxable Brokerage',
          display_name: null,
          effective_name: 'Demo Taxable Brokerage',
          account_type: 'taxable',
          tax_bucket: 'taxable',
          account_group: 'broker',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 5000,
          cash_balance_usd: 5000,
          cash_balance_eur: 4385.96,
          holdings_value_usd: 745000,
          holdings_value_eur: 653508.77,
          holdings_count: 1,
          total_value_usd: 750000,
          total_value_eur: 657894.74,
          portfolio_share_pct: 100,
          balance_as_of: '2026-11-27',
          holdings_as_of: '2026-11-27',
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [
            {
              ticker: 'VOO',
              normalized_ticker: 'VOO',
              name: 'Vanguard S&P 500 ETF',
              asset_category: 'S&P 500',
              currency: 'USD',
              quantity: 1330,
              market_price_local: 560.15,
              market_value_local: 745000,
              market_value_usd: 745000,
              market_value_eur: 653508.77,
              cost_basis_local: 550000,
              cost_basis_usd: 550000,
              unrealized_gain_usd: 195000,
              unrealized_gain_pct: 35.45,
              account_weight_pct: 99.33,
              portfolio_weight_pct: 99.33,
              as_of_date: '2026-11-27',
              source: 'demo',
              expense_ratio_bps: 3,
              dividend_yield_pct: 1.3,
            },
          ],
        },
      ],
    },
  ],
  bank_institutions: [
    {
      institution_id: 'demo_us_bank',
      name: 'Demo US Bank',
      connector_type: 'simplefin',
      country_group: 'US',
      last_synced_at: '2026-11-27T12:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 1,
      gross_cash_usd: 80000,
      debt_usd: 0,
      net_usd: 80000,
      net_eur: 70175.44,
      share_of_cash_pct: 100,
      currencies: { USD: 80000 },
      accounts: [
        {
          id: 'demo_us_checking',
          institution_id: 'demo_us_bank',
          institution_name: 'Demo US Bank',
          country_group: 'US',
          external_id: 'CHK9999',
          account_suffix: '...9999',
          name: 'Demo US Checking',
          display_name: null,
          effective_name: 'Demo US Checking',
          account_type: 'checking',
          tax_bucket: 'cash',
          account_group: 'bank',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 80000,
          cash_balance_usd: 80000,
          cash_balance_eur: 70175.44,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 0,
          total_value_usd: 80000,
          total_value_eur: 70175.44,
          portfolio_share_pct: 0,
          balance_as_of: '2026-11-27',
          holdings_as_of: null,
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [],
        },
      ],
    },
  ],
  available_institutions: [
    { id: 'demo_ibkr', name: 'Demo Global Broker', connector_type: 'ibkr_flex', country_group: 'US' },
    { id: 'demo_us_bank', name: 'Demo US Bank', connector_type: 'simplefin', country_group: 'US' },
  ],
  needs_review_documents_count: 0,
};

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async (_name, args) => {
      const reqFilters = (args?.filters as Record<string, unknown> | undefined) ?? {};
      const reqPending =
        typeof reqFilters.include_pending === 'boolean'
          ? reqFilters.include_pending
          : SAMPLE_SPENDING.include_pending;
      return {
        net_worth: SAMPLE_NW,
        accounts_overview: SAMPLE_ACCOUNTS,
        rebalancing: SAMPLE_REBAL,
        connections: SAMPLE_CONNECTIONS,
        analyst: SAMPLE_ANALYST,
        tlh: SAMPLE_TLH,
        tax_plan: SAMPLE_TAX_PLAN,
        spending: { ...SAMPLE_SPENDING, include_pending: reqPending },
        real_estate: SAMPLE_REAL_ESTATE,
        accumulation: SAMPLE_ACCUMULATION,
        drawdown: SAMPLE_DRAWDOWN,
      };
    }),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
    ...overrides,
  };
}

describe('Financial Planner MCP App', () => {
  it('throws cleanly when MCP tool result returns isError: true', () => {
    expect(() =>
      extractStructured({
        isError: true,
        content: [{ type: 'text', text: 'Invalid Drive folder ID' }],
      }),
    ).toThrow('Invalid Drive folder ID');
  });

  it('renders Net Worth KPIs and switches USD to EUR formatting', async () => {
    const bridge = makeBridge();
    render(<App testBridge={bridge} initialState={{ net_worth: SAMPLE_NW, currency: 'USD', data_mode: 'demo' }} />);

    expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    expect(screen.getByText(/Read-Only/i)).toBeInTheDocument();
    expect(screen.getByText(/Discuss in Chat/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(screen.getByText('€1,000,000')).toBeInTheDocument();
    });
  });

  it('shows empty onboarding state and loads isolated demo dataset', async () => {
    const bridge = makeBridge();
    render(<App testBridge={bridge} initialState={{ net_worth: EMPTY_NW, currency: 'USD', data_mode: 'live' }} />);

    expect(screen.getByText(/Welcome to Financial Planner/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('load_demo_data', { reset: true });
    });
  });

  it('hides chat-only action buttons when hostCapabilities.message is absent (global view)', async () => {
    const bridge = makeBridge({ canMessage: false, canUpdateContext: false });
    render(<App testBridge={bridge} initialState={{ net_worth: SAMPLE_NW, connections: SAMPLE_CONNECTIONS }} />);

    expect(screen.queryByText(/Discuss in Chat/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByText(/Linked Google Drive Statement Folders/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Sync Drive Statements/i)).not.toBeInTheDocument();
  });

  it('displays Allocation drift checklist, estimated shares, residual notes, and chat handoff', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'allocation', net_worth: SAMPLE_NW, rebalancing: SAMPLE_REBAL }}
      />,
    );

    expect(screen.getByText(/No Orders Placed/i)).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'International Equity' })).toBeInTheDocument();
    expect(screen.getByText('185.19')).toBeInTheDocument();
    expect(screen.getByText(/overweight remains in taxable accounts/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
  });

  it('surfaces errors in Connections tab instead of false success when server rejects input', async () => {
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name) => {
        if (name === 'app_add_gdrive_folder') {
          throw new Error('Invalid Google Drive folder URL or ID');
        }
        return { connections: SAMPLE_CONNECTIONS };
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    // Displays last_sync_error and expiring consent badge (<14d)
    expect(screen.getByText(/VPN pre-flight blocked/i)).toBeInTheDocument();
    expect(screen.getByText(/Consent: \d+d left/i)).toBeInTheDocument();

    const input = screen.getByLabelText(/Google Drive folder URL or ID/i);
    fireEvent.change(input, { target: { value: 'bad-id!' } });
    fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Invalid Google Drive folder URL or ID/i);
    });
    // Input preserved on failure
    expect((input as HTMLInputElement).value).toBe('bad-id!');
  });

  it('renders AnalystTab metrics, benchmarks, X-Ray, custom blend/filter lifecycle, rollback on error, and chat handoff', async () => {
    let failNextAnalystFetch = false;
    const buildAnalystPayload = (filters: Record<string, unknown> = {}, ccy: 'USD' | 'EUR' = 'USD'): PortfolioPerformance => {
      const tf = (typeof filters.timeframe === 'string' ? filters.timeframe : '1Y') as PortfolioPerformance['timeframe'];
      const requested = Array.isArray(filters.benchmarks) ? (filters.benchmarks as string[]) : ['^GSPC', '^NDX'];
      const hasCustom = Boolean(filters.custom_benchmark && typeof filters.custom_benchmark === 'object');
      const rfPct = typeof filters.risk_free_rate === 'number' ? Number((filters.risk_free_rate * 100).toFixed(2)) : 4.0;
      const baseBench = requested.map((sym) => ({
        ...ANALYST_TWO_BENCHMARKS.benchmarks[0],
        symbol: sym,
        label: sym === '^NDX' ? 'Nasdaq-100' : sym === '60/40' ? '60/40 Blend' : 'S&P 500',
      }));
      const benches = hasCustom
        ? [...baseBench, { ...ANALYST_TWO_BENCHMARKS.benchmarks[0], symbol: 'CUSTOM', label: 'Custom Blend' }]
        : baseBench;
      const primary =
        typeof filters.primary_benchmark === 'string' && filters.primary_benchmark
          ? filters.primary_benchmark
          : benches[0]?.symbol ?? null;
      return {
        ...ANALYST_TWO_BENCHMARKS,
        timeframe: tf,
        currency: ccy,
        risk_free_rate_pct: rfPct,
        primary_benchmark: primary,
        benchmarks: benches,
      };
    };

    const bridge = makeBridge({
      callServerTool: vi.fn(async (name, args) => {
        if (name === 'app_get_dashboard_state' && args?.tab === 'analyst') {
          if (failNextAnalystFetch) {
            failNextAnalystFetch = false;
            throw new Error('Analyst fetch failed');
          }
          const filters = (args.filters as Record<string, unknown> | undefined) ?? {};
          const ccy = (args.currency === 'EUR' ? 'EUR' : 'USD') as 'USD' | 'EUR';
          return {
            tab: 'analyst',
            currency: ccy,
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            analyst: buildAnalystPayload(filters, ccy),
          };
        }
        return {};
      }),
    });

    const { container } = render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'analyst', currency: 'USD', analyst: ANALYST_TWO_BENCHMARKS }}
      />,
    );

    expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    // Legend follows series declaration order, not Recharts 3's alphabetical default
    expect(legendLabels(container)).toEqual(['Portfolio', 'S&P 500', 'Nasdaq-100']);
    expect(screen.getByText('6.4 bps / 2.15%')).toBeInTheDocument();
    expect(screen.getByText(/Single-Stock Concentration Alert/i)).toBeInTheDocument();

    // Benchmarks & Risk sub-view shows Port. Beta
    fireEvent.click(screen.getByRole('tab', { name: 'Benchmarks & Risk' }));
    expect(screen.getByText('Port. Beta')).toBeInTheDocument();

    // X-Ray & Holdings sub-view shows Top Holdings table
    fireEvent.click(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    expect(screen.getByRole('cell', { name: 'Vanguard S&P 500 ETF' })).toBeInTheDocument();

    // Switch back to Summary
    fireEvent.click(screen.getByRole('tab', { name: 'Summary' }));

    // Switch timeframe to 3Y
    fireEvent.click(screen.getByRole('button', { name: '3Y' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({ timeframe: '3Y' }),
        }),
      );
    });

    // Toggle 60/40 benchmark
    fireEvent.click(screen.getByRole('button', { name: '60/40' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({ benchmarks: expect.arrayContaining(['60/40']) }),
        }),
      );
    });

    // Apply Custom Blend -> verify CUSTOM is never leaked into `benchmarks`, survives currency toggle, and clears cleanly
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    fireEvent.click(screen.getByRole('button', { name: '70/30 Global (VT/AGG)' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply Blend' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Custom Blend \(Active\)/i })).toBeInTheDocument();
    });

    // Select CUSTOM as primary, then switch currency to EUR -> CUSTOM must survive and stay out of `benchmarks`
    fireEvent.change(screen.getByLabelText('Primary:'), { target: { value: 'CUSTOM' } });
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenLastCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({
            primary_benchmark: 'CUSTOM',
            custom_benchmark: { VT: 0.7, AGG: 0.3 },
          }),
        }),
      );
    });
    fireEvent.click(screen.getByRole('button', { name: 'EUR (€)' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenLastCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          currency: 'EUR',
          filters: expect.objectContaining({
            primary_benchmark: 'CUSTOM',
            custom_benchmark: { VT: 0.7, AGG: 0.3 },
          }),
        }),
      );
    });
    const eurCallArgs = (bridge.callServerTool as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.[1] as {
      filters?: { benchmarks?: string[] };
    };
    expect(eurCallArgs.filters?.benchmarks).not.toContain('CUSTOM');

    // Clear Blend -> omits custom_benchmark, strips CUSTOM, and falls back primary_benchmark
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend \(Active\)/i }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear Blend' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Custom Blend…/i })).toBeInTheDocument();
    });
    const afterClearArgs = (bridge.callServerTool as ReturnType<typeof vi.fn>).mock.calls.at(-1)?.[1] as {
      filters?: Record<string, unknown>;
    };
    expect(afterClearArgs.filters?.custom_benchmark).toBeUndefined();
    expect(afterClearArgs.filters?.benchmarks).not.toContain('CUSTOM');
    expect(afterClearArgs.filters?.primary_benchmark).toBe('^GSPC');

    // Failed Apply Blend rolls back filter state WITHOUT remounting/wiping user's draft Custom Blend edits
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend…/i }));
    const blendForm = screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' });
    const draftWt1 = within(blendForm).getByLabelText('Component 1 weight percent') as HTMLInputElement;
    const draftWt2 = within(blendForm).getByLabelText('Component 2 weight percent') as HTMLInputElement;
    fireEvent.change(draftWt1, { target: { value: '55' } });
    fireEvent.change(draftWt2, { target: { value: '45' } });
    failNextAnalystFetch = true;
    fireEvent.click(within(blendForm).getByRole('button', { name: 'Apply Blend' }));
    await waitFor(() => {
      expect(screen.getAllByRole('alert').some((el) => /Analyst fetch failed/i.test(el.textContent || ''))).toBe(true);
    });
    // Draft values MUST still be intact so the user can retry immediately
    expect((within(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).getByLabelText('Component 1 weight percent') as HTMLInputElement).value).toBe('55');
    expect((within(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).getByLabelText('Component 2 weight percent') as HTMLInputElement).value).toBe('45');
    fireEvent.click(within(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).getByRole('button', { name: 'Apply Blend' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenLastCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({ custom_benchmark: { VT: 0.55, AGG: 0.45 } }),
        }),
      );
    });

    // Failed filter change rolls back optimistic timeframe state back to 3Y
    failNextAnalystFetch = true;
    fireEvent.click(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => {
      expect(screen.getAllByRole('alert').some((el) => /Analyst fetch failed/i.test(el.textContent || ''))).toBe(true);
    });
    expect(screen.getByRole('button', { name: '3Y' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '5Y' })).toHaveAttribute('aria-pressed', 'false');

    // Chat handoff button
    fireEvent.click(screen.getByRole('button', { name: /Discuss Analysis in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
  });

  it('preserves Custom Blend and Primary Benchmark on <2 snapshot ledgers where benchmarks array is empty', async () => {
    const emptyHistoryAnalyst: PortfolioPerformance = {
      ...SAMPLE_ANALYST,
      data_points: 1,
      series_frequency: 'insufficient',
      primary_benchmark: null,
      benchmarks: [],
      growth_series: [],
      underwater_series: [],
      correlation_matrix: {},
    };
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name, args) => {
        if (name === 'app_get_dashboard_state' && args?.tab === 'analyst') {
          return {
            tab: 'analyst',
            currency: args.currency ?? 'USD',
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            analyst: emptyHistoryAnalyst,
          };
        }
        return {};
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'analyst', currency: 'USD', analyst: emptyHistoryAnalyst }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Custom Blend…/i }));
    fireEvent.click(screen.getByRole('button', { name: '70/30 Global (VT/AGG)' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply Blend' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Custom Blend \(Active\)/i })).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText('Primary:'), { target: { value: 'CUSTOM' } });
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenLastCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({
            primary_benchmark: 'CUSTOM',
            custom_benchmark: { VT: 0.7, AGG: 0.3 },
          }),
        }),
      );
    });

    // Subsequent currency toggle still carries custom_benchmark and primary_benchmark even though server returns benchmarks: []
    fireEvent.click(screen.getByRole('button', { name: 'EUR (€)' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenLastCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          currency: 'EUR',
          filters: expect.objectContaining({
            primary_benchmark: 'CUSTOM',
            custom_benchmark: { VT: 0.7, AGG: 0.3 },
          }),
        }),
      );
    });
  });

  it('surfaces inline error when AnalystTab chat handoff fails', async () => {
    const bridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat pane unavailable');
      }),
    });
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'analyst', currency: 'USD', analyst: SAMPLE_ANALYST }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Analysis in Chat/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Chat pane unavailable/i);
    });
  });

  it('guards AnalystTab non-finite/rounded-zero percentages and invalid EUR FX rates', () => {
    const analystWithEdgeValues: PortfolioPerformance = {
      ...SAMPLE_ANALYST,
      currency: 'EUR',
      fx_usd_per_eur: Number.POSITIVE_INFINITY,
      metrics: {
        ...SAMPLE_ANALYST.metrics,
        twr_pct: Number.POSITIVE_INFINITY,
        xirr_pct: -0.001,
      },
      xray: {
        ...SAMPLE_ANALYST.xray,
        estimated_annual_fee_usd: 1100,
      },
    };

    render(
      <App
        testBridge={makeBridge()}
        initialState={{ active_tab: 'analyst', currency: 'EUR', analyst: analystWithEdgeValues }}
      />,
    );

    const twrCard = screen.getByText('Time-Weighted Return (TWR)').closest('.fp-card') as HTMLElement;
    expect(within(twrCard).getByText('—')).toBeInTheDocument();
    expect(screen.queryByText(/Infinity%/i)).not.toBeInTheDocument();

    const xirrCard = screen.getByText('Money-Weighted (XIRR)').closest('.fp-card') as HTMLElement;
    expect(within(xirrCard).getByText('0.00%')).toBeInTheDocument();
    expect(within(xirrCard).queryByText('-0.00%')).not.toBeInTheDocument();

    // Infinite FX rate falls back to 1.1: $1,100 / 1.1 = €1,000 (not €0)
    expect(screen.getByText(/Fees ~€1,000\/yr/)).toBeInTheDocument();
  });

  it('renders TaxTab on tax tab, syncs residency pack, and preserves user filters across currency toggles', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    // Switch to Tax & TLH tab -> fetches tax state and syncs tax_residency_pack from payload
    fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    await waitFor(() => {
      expect(screen.getByText(/Tax Planning & Tax-Loss Harvesting/i)).toBeInTheDocument();
      expect(screen.getByText(/US 30d Blocked/i)).toBeInTheDocument();
      expect(
        screen.getByText(/IRA \/ Roth Permanent Disallowance Risk \(Rev\. Rul\. 2008-5\)/i),
      ).toBeInTheDocument();
    });
    expect(screen.queryByText(/Phase 3 Module/i)).not.toBeInTheDocument();

    // Edit TaxTab controls and click Recalculate
    const minLossInput = screen.getByLabelText(/Min Loss \(\$\)/i) as HTMLInputElement;
    const residencySelect = screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement;
    const rothInput = screen.getByLabelText(/Annual Roth Conversion/i) as HTMLInputElement;
    const gainInput = screen.getByLabelText(/Gain Harvest Target/i) as HTMLInputElement;

    expect(residencySelect.value).toBe('US_ES');
    fireEvent.change(minLossInput, { target: { value: '1200' } });
    fireEvent.change(residencySelect, { target: { value: 'US' } });
    fireEvent.change(rothInput, { target: { value: '25000' } });
    fireEvent.change(gainInput, { target: { value: '15000' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'tax',
          currency: 'USD',
          filters: {
            min_loss_usd: 1200,
            min_loss_pct: 5,
            tax_residency_pack: 'US',
            roth_conversion_usd: 25000,
            gain_harvest_target_usd: 15000,
          },
        }),
      );
    });

    // User edits are NOT reset even though mock returns SAMPLE_TLH with US_ES
    expect(residencySelect.value).toBe('US');
    expect(minLossInput.value).toBe('1200');
    expect(rothInput.value).toBe('25000');
    expect(gainInput.value).toBe('15000');

    // Toggle currency USD -> EUR preserves all edited taxFilters
    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'tax',
          currency: 'EUR',
          filters: {
            min_loss_usd: 1200,
            min_loss_pct: 5,
            tax_residency_pack: 'US',
            roth_conversion_usd: 25000,
            gain_harvest_target_usd: 15000,
          },
        }),
      );
    });
  });

  it('renders SpendingTab, preserves window/pending filters on currency toggles, and refreshes after category rule edits', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
    await waitFor(() => {
      expect(screen.getByText(/Banking & Multi-Currency Spending/i)).toBeInTheDocument();
      expect(screen.getByText(/Cloud Hosting EU/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Phase 4 Module/i)).not.toBeInTheDocument();

    // Change window to 6M and enable Include pending
    fireEvent.click(screen.getByRole('button', { name: '6M' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'spending',
          currency: 'USD',
          filters: { window: '6M', include_pending: false },
        }),
      );
    });

    fireEvent.click(screen.getByLabelText(/Include pending/i));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'spending',
          currency: 'USD',
          filters: { window: '6M', include_pending: true },
        }),
      );
    });

    // Toggle currency USD -> EUR preserves spendingFilters
    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'spending',
          currency: 'EUR',
          filters: { window: '6M', include_pending: true },
        }),
      );
    });
  });

  it('uses live currency/filters in SpendingTab onRefresh and surfaces refresh errors without contradictory success copy', async () => {
    const deferredSave: { resolve: ((v: Record<string, unknown>) => void) | null } = { resolve: null };
    let failNextSpendingRefresh = false;
    const baseBridge = makeBridge();
    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_update_category_rule') {
        return new Promise<Record<string, unknown>>((resolve) => {
          deferredSave.resolve = resolve;
        });
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'spending' && failNextSpendingRefresh) {
        failNextSpendingRefresh = false;
        throw new Error('Refresh timeout');
      }
      return baseBridge.callServerTool(name, args);
    });
    const bridge = { ...baseBridge, callServerTool };

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'spending', currency: 'USD', spending: SAMPLE_SPENDING }}
      />,
    );

    // Start saving a rule while on USD, then switch to EUR before the save resolves
    fireEvent.change(screen.getByLabelText(/Regex \/ Merchant Pattern/i), { target: { value: 'Coffee' } });
    fireEvent.change(screen.getByLabelText(/^Category$/i), { target: { value: 'Dining' } });
    fireEvent.click(screen.getByRole('button', { name: /^Save Rule$/i }));

    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({ tab: 'spending', currency: 'EUR' }),
      );
    });

    // Now resolve the rule save with refresh failure -> must request EUR (not stale USD) and show error copy
    failNextSpendingRefresh = true;
    deferredSave.resolve?.({ status: 'saved', rule_id: 1 });
    await waitFor(() => {
      expect(screen.getByText(/could not refresh spending data: Refresh timeout/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/and refreshed spending categories/i)).not.toBeInTheDocument();
    const spendingCalls = callServerTool.mock.calls.filter(
      ([name, args]) => name === 'app_get_dashboard_state' && args.tab === 'spending',
    );
    expect(spendingCalls[spendingCalls.length - 1][1]).toEqual(
      expect.objectContaining({ tab: 'spending', currency: 'EUR' }),
    );
  });

  it('rolls back spendingFilters when onChangeFilters fails and re-applies target window on Retry', async () => {
    let fail12MOnce = true;
    const baseBridge = makeBridge();
    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      const f = args.filters as Record<string, unknown> | undefined;
      if (name === 'app_get_dashboard_state' && args.tab === 'spending' && f?.category === 'Transfer') {
        throw new Error('Filter fetch failed');
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'spending' && f?.window === '12M' && fail12MOnce) {
        fail12MOnce = false;
        throw new Error('Window fetch failed');
      }
      return baseBridge.callServerTool(name, args);
    });
    const bridge = { ...baseBridge, callServerTool };

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'spending', currency: 'USD', spending: SAMPLE_SPENDING }}
      />,
    );

    const catFilter = screen.getByLabelText('Filter by Category') as HTMLSelectElement;
    expect(catFilter.value).toBe('');
    fireEvent.change(catFilter, { target: { value: 'Transfer' } });

    await waitFor(() => {
      expect(screen.getByText(/Could not update spending filters: Filter fetch failed/i)).toBeInTheDocument();
      expect(catFilter.value).toBe('');
    });

    // Window change failure rolls back to 90D, then App-level Retry re-applies 12M cleanly
    const btn12M = screen.getByRole('button', { name: '12M' });
    const btn90D = screen.getByRole('button', { name: '90D' });
    fireEvent.click(btn12M);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Retry loading Spending/i })).toBeInTheDocument();
      expect(btn90D.className).toContain('fp-btn--primary');
      expect(btn12M.className).not.toContain('fp-btn--primary');
    });

    fireEvent.click(screen.getByRole('button', { name: /Retry loading Spending/i }));
    await waitFor(() => {
      expect(btn12M.className).toContain('fp-btn--primary');
      expect(screen.queryByRole('button', { name: /Retry loading Spending/i })).not.toBeInTheDocument();
      expect(screen.queryByText(/Could not update spending filters/i)).not.toBeInTheDocument();
    });
  });

  it('submits Enable Banking application_id and session_id in ConnectionsTab and resets them on connector switch', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    const connectorSelect = screen.getByLabelText(/Connector Type/i);
    fireEvent.change(connectorSelect, { target: { value: 'enable_banking' } });

    const appIdInput = screen.getByLabelText(/Enable Banking Application ID/i) as HTMLInputElement;
    const sessionInput = screen.getByLabelText(/Enable Banking Session ID/i) as HTMLInputElement;
    fireEvent.change(appIdInput, { target: { value: 'eb-app-123' } });
    fireEvent.change(sessionInput, { target: { value: 'eb-sess-456' } });

    // Switching connector and back resets Enable Banking inputs cleanly
    fireEvent.change(connectorSelect, { target: { value: 'simplefin' } });
    expect(screen.queryByLabelText(/Enable Banking Application ID/i)).not.toBeInTheDocument();

    fireEvent.change(connectorSelect, { target: { value: 'enable_banking' } });
    expect((screen.getByLabelText(/Enable Banking Application ID/i) as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText(/Enable Banking Session ID/i) as HTMLInputElement).value).toBe('');

    fireEvent.change(screen.getByLabelText(/^Institution Slug$/i), { target: { value: 'es_psd2' } });
    fireEvent.change(screen.getByLabelText(/Institution Display Name/i), { target: { value: 'Demo EU Bank' } });
    fireEvent.change(screen.getByLabelText(/Enable Banking Application ID/i), { target: { value: 'eb-app-999' } });
    fireEvent.change(screen.getByLabelText(/Enable Banking Session ID/i), { target: { value: 'eb-sess-888' } });
    fireEvent.click(screen.getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_add_institution',
        expect.objectContaining({
          payload: expect.objectContaining({
            id: 'es_psd2',
            connector_type: 'enable_banking',
            config: { application_id: 'eb-app-999', session_id: 'eb-sess-888' },
          }),
        }),
      );
    });
  });

  it('uses a multiline textarea for *_pem credential fields in ConnectionsTab to preserve newlines', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    // Default field ('token') uses a password input
    expect(screen.getByLabelText(/Secret Value/i).tagName).toBe('INPUT');

    // Switching field to private_key_pem renders a textarea and preserves multi-line newlines
    fireEvent.change(screen.getByLabelText(/Credential Institution Slug/i), { target: { value: 'es_psd2' } });
    fireEvent.change(screen.getByLabelText(/Credential Field Name/i), { target: { value: 'private_key_pem' } });

    const pemArea = screen.getByLabelText(/Secret Value/i);
    expect(pemArea.tagName).toBe('TEXTAREA');
    const multilinePem = 'SYNTHETIC-PEM-HEADER\nLINE-TWO-BODY\nSYNTHETIC-PEM-FOOTER';
    fireEvent.change(pemArea, { target: { value: multilinePem } });
    fireEvent.click(screen.getByRole('button', { name: /Save to Keyring/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_store_credential', {
        connector_id: 'es_psd2',
        field: 'private_key_pem',
        value: multilinePem,
      });
    });
  });

  it('loads a selected PEM file (normalizing UTF-8 BOM and CRLF), supports Undo/Clear/manual edits, and submits to OS Keyring', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });

    // Non-PEM field does not show the PEM file picker
    expect(within(credForm).queryByLabelText(/Select PEM File/i)).not.toBeInTheDocument();

    fireEvent.change(within(credForm).getByLabelText(/Credential Institution Slug/i), {
      target: { value: 'openbank_es' },
    });
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), {
      target: { value: 'private_key_pem' },
    });

    // Paste text first, then select a UTF-8 BOM + CRLF file to verify Undo restores previous text
    const priorPasted = '-----BEGIN TEST KEY-----\nPRIOR-PASTED\n-----END TEST KEY-----';
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: priorPasted } });

    const fileInput = within(credForm).getByLabelText(/Select PEM File/i) as HTMLInputElement;
    const rawPemText = '-----BEGIN TEST KEY-----\r\nLINE-ONE-BODY\r\nLINE-TWO-BODY\r\n-----END TEST KEY-----\r\n';
    const utf8BomBytes = new Uint8Array([0xef, 0xbb, 0xbf, ...new TextEncoder().encode(rawPemText)]);
    const expectedPem = '-----BEGIN TEST KEY-----\nLINE-ONE-BODY\nLINE-TWO-BODY\n-----END TEST KEY-----';
    const pemFile = new File([utf8BomBytes], 'openbank-app.pem', { type: 'application/x-pem-file' });

    fireEvent.change(fileInput, { target: { files: [pemFile] } });

    await waitFor(() => {
      expect(within(credForm).getByText(/^openbank-app\.pem \(83 B\)$/i)).toBeInTheDocument();
      expect(within(credForm).getByRole('status')).toHaveTextContent(/Replaced previous PEM text with 'openbank-app\.pem'/i);
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe(`${expectedPem}\n`);
    });

    // Clicking Undo restores the prior pasted text
    fireEvent.click(within(credForm).getByRole('button', { name: /Undo PEM file replacement/i }));
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe(priorPasted);
    expect(within(credForm).queryByText(/openbank-app\.pem/i)).not.toBeInTheDocument();

    // Clear resets textarea cleanly
    fireEvent.click(within(credForm).getByRole('button', { name: /Clear PEM value/i }));
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe('');

    // Re-selecting the same file works cleanly and submits normalized PEM to app_store_credential
    fireEvent.change(fileInput, { target: { files: [pemFile] } });
    await waitFor(() => {
      expect(within(credForm).getByText(/^openbank-app\.pem \(83 B\)$/i)).toBeInTheDocument();
      expect(within(credForm).getByRole('status')).toHaveTextContent(/Loaded 'openbank-app\.pem'/i);
    });

    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_store_credential', {
        connector_id: 'openbank_es',
        field: 'private_key_pem',
        value: expectedPem,
      });
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe('');
      expect(within(credForm).queryByText(/openbank-app\.pem/i)).not.toBeInTheDocument();
    });
  });

  it('rejects empty, whitespace, binary/DER, BOM-less UTF-16, and oversized files while supporting UTF-16LE/BE BOM, encrypted-key warnings, and paste parity', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });
    fireEvent.change(within(credForm).getByLabelText(/Credential Institution Slug/i), {
      target: { value: 'openbank_es' },
    });
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), {
      target: { value: 'private_key_pem' },
    });

    const pemArea = within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement;
    const pastedValue = '-----BEGIN TEST KEY-----\nEXISTING-BODY\n-----END TEST KEY-----';
    fireEvent.change(pemArea, { target: { value: pastedValue } });

    const fileInput = within(credForm).getByLabelText(/Select PEM File/i) as HTMLInputElement;

    // 1. Empty file rejected without clobbering existing pasted value; sets aria-invalid + aria-describedby
    const emptyFile = new File([], 'empty.pem', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [emptyFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/empty\.pem.*empty/i);
    });
    expect(pemArea.value).toBe(pastedValue);
    expect(pemArea).toHaveAttribute('aria-invalid', 'true');
    expect(pemArea.getAttribute('aria-describedby')).toBeTruthy();

    // 2. Whitespace-only file rejected without clobbering existing value
    const wsFile = new File(['   \r\n\t  '], 'blank.pem', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [wsFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/contains only whitespace/i);
    });
    expect(pemArea.value).toBe(pastedValue);

    // 3. Oversized (> 256 KB) file rejected without clobbering existing value
    const hugeFile = new File(['x'.repeat(257 * 1024)], 'huge.pem', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [hugeFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/exceeds the 256 KB limit/i);
    });
    expect(pemArea.value).toBe(pastedValue);

    // 4. Binary file with NUL byte rejected with DER conversion guidance
    const binFile = new File(['PK\u0000binary-der-bytes'], 'keystore.p12', { type: 'application/octet-stream' });
    fireEvent.change(fileInput, { target: { files: [binFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/appears to be binary.*openssl x509 -inform der/i);
    });
    expect(pemArea.value).toBe(pastedValue);

    // 5. Non-NUL invalid UTF-8 binary file (e.g. DER .cer bytes) rejected by strict decoder
    const derBytes = new Uint8Array([0x30, 0x82, 0xc3, 0x28, 0xa0, 0xa1, 0xff]);
    const derFile = new File([derBytes], 'cert.cer', { type: 'application/x-x509-ca-cert' });
    fireEvent.change(fileInput, { target: { files: [derFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/binary or invalid text/i);
    });
    expect(pemArea.value).toBe(pastedValue);

    // 6. BOM-less UTF-16LE file gives actionable UTF-16 guidance instead of generic binary error
    const bomlessText = '-----BEGIN TEST KEY-----\nBOMLESS\n-----END TEST KEY-----';
    const bomlessBytes = new Uint8Array(bomlessText.length * 2);
    for (let i = 0; i < bomlessText.length; i += 1) {
      const code = bomlessText.charCodeAt(i);
      bomlessBytes[i * 2] = code & 0xff;
      bomlessBytes[i * 2 + 1] = code >> 8;
    }
    const bomlessFile = new File([bomlessBytes], 'nobom-utf16.pem');
    fireEvent.change(fileInput, { target: { files: [bomlessFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/UTF-16 without a BOM/i);
    });
    expect(pemArea.value).toBe(pastedValue);

    // 7. Windows UTF-16LE with BOM and UTF-16BE with BOM both decode cleanly
    const utf16LeText = '-----BEGIN TEST KEY-----\r\nWIN-UTF16LE\r\n-----END TEST KEY-----';
    const utf16LeBytes = new Uint8Array(2 + utf16LeText.length * 2);
    utf16LeBytes[0] = 0xff;
    utf16LeBytes[1] = 0xfe;
    for (let i = 0; i < utf16LeText.length; i += 1) {
      const code = utf16LeText.charCodeAt(i);
      utf16LeBytes[2 + i * 2] = code & 0xff;
      utf16LeBytes[2 + i * 2 + 1] = code >> 8;
    }
    fireEvent.change(fileInput, { target: { files: [new File([utf16LeBytes], 'win-utf16le.pem')] } });
    await waitFor(() => {
      expect(pemArea.value).toBe('-----BEGIN TEST KEY-----\nWIN-UTF16LE\n-----END TEST KEY-----');
    });

    const utf16BeText = '-----BEGIN TEST KEY-----\nWIN-UTF16BE\n-----END TEST KEY-----';
    const utf16BeBytes = new Uint8Array(2 + utf16BeText.length * 2);
    utf16BeBytes[0] = 0xfe;
    utf16BeBytes[1] = 0xff;
    for (let i = 0; i < utf16BeText.length; i += 1) {
      const code = utf16BeText.charCodeAt(i);
      utf16BeBytes[2 + i * 2] = code >> 8;
      utf16BeBytes[2 + i * 2 + 1] = code & 0xff;
    }
    fireEvent.change(fileInput, { target: { files: [new File([utf16BeBytes], 'win-utf16be.pem')] } });
    await waitFor(() => {
      expect(pemArea.value).toBe(utf16BeText);
    });

    // 8. FileReader fallback (when File.arrayBuffer is absent) and read-error handling both work
    const fallbackFile = new File(['-----BEGIN TEST KEY-----\nFALLBACK\n-----END TEST KEY-----'], 'fallback.pem');
    Object.defineProperty(fallbackFile, 'arrayBuffer', { value: undefined });
    fireEvent.change(fileInput, { target: { files: [fallbackFile] } });
    await waitFor(() => {
      expect(pemArea.value).toBe('-----BEGIN TEST KEY-----\nFALLBACK\n-----END TEST KEY-----');
    });

    const brokenFile = new File(['abc'], 'broken.pem');
    Object.defineProperty(brokenFile, 'arrayBuffer', {
      value: () => Promise.reject(new Error('Disk read error')),
    });
    fireEvent.change(fileInput, { target: { files: [brokenFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/Could not read PEM file 'broken\.pem': Disk read error/i);
    });

    // 9. Encrypted PEM triggers passphrase/openssl decryption warning (both on file load and paste)
    const encryptedFile = new File(
      ['-----BEGIN ENCRYPTED TEST KEY-----\nProc-Type: 4,ENCRYPTED\nBODY\n-----END ENCRYPTED TEST KEY-----'],
      'enc.pem',
    );
    fireEvent.change(fileInput, { target: { files: [encryptedFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('status')).toHaveTextContent(/encrypted PEM key.*openssl pkey/i);
    });

    // 10. Out-of-order BEGIN/END markers trigger non-blocking warning; pasted control chars block submit
    const mismatchedFile = new File(['-----END TEST KEY-----\nBODY\n-----BEGIN TEST KEY-----'], 'notes.txt');
    fireEvent.change(fileInput, { target: { files: [mismatchedFile] } });
    await waitFor(() => {
      expect(within(credForm).getByRole('status')).toHaveTextContent(/does not contain matching -----BEGIN/i);
    });

    fireEvent.change(pemArea, { target: { value: '-----BEGIN TEST KEY-----\nBAD\u007FCTRL\n-----END TEST KEY-----' } });
    expect(within(credForm).getByRole('alert')).toHaveTextContent(/disallowed control characters/i);
    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));
    expect(bridge.callServerTool).not.toHaveBeenCalledWith('app_store_credential', expect.anything());
  });

  it('prevents cross-field secret disclosure, protects custom field editing, cancels PEM->PEM stale reads, preserves focus during save, and cleanly separates save vs refresh errors', async () => {
    let failSave = true;
    const saveDeferred: { resolve?: (v: Record<string, unknown>) => void } = {};
    let holdSave = false;
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name) => {
        if (name === 'app_store_credential') {
          if (failSave) throw new Error('Keyring locked');
          if (holdSave) {
            return new Promise<Record<string, unknown>>((resolve) => {
              saveDeferred.resolve = resolve;
            });
          }
          return { status: 'stored', has_credentials: true };
        }
        if (name === 'app_get_dashboard_state') {
          throw new Error('Refresh timeout');
        }
        return { connections: SAMPLE_CONNECTIONS };
      }),
    });
    const { unmount } = render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });

    // 1. Typing a masked password token then switching to private_key_pem MUST clear value (no plaintext disclosure)
    fireEvent.change(within(credForm).getByLabelText(/Credential Institution Slug/i), {
      target: { value: 'openbank_es' },
    });
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'super-secret-token' } });
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), {
      target: { value: 'private_key_pem' },
    });
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe('');

    // 2. Loading a PEM file then switching back to token MUST clear value (no private key hidden in password field)
    const pemFile = new File(['-----BEGIN TEST KEY-----\nLOADED\n-----END TEST KEY-----'], 'key.pem');
    fireEvent.change(within(credForm).getByLabelText(/Select PEM File/i), { target: { files: [pemFile] } });
    await waitFor(() => {
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toContain('LOADED');
    });
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), { target: { value: 'token' } });
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).value).toBe('');

    // 3. Custom field mode: backspacing a single character does NOT wipe pasted PEM mid-keystroke; blur commits boundary
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), { target: { value: '__custom__' } });
    const customInput = within(credForm).getByLabelText(/Custom Credential Field Name/i);
    fireEvent.change(customInput, { target: { value: 'my_custom_pem' } });
    fireEvent.blur(customInput);
    const customPem = '-----BEGIN TEST KEY-----\nCUSTOM-KEEP\n-----END TEST KEY-----';
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: customPem } });
    // Backspace 'm' -> 'my_custom_pe' without blur MUST NOT wipe the pasted PEM
    fireEvent.change(customInput, { target: { value: 'my_custom_pe' } });
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe(customPem);
    // Committing a non-PEM custom field on blur clears value across the boundary
    fireEvent.blur(customInput);
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).value).toBe('');

    // 4. Switching PEM -> PEM (cert_pem -> key_pem) clears pasted PEM and cancels an in-flight read cleanly
    fireEvent.change(within(credForm).getByLabelText(/^Credential Field Name$/i), { target: { value: 'cert_pem' } });
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), {
      target: { value: '-----BEGIN TEST CERT-----\nCERT-BODY\n-----END TEST CERT-----' },
    });
    const deferred: { resolve?: (v: ArrayBuffer) => void } = {};
    const slowFile = new File(['placeholder'], 'slow-cert.pem', { type: 'text/plain' });
    Object.defineProperty(slowFile, 'arrayBuffer', {
      value: () =>
        new Promise<ArrayBuffer>((resolve) => {
          deferred.resolve = resolve;
        }),
    });
    fireEvent.change(within(credForm).getByLabelText(/Select PEM File/i), { target: { files: [slowFile] } });
    fireEvent.change(within(credForm).getByLabelText(/^Credential Field Name$/i), { target: { value: 'key_pem' } });
    await act(async () => {
      deferred.resolve?.(new TextEncoder().encode('-----BEGIN TEST KEY-----\nSTALE\n-----END TEST KEY-----').buffer);
      await new Promise((r) => setTimeout(r, 0));
    });
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe('');

    // 5. Pasting > 256 KB fails fast client-side without invoking app_store_credential
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'A'.repeat(257 * 1024) } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/exceeds the 256 KB maximum/i);
    });
    expect(bridge.callServerTool).not.toHaveBeenCalledWith('app_store_credential', expect.anything());

    // 6. Keyring save failure preserves value & shows alert; save uses aria-disabled (keeping focus) and separates save status from App refresh failure
    const goodPem = '-----BEGIN TEST KEY-----\nGOOD\n-----END TEST KEY-----';
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: goodPem } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));

    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/Could not store credential: Keyring locked/i);
    });
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe(goodPem);

    failSave = false;
    holdSave = true;
    const submitBtn = within(credForm).getByRole('button', { name: /Save to Keyring/i });
    submitBtn.focus();
    fireEvent.click(submitBtn);
    expect(submitBtn).toHaveAttribute('aria-disabled', 'true');
    expect(submitBtn).not.toBeDisabled(); // focus-preserving aria-disabled instead of native disabled

    await act(async () => {
      saveDeferred.resolve?.({ status: 'stored', has_credentials: true });
      await new Promise((r) => setTimeout(r, 0));
    });
    await waitFor(() => {
      expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLTextAreaElement).value).toBe('');
      expect(within(credForm).getByRole('status')).toHaveTextContent(/Credential saved securely to OS Keyring/i);
      // App-level alert banner separately reports the failed refresh without falsely saying credential save failed
      expect(screen.getByRole('alert')).toHaveTextContent(/Unable to load Connections data: Refresh timeout/i);
    });

    // 7. Unmounting during an in-flight PEM file read logs zero console errors/act warnings
    const errSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      const unmountDeferred: { resolve?: (v: ArrayBuffer) => void } = {};
      const unmountFile = new File(['placeholder'], 'unmount.pem');
      Object.defineProperty(unmountFile, 'arrayBuffer', {
        value: () =>
          new Promise<ArrayBuffer>((resolve) => {
            unmountDeferred.resolve = resolve;
          }),
      });
      fireEvent.change(within(credForm).getByLabelText(/Select PEM File/i), { target: { files: [unmountFile] } });
      unmount();
      await act(async () => {
        unmountDeferred.resolve?.(
          new TextEncoder().encode('-----BEGIN TEST KEY-----\nAFTER\n-----END TEST KEY-----').buffer,
        );
        await new Promise((r) => setTimeout(r, 0));
      });
      expect(errSpy).not.toHaveBeenCalled();
    } finally {
      errSpy.mockRestore();
    }
  });

  it('renders live RealEstateTab and PlanningTab across all 8 tabs and preserves planningFilters on currency toggle', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    // Real Estate tab renders live RealEstateTab (not RoadmapPreviewTab)
    fireEvent.click(screen.getByRole('tab', { name: /Real Estate/i }));
    await waitFor(() => {
      expect(screen.getByText(/Primary Residence — Excluded from Rental NOI/i)).toBeInTheDocument();
      expect(screen.getByText(/Demo US Managed Rental/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Phase 5 Module/i)).not.toBeInTheDocument();

    // Planning tab renders live PlanningTab, supports mode/filter edits, and preserves them across EUR toggle
    fireEvent.click(screen.getByRole('tab', { name: /Planning/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Working Years Accumulation/i })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: /Retirement Drawdown/i })).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText(/Monthly Surplus \(USD\)/i), { target: { value: '5000' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'planning',
          currency: 'USD',
          filters: expect.objectContaining({ monthly_surplus_usd: 5000 }),
        }),
      );
    });

    // Toggle currency USD -> EUR preserves edited planningFilters
    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'planning',
          currency: 'EUR',
          filters: expect.objectContaining({ monthly_surplus_usd: 5000 }),
        }),
      );
    });

    // Switching Demo -> Live resets planningUserEditedRef so next planning fetch sends empty {} filters
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Switch to Live Ledger/i })).toBeInTheDocument();
    });
    (bridge.callServerTool as ReturnType<typeof vi.fn>).mockClear();
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('switch_data_mode', { mode: 'live' });
    });
    fireEvent.click(screen.getByRole('tab', { name: /Planning/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_get_dashboard_state', {
        tab: 'planning',
        currency: 'EUR',
        filters: {},
      });
    });
  });

  it('shows actionable error alert with Retry instead of hanging when a stale server omits tab payload keys', async () => {
    let returnFullAnalyst = false;
    const bridge = makeBridge({
      callServerTool: vi.fn(async (_name, args) => {
        if (args?.tab === 'analyst' && !returnFullAnalyst) {
          // Simulate an outdated Phase-1 MCP server falling through to its else branch
          return {
            tab: 'analyst',
            currency: 'USD',
            data_mode: 'demo',
            net_worth: SAMPLE_NW,
            benchmarks_available: ['^GSPC', '^NDX'],
          };
        }
        return {
          tab: String(args?.tab ?? 'overview'),
          currency: 'USD',
          data_mode: 'demo',
          analyst: SAMPLE_ANALYST,
        };
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: /Analyst/i }));

    await waitFor(() => {
      const alert = screen.getByRole('alert');
      expect(alert).toHaveTextContent(/Unable to load Analyst data/i);
      expect(alert).toHaveTextContent(/missing analyst/i);
      expect(alert).toHaveTextContent(/restart/i);
    });
    // Empty loading placeholder MUST NOT remain stuck beneath the error banner
    expect(screen.queryByText(/Loading Portfolio Analyst/i)).not.toBeInTheDocument();

    // Clicking Retry once the restarted server returns the analyst payload recovers cleanly
    returnFullAnalyst = true;
    fireEvent.click(screen.getByRole('button', { name: /Retry/i }));

    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    });
  });

  it('flags partial multi-key tab responses while keeping the available section visible', async () => {
    const bridge = makeBridge({
      callServerTool: vi.fn(async () => ({
        tab: 'tax',
        currency: 'USD',
        tlh: SAMPLE_TLH,
      })),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/missing tax_plan/i);
      expect(screen.getByText(/Tax Planning & Tax-Loss Harvesting/i)).toBeInTheDocument();
    });
  });

  it('validates tab IDs and missing tab payload keys across non-object values', () => {
    expect(isTabId('accounts')).toBe(true);
    expect(isTabId('analyst')).toBe(true);
    expect(isTabId('planning')).toBe(true);
    expect(isTabId('nonexistent')).toBe(false);
    expect(isTabId(null)).toBe(false);

    expect(getMissingTabKeys('accounts', {})).toEqual(['accounts_overview']);
    expect(getMissingTabKeys('accounts', { accounts_overview: SAMPLE_ACCOUNTS })).toEqual([]);
    expect(getMissingTabKeys('analyst', { analyst: null })).toEqual(['analyst']);
    expect(getMissingTabKeys('analyst', { analyst: [] })).toEqual(['analyst']);
    expect(getMissingTabKeys('analyst', { analyst: SAMPLE_ANALYST })).toEqual([]);
    expect(getMissingTabKeys('planning', { accumulation: SAMPLE_ACCUMULATION })).toEqual(['drawdown']);
    expect(
      getMissingTabKeys('planning', {
        accumulation: SAMPLE_ACCUMULATION,
        drawdown: SAMPLE_DRAWDOWN,
      }),
    ).toEqual([]);

    // extractStructured rejects non-plain-object JSON text and array structuredContent
    expect(extractStructured({ content: [{ type: 'text', text: 'null' }] })).toEqual({});
    expect(extractStructured({ content: [{ type: 'text', text: '[1, 2, 3]' }] })).toEqual({});
    expect(extractStructured({ structuredContent: [1, 2, 3] })).toEqual({ structuredContent: [1, 2, 3] });
    expect(extractStructured(['not', 'an', 'object'])).toEqual({});
  });

  it('ignores stale tab failures after switching tabs and recovers when RPC throws', async () => {
    const deferred: { reject?: (reason: Error) => void } = {};
    const bridge = makeBridge({
      callServerTool: vi.fn(async (_name, args) => {
        if (args?.tab === 'analyst') {
          return new Promise<Record<string, unknown>>((_resolve, reject) => {
            deferred.reject = reject;
          });
        }
        return {
          tab: String(args?.tab ?? 'overview'),
          currency: 'USD',
          net_worth: SAMPLE_NW,
          rebalancing: SAMPLE_REBAL,
        };
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW }}
      />,
    );

    // Start slow Analyst request, then immediately switch to Allocation
    fireEvent.click(screen.getByRole('tab', { name: /Analyst/i }));
    fireEvent.click(screen.getByRole('tab', { name: /Allocation/i }));

    await waitFor(() => {
      expect(screen.getByText(/No Orders Placed/i)).toBeInTheDocument();
    });

    // Rejecting the stale Analyst request MUST NOT clobber Allocation with an error banner
    deferred.reject?.(new Error('Stale Analyst failure'));
    await Promise.resolve();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('binds Retry to load_demo_data when loading demo dataset fails instead of calling dashboard state', async () => {
    let failOnce = true;
    const callServerTool = vi.fn(async (name: string, _args?: Record<string, unknown>) => {
      if (name === 'load_demo_data') {
        if (failOnce) {
          failOnce = false;
          throw new Error('Disk busy');
        }
        return { status: 'seeded', data_mode: 'demo' };
      }
      return { net_worth: SAMPLE_NW };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', data_mode: 'live', net_worth: EMPTY_NW }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not load demo dataset: Disk busy/i);
    });

    const retryBtn = screen.getByRole('button', { name: /Retry loading demo dataset/i });
    fireEvent.click(retryBtn);

    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(callServerTool).toHaveBeenCalledWith('load_demo_data', { reset: true });
      expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    });
    expect(callServerTool.mock.calls.filter(([n]) => n === 'load_demo_data')).toHaveLength(2);
  });

  it('keeps tab content visible (does not suppress empty loading) for unrelated action error banners', async () => {
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name: string) => {
        if (name === 'load_demo_data') {
          throw new Error('Disk busy');
        }
        return new Promise<Record<string, unknown>>(() => {});
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', data_mode: 'live', net_worth: EMPTY_NW }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not load demo dataset: Disk busy/i);
    });

    // Switching to an unloaded tab while an action banner is active still shows that tab's loading state
    // (suppressEmptyLoading only applies to active-tab payload/connection errors)
    fireEvent.click(screen.getByRole('tab', { name: /Analyst/i }));
    expect(screen.getByRole('alert')).toHaveTextContent(/Could not load demo dataset: Disk busy/i);
    expect(screen.getByText(/Loading Portfolio Analyst/i)).toBeInTheDocument();

    // User can dismiss the action error banner cleanly
    fireEvent.click(screen.getByRole('button', { name: /Dismiss error/i }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('supports Edit, inline-confirmed Delete (protecting market_data_global), and Enable Banking Authorize SCA flow in ConnectionsTab', async () => {
    const richConnections: ConnectionsPayload = {
      ...SAMPLE_CONNECTIONS,
      shared_enable_banking: { has_private_key: true, has_app_id: true, ready: true },
      institutions: [
        {
          id: 'market_data_global',
          name: 'Daily Market Prices, FX & Benchmarks',
          connector_type: 'market_data',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: true,
        },
        {
          id: 'openbank_es',
          name: 'Openbank Draft',
          connector_type: 'enable_banking',
          country_group: 'ES',
          require_vpn_match: true,
          enabled: false,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://www.openbank.es',
          config: {
            aspsp_name: 'Openbank',
            aspsp_country: 'ES',
            redirect_url: 'https://callback.example/',
            tx_lookback_days: 120,
          },
          accounts_count: 2,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    };

    const callServerTool = vi.fn(async (name: string, _args?: Record<string, unknown>) => {
      if (name === 'app_enable_banking_list_aspsps') {
        return {
          country: 'ES',
          aspsps: [{ name: 'Openbank', country: 'ES', maximum_consent_validity_days: 180 }],
        };
      }
      if (name === 'app_enable_banking_start_auth') {
        return {
          institution_id: 'openbank_es',
          auth_url: 'https://tilasto.enablebanking.example/sca/openbank',
          aspsp_name: 'Openbank',
          aspsp_country: 'ES',
          valid_until: '2027-05-15T00:00:00Z',
          effective_valid_days: 180,
          max_consent_days: 180,
        };
      }
      if (name === 'app_enable_banking_complete_auth') {
        return {
          status: 'authorized',
          institution_id: 'openbank_es',
          accounts_authorized: 2,
          consent_expires_at: '2027-05-15T00:00:00Z',
          has_credentials: true,
        };
      }
      if (name === 'app_delete_institution') {
        return { status: 'deleted', institution_id: 'openbank_es', deleted_accounts: 2, credentials_deleted: true };
      }
      return { connections: richConnections };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: richConnections }}
      />,
    );

    // Shared Enable Banking readiness badge shown; built-in market_data_global hides Edit and Delete
    expect(screen.getByText(/Shared Enable Banking Key: Ready/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Edit Daily Market Prices/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete Daily Market Prices/i })).not.toBeInTheDocument();

    // 1. Edit openbank_es: slug readOnly, connector select disabled, portal_url cleared, mode='update', enabled omitted
    fireEvent.click(screen.getByRole('button', { name: /Edit Openbank Draft/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    const slugInput = within(editForm).getByLabelText(/^Institution Slug$/i) as HTMLInputElement;
    expect(slugInput).toHaveAttribute('readonly');
    expect(slugInput.value).toBe('openbank_es');
    expect(within(editForm).getByLabelText(/Connector Type/i)).toBeDisabled();

    fireEvent.change(within(editForm).getByLabelText(/Institution Display Name/i), {
      target: { value: 'Openbank Spain' },
    });
    fireEvent.change(within(editForm).getByLabelText(/Optional Portal URL/i), { target: { value: '' } });
    fireEvent.click(within(editForm).getByRole('button', { name: /Save Changes/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'update',
          id: 'openbank_es',
          name: 'Openbank Spain',
          portal_url: null,
          config: {},
        }),
      });
    });
    const addCallArgs = callServerTool.mock.calls.find(([n]) => n === 'app_add_institution')?.[1];
    expect(addCallArgs).toBeDefined();
    expect((addCallArgs as { payload: Record<string, unknown> }).payload).not.toHaveProperty('enabled');

    // 2. Enable Banking Authorize SCA flow: focus management, Load Banks, clear datalist on country change,
    //    Generate Login Link -> Open Bank Login -> Complete Authorization
    const authBtn = screen.getByRole('button', { name: /Authorize SCA for Openbank Draft/i });
    fireEvent.click(authBtn);
    const authPanel = screen.getByRole('region', { name: /Enable Banking AIS Authorization/i });
    await waitFor(() => {
      expect(document.activeElement).toBe(within(authPanel).getByRole('heading'));
    });

    fireEvent.click(within(authPanel).getByRole('button', { name: /Load Banks/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_enable_banking_list_aspsps', {
        country: 'ES',
        institution_id: 'openbank_es',
      });
      expect(authPanel.querySelectorAll('datalist option')).toHaveLength(1);
    });

    // S16: Changing ASPSP Country clears stale datalist options
    fireEvent.change(within(authPanel).getByLabelText(/ASPSP Country/i), { target: { value: 'DE' } });
    expect(authPanel.querySelectorAll('datalist option')).toHaveLength(0);
    fireEvent.change(within(authPanel).getByLabelText(/ASPSP Country/i), { target: { value: 'ES' } });

    fireEvent.click(within(authPanel).getByRole('button', { name: /1\. Generate Bank Login Link/i }));
    await waitFor(() => {
      expect(within(authPanel).getByRole('button', { name: /Open Bank Login/i })).toBeInTheDocument();
    });
    fireEvent.click(within(authPanel).getByRole('button', { name: /Open Bank Login/i }));
    expect(bridge.openLink).toHaveBeenCalledWith('https://tilasto.enablebanking.example/sca/openbank');

    fireEvent.change(within(authPanel).getByLabelText(/Enable Banking Callback URL/i), {
      target: { value: 'https://callback.example/?code=cbCode123&state=st1' },
    });
    fireEvent.click(within(authPanel).getByRole('button', { name: /2\. Complete Authorization/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_enable_banking_complete_auth', {
        institution_id: 'openbank_es',
        callback_url_or_code: 'https://callback.example/?code=cbCode123&state=st1',
      });
    });

    // 3. Inline Delete confirmation: focus management on open & Cancel, then Confirm Delete
    const deleteBtn = screen.getByRole('button', { name: /Delete Openbank Draft/i });
    fireEvent.click(deleteBtn);
    const delPanel = screen.getByRole('region', { name: /Confirm Institution Deletion/i });
    await waitFor(() => {
      expect(document.activeElement).toBe(within(delPanel).getByRole('heading'));
    });
    fireEvent.click(within(delPanel).getByRole('button', { name: /Cancel deletion/i }));
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: /Confirm Institution Deletion/i })).not.toBeInTheDocument();
      expect(document.activeElement).toBe(deleteBtn);
    });

    fireEvent.click(deleteBtn);
    const delPanel2 = screen.getByRole('region', { name: /Confirm Institution Deletion/i });
    expect(delPanel2).toHaveTextContent(/2 linked account\(s\)/i);
    const deleteCredsCheckbox = within(delPanel2).getByRole('checkbox') as HTMLInputElement;
    expect(deleteCredsCheckbox.checked).toBe(false);
    fireEvent.click(deleteCredsCheckbox);
    expect(deleteCredsCheckbox.checked).toBe(true);

    fireEvent.click(within(delPanel2).getByRole('button', { name: /Confirm Delete/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_delete_institution', {
        institution_id: 'openbank_es',
        delete_credentials: true,
      });
    });
  });

  it('surfaces auth errors via role=alert, defaults EU country_group to ES, and displays delete warnings honestly (S5, S15)', async () => {
    const euConnections: ConnectionsPayload = {
      ...SAMPLE_CONNECTIONS,
      institutions: [
        {
          id: 'eu_bank_generic',
          name: 'EU Generic Bank',
          connector_type: 'enable_banking',
          country_group: 'EU',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    };

    const callServerTool = vi.fn(async (name: string, _args?: Record<string, unknown>) => {
      if (name === 'app_enable_banking_start_auth') {
        throw new Error('Enable Banking /auth returned HTTP 401');
      }
      if (name === 'app_enable_banking_complete_auth') {
        throw new Error("Callback 'state' mismatch");
      }
      if (name === 'app_delete_institution') {
        return {
          status: 'deleted',
          institution_id: 'eu_bank_generic',
          deleted_accounts: 0,
          credentials_deleted: false,
          warnings: ["Could not delete keyring entry 'eu_bank_generic:token': KeyringLocked"],
        };
      }
      return { connections: euConnections };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: euConnections }}
      />,
    );

    // S5: country_group='EU' defaults ASPSP Country input to 'ES', NOT 'EU'
    const authBtn = screen.getByRole('button', { name: /Authorize SCA for EU Generic Bank/i });
    fireEvent.click(authBtn);
    const authPanel = screen.getByRole('region', { name: /Enable Banking AIS Authorization/i });
    expect((within(authPanel).getByLabelText(/ASPSP Country/i) as HTMLInputElement).value).toBe('ES');

    // Start auth error renders in role="alert"
    fireEvent.change(within(authPanel).getByLabelText(/ASPSP Bank Name/i), { target: { value: 'Openbank' } });
    fireEvent.click(within(authPanel).getByRole('button', { name: /1\. Generate Bank Login Link/i }));
    await waitFor(() => {
      expect(within(authPanel).getByRole('alert')).toHaveTextContent(/HTTP 401/i);
    });

    // Complete auth error renders in role="alert"
    fireEvent.change(within(authPanel).getByLabelText(/Enable Banking Callback URL/i), {
      target: { value: 'https://callback.example/?code=abc&state=bad' },
    });
    fireEvent.click(within(authPanel).getByRole('button', { name: /2\. Complete Authorization/i }));
    await waitFor(() => {
      expect(within(authPanel).getByRole('alert')).toHaveTextContent(/state.*mismatch/i);
    });

    // Close auth panel restores focus to trigger button (S14)
    fireEvent.click(within(authPanel).getByRole('button', { name: /Close authorization panel/i }));
    await waitFor(() => {
      expect(document.activeElement).toBe(authBtn);
    });

    // S15: Delete response with warnings displays warning banner and does NOT falsely claim removal
    fireEvent.click(screen.getByRole('button', { name: /Delete EU Generic Bank/i }));
    const delPanel = screen.getByRole('region', { name: /Confirm Institution Deletion/i });
    fireEvent.click(within(delPanel).getByRole('checkbox'));
    fireEvent.click(within(delPanel).getByRole('button', { name: /Confirm Delete/i }));

    await waitFor(() => {
      const warnEl = screen
        .getAllByRole('status')
        .find((el) => /Warnings:.*KeyringLocked/i.test(el.textContent || ''));
      expect(warnEl).toBeTruthy();
      expect(warnEl).toHaveClass('fp-alert--warn');
      expect(warnEl).not.toHaveTextContent(/were also removed/i);
    });
  });

  it('drops stale in-flight auth responses when switching institutions, handles delete not_found, and preserves custom country_group on Edit (H7, M9)', async () => {
    const multiBankConnections: ConnectionsPayload = {
      ...SAMPLE_CONNECTIONS,
      institutions: [
        {
          id: 'bank_a_es',
          name: 'Bank A Spain',
          connector_type: 'enable_banking',
          country_group: 'ES',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: { aspsp_name: 'BankA', aspsp_country: 'ES', redirect_url: 'https://callback.example/' },
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
        {
          id: 'bank_b_de',
          name: 'Bank B Germany',
          connector_type: 'enable_banking',
          country_group: 'DE',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: { aspsp_name: 'BankB', aspsp_country: 'DE', redirect_url: 'https://callback.example/' },
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    };

    const deferredBankAStart: { resolve?: (v: Record<string, unknown>) => void } = {};
    const callServerTool = vi.fn(async (name: string, args?: Record<string, unknown>) => {
      if (name === 'app_enable_banking_start_auth' && args?.institution_id === 'bank_a_es') {
        return new Promise<Record<string, unknown>>((resolve) => {
          deferredBankAStart.resolve = resolve;
        });
      }
      if (name === 'app_delete_institution') {
        return { status: 'not_found', institution_id: 'bank_a_es', deleted_accounts: 0, warnings: [] };
      }
      return { connections: multiBankConnections };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: multiBankConnections }}
      />,
    );

    // 1. H7: Start auth for Bank A, double-click Guard prevents duplicate POST, then switch to Bank B before Bank A resolves!
    fireEvent.click(screen.getByRole('button', { name: /Authorize SCA for Bank A Spain/i }));
    const authPanelA = screen.getByRole('region', { name: /Enable Banking AIS Authorization/i });
    const genBtn = within(authPanelA).getByRole('button', { name: /1\. Generate Bank Login Link/i });
    fireEvent.click(genBtn);
    fireEvent.click(genBtn);
    expect(callServerTool.mock.calls.filter(([n]) => n === 'app_enable_banking_start_auth')).toHaveLength(1);

    // Switch to Bank B while Bank A's request is still in-flight
    fireEvent.click(screen.getByRole('button', { name: /Authorize SCA for Bank B Germany/i }));
    const authPanelB = screen.getByRole('region', { name: /Enable Banking AIS Authorization/i });
    expect(authPanelB).toHaveTextContent(/Bank B Germany/i);

    // Resolving Bank A's stale start_auth MUST NOT leak Bank A's auth_url into Bank B's panel!
    deferredBankAStart.resolve?.({
      institution_id: 'bank_a_es',
      auth_url: 'https://tilasto.enablebanking.example/sca/bank-a-stale',
      aspsp_name: 'BankA',
      aspsp_country: 'ES',
      valid_until: '2027-06-01T00:00:00Z',
      effective_valid_days: 180,
      max_consent_days: 180,
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(within(authPanelB).queryByDisplayValue(/bank-a-stale/i)).not.toBeInTheDocument();

    // 2. Edit Bank B (country_group='DE') -> select MUST open 'Other' with 'DE' instead of resetting to 'US'!
    fireEvent.click(screen.getByRole('button', { name: /Edit Bank B Germany/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    expect((within(editForm).getByLabelText(/Country \/ VPN Group/i) as HTMLSelectElement).value).toBe('__OTHER__');
    expect((within(editForm).getByLabelText(/Other ISO Country Code/i) as HTMLInputElement).value).toBe('DE');
    expect(within(editForm).getByText('Germany')).toBeInTheDocument();

    // 3. M9: Delete returning status='not_found' shows honest warning instead of 'Deleted...'
    fireEvent.click(screen.getByRole('button', { name: /Delete Bank A Spain/i }));
    const delPanel = screen.getByRole('region', { name: /Confirm Institution Deletion/i });
    fireEvent.click(within(delPanel).getByRole('button', { name: /Confirm Delete/i }));
    await waitFor(() => {
      const warnEl = screen
        .getAllByRole('status')
        .find((el) => /already deleted/i.test(el.textContent || ''));
      expect(warnEl).toBeTruthy();
      expect(warnEl).toHaveClass('fp-alert--warn');
    });
  });

  it('detects missing server tools and stale API versions accurately via helpers without false positives', () => {
    expect(
      extractMissingServerTool(
        new Error(
          '[permission_denied] permission_denied: tool "app_delete_institution" not found on mcp server "financial-planner_planner"',
        ),
        'app_delete_institution',
      ),
    ).toBe('app_delete_institution');
    expect(extractMissingServerTool(new Error('Unknown tool: app_enable_banking_start_auth'))).toBe(
      'app_enable_banking_start_auth',
    );
    expect(extractMissingServerTool(new Error('MCP error -32601: Method not found'), 'app_delete_institution')).toBe(
      'app_delete_institution',
    );
    // Non-local / prose false positives MUST NOT trigger stale-server detection
    expect(extractMissingServerTool(new Error('Unknown tool type for connector'), 'sync_sources')).toBeNull();
    expect(extractMissingServerTool(new Error("tool 'get_positions' not found"), 'sync_sources')).toBeNull();
    expect(extractMissingServerTool(new Error("Institution 'openbank_es' not found."))).toBeNull();
    expect(extractMissingServerTool(new Error('Keyring locked'))).toBeNull();
    expect(extractMissingServerTool(new Error('Method not found'))).toBeNull();

    expect(
      detectStaleServerPayload(
        { server_api_version: EXPECTED_SERVER_API_VERSION, server_app_tools: [...REQUIRED_APP_TOOLS] },
        'dashboard_state',
      ),
    ).toBe('current');
    expect(
      detectStaleServerPayload(
        { server_api_version: EXPECTED_SERVER_API_VERSION - 1, server_app_tools: [...REQUIRED_APP_TOOLS] },
        'dashboard_state',
      ),
    ).toMatch(/older than this dashboard UI/i);
    expect(
      detectStaleServerPayload(
        {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: REQUIRED_APP_TOOLS.filter((t) => t !== 'app_delete_institution'),
        },
        'dashboard_state',
      ),
    ).toMatch(/missing required dashboard tool\(s\): app_delete_institution/i);
    const expectedVersionRe = new RegExp(`predates dashboard API v${EXPECTED_SERVER_API_VERSION}`, 'i');
    expect(detectStaleServerPayload({ profile: { base_currency: 'USD' } }, 'dashboard_state')).toMatch(
      expectedVersionRe,
    );
    expect(
      detectStaleServerPayload(
        { net_worth: SAMPLE_NW, rebalancing: SAMPLE_REBAL, connections: SAMPLE_CONNECTIONS },
        'tool_result',
      ),
    ).toMatch(expectedVersionRe);
    expect(detectStaleServerPayload({ tab: 'overview', net_worth: SAMPLE_NW }, 'dashboard_state')).toBe('unknown');
  });

  it('refreshes active tab with aria-disabled focus retention, same-tick double-click guard, per-tab timestamps, tab-switch cancellation, and unmount safety', async () => {
    const updatedRebal: RebalancingPlan = {
      ...SAMPLE_REBAL,
      contribution_usd: 15000,
      mode: 'full_tax_aware',
      total_value_usd: 125000,
      post_trade_total_usd: 140000,
    };
    const deferredFirst: { resolve?: (val: Record<string, unknown>) => void } = {};
    const deferredSecond: { resolve?: (val: Record<string, unknown>) => void } = {};
    const deferredThird: { resolve?: (val: Record<string, unknown>) => void } = {};
    let callCount = 0;
    const callServerTool = vi.fn((name: string, args: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state') {
        callCount += 1;
        if (callCount === 1) {
          return new Promise<Record<string, unknown>>((resolve) => {
            deferredFirst.resolve = resolve;
          });
        }
        if (callCount === 2 && args.tab === 'allocation') {
          return new Promise<Record<string, unknown>>((resolve) => {
            deferredSecond.resolve = resolve;
          });
        }
        if (args.tab === 'overview') {
          return Promise.resolve({
            tab: 'overview',
            currency: args.currency || 'EUR',
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            net_worth: SAMPLE_NW,
          });
        }
        return new Promise<Record<string, unknown>>((resolve) => {
          deferredThird.resolve = resolve;
        });
      }
      return Promise.resolve({});
    });
    const bridge = makeBridge({ callServerTool });

    const { unmount } = render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'allocation',
          currency: 'EUR',
          rebalancing: { ...SAMPLE_REBAL, contribution_usd: 15000, mode: 'full_tax_aware' },
        }}
      />,
    );

    const refreshBtn = screen.getByRole('button', { name: /Refresh Allocation data/i });
    refreshBtn.focus();
    // Fire two clicks synchronously in the same act() to genuinely exercise isRefreshingRef guard
    act(() => {
      fireEvent.click(refreshBtn);
      fireEvent.click(refreshBtn);
    });

    expect(callServerTool).toHaveBeenCalledTimes(1);
    expect(callServerTool).toHaveBeenCalledWith('app_get_dashboard_state', {
      tab: 'allocation',
      currency: 'EUR',
      filters: { contribution_usd: 15000, mode: 'full_tax_aware' },
    });
    // aria-disabled keeps focus on the Refresh button instead of dropping to <body>
    expect(refreshBtn).toHaveAttribute('aria-disabled', 'true');
    expect(refreshBtn).toHaveAttribute('aria-busy', 'true');
    expect(refreshBtn).toHaveTextContent('Refreshing…');
    expect(document.activeElement).toBe(refreshBtn);

    await act(async () => {
      deferredFirst.resolve?.({
        tab: 'allocation',
        currency: 'EUR',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        rebalancing: updatedRebal,
      });
    });

    await waitFor(() => {
      expect(refreshBtn).toHaveAttribute('aria-disabled', 'false');
      expect(refreshBtn).toHaveTextContent('Refresh');
    });
    expect(refreshBtn.getAttribute('title')).toMatch(/last loaded \d{2}:\d{2}:\d{2}/i);

    // Start a second refresh on Allocation, then immediately switch tabs to Overview before it settles:
    // Refresh MUST immediately clear its busy state and stale Allocation response must NOT clobber Overview!
    fireEvent.click(refreshBtn);
    expect(refreshBtn).toHaveAttribute('aria-busy', 'true');
    fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Refresh Overview data/i })).toHaveAttribute('aria-busy', 'false');
    });
    // Per-tab timestamp: switching back to Connections (never loaded) does NOT show Allocation/Overview timestamp
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    const connRefreshBtn = screen.getByRole('button', { name: /Refresh Connections data/i });
    expect(connRefreshBtn.getAttribute('title')).not.toMatch(/last loaded/i);

    // Resolve stale Allocation refresh + start pending refresh then unmount (zero warnings/errors)
    await act(async () => {
      deferredSecond.resolve?.({
        tab: 'allocation',
        currency: 'EUR',
        rebalancing: updatedRebal,
      });
    });
    fireEvent.click(connRefreshBtn);
    unmount();
    await act(async () => {
      deferredThird.resolve?.({
        tab: 'connections',
        currency: 'EUR',
        connections: SAMPLE_CONNECTIONS,
      });
    });
  });

  it('surfaces stale-server restart banner on missing app_delete_institution error, restores focus on Dismiss, displays profile_reload_warning, and clears after Re-check succeeds', async () => {
    let serverRestarted = false;
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_delete_institution') {
        throw new Error(
          '[permission_denied] permission_denied: tool "app_delete_institution" not found on mcp server "financial-planner_planner"',
        );
      }
      if (name === 'app_get_dashboard_state') {
        if (!serverRestarted) {
          return {
            tab: 'connections',
            currency: 'USD',
            profile: { base_currency: 'USD' },
            connections: SAMPLE_CONNECTIONS,
          };
        }
        return {
          tab: 'connections',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          profile: { base_currency: 'USD' },
          profile_reload_warning: 'Could not reload profile.yaml (YAMLError); keeping last valid profile.',
          connections: SAMPLE_CONNECTIONS,
        };
      }
      return {};
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', currency: 'USD', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Delete Demo Global Broker/i }));
    const delPanel = screen.getByRole('region', { name: /Confirm Institution Deletion/i });
    fireEvent.click(within(delPanel).getByRole('button', { name: /Confirm Delete/i }));

    await waitFor(() => {
      const staleBanner = screen.getByTestId('stale-server-banner');
      expect(staleBanner).toHaveAttribute('aria-atomic', 'true');
      expect(staleBanner).toHaveTextContent(/MCP Server Restart Required/i);
      expect(staleBanner).toHaveTextContent(/app_delete_institution/i);
      expect(staleBanner).toHaveTextContent(/Restart the "financial-planner_planner"/i);
    });

    // Dismiss hides banner and restores focus cleanly to the top-header Refresh button
    fireEvent.click(screen.getByRole('button', { name: /Dismiss server restart notice/i }));
    expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /Refresh Connections data/i }));

    // Clicking Refresh re-checks and shows stale banner again while server is still legacy
    fireEvent.click(screen.getByRole('button', { name: /Refresh Connections data/i }));
    await waitFor(() => {
      expect(screen.getByTestId('stale-server-banner')).toHaveTextContent(
        new RegExp(`predates dashboard API v${EXPECTED_SERVER_API_VERSION}`, 'i'),
      );
    });

    // Once MCP server restarts and returns v2 + all required app tools, Re-check clears the stale banner
    // and surfaces any profile_reload_warning cleanly as a dismissible status notice
    serverRestarted = true;
    fireEvent.click(screen.getByRole('button', { name: /Re-check MCP server status/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();
      expect(screen.getByTestId('profile-reload-warning')).toHaveTextContent(/Could not reload profile\.yaml/i);
    });

    fireEvent.click(screen.getByRole('button', { name: /Dismiss profile warning/i }));
    expect(screen.queryByTestId('profile-reload-warning')).not.toBeInTheDocument();
  });

  it('toggles OS Keyring secret visibility via eye icon and auto-remasks on field switch, custom field rename, mode switch, and successful save', async () => {
    // Simulates a server-side validation error (e.g. validate_enable_banking_app_id) on first save
    let failFirstSave = true;
    const deferredSave: { resolve?: (v: Record<string, unknown>) => void } = {};
    let holdSave = false;
    let currentMode: 'demo' | 'live' = 'demo';
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_store_credential') {
        if (failFirstSave) throw new Error('Invalid App ID format');
        if (holdSave) {
          return new Promise<Record<string, unknown>>((resolve) => {
            deferredSave.resolve = resolve;
          });
        }
        return { status: 'stored', has_credentials: true };
      }
      if (name === 'switch_data_mode') {
        currentMode = 'live';
        return { status: 'switched', data_mode: 'live' };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          tab: 'connections',
          currency: 'USD',
          data_mode: currentMode,
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: { ...SAMPLE_CONNECTIONS, data_mode: currentMode },
        };
      }
      return {};
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', currency: 'USD', data_mode: 'demo', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });
    const secretInput = within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement;
    const toggleBtn = within(credForm).getByRole('button', { name: /Show secret/i });

    // 1. Masked by default with autofill/spellcheck hardening and consistent APG toggle ARIA wiring
    expect(secretInput.type).toBe('password');
    expect(secretInput).toHaveAttribute('autocomplete', 'new-password');
    expect(secretInput).toHaveAttribute('autocapitalize', 'off');
    expect(secretInput).toHaveAttribute('autocorrect', 'off');
    expect(secretInput).toHaveAttribute('spellcheck', 'false');
    expect(secretInput).toHaveAttribute('data-1p-ignore', 'true');
    expect(secretInput).toHaveAttribute('data-lpignore', 'true');
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');
    expect(toggleBtn).toHaveAttribute('aria-controls', secretInput.id);
    expect(toggleBtn).toHaveAttribute('title', 'Show secret');

    // 2. Clicking eye button reveals secret without submitting the form, and clicking again re-masks
    fireEvent.change(within(credForm).getByLabelText(/Credential Institution Slug/i), {
      target: { value: 'enable_banking' },
    });
    fireEvent.change(secretInput, { target: { value: 'synthetic-app-id-1234' } });
    fireEvent.click(toggleBtn);
    expect(secretInput.type).toBe('text');
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'true');
    expect(toggleBtn).toHaveAttribute('title', 'Show secret');
    expect(callServerTool).not.toHaveBeenCalledWith('app_store_credential', expect.anything());

    fireEvent.click(toggleBtn);
    expect(secretInput.type).toBe('password');
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');

    // 3. Switching credential field (and renaming a custom non-PEM field on blur) auto-remasks; PEM mode hides eye button
    fireEvent.click(toggleBtn);
    expect(secretInput.type).toBe('text');
    fireEvent.change(within(credForm).getByLabelText(/Credential Field Name/i), { target: { value: '__custom__' } });
    const customInput = within(credForm).getByLabelText(/Custom Credential Field Name/i);
    fireEvent.change(customInput, { target: { value: 'api_key' } });
    fireEvent.blur(customInput);
    fireEvent.change(within(credForm).getByLabelText(/Secret Value/i), { target: { value: 'custom-secret-1' } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Show secret/i }));
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).type).toBe('text');
    // Renaming custom field api_key -> app_secret (same non-PEM mode) still auto-remasks on commit
    fireEvent.change(customInput, { target: { value: 'app_secret' } });
    fireEvent.blur(customInput);
    expect((within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement).type).toBe('password');
    expect(within(credForm).getByRole('button', { name: /Show secret/i })).toHaveAttribute('aria-pressed', 'false');

    fireEvent.change(within(credForm).getByLabelText(/^Credential Field Name$/i), { target: { value: 'private_key_pem' } });
    expect(within(credForm).queryByRole('button', { name: /Show secret/i })).not.toBeInTheDocument();

    // Switch back to app_id and reveal to verify save error keeps visibility while successful save re-masks
    fireEvent.change(within(credForm).getByLabelText(/^Credential Field Name$/i), { target: { value: 'app_id' } });
    const appInput = within(credForm).getByLabelText(/Secret Value/i) as HTMLInputElement;
    const appToggle = within(credForm).getByRole('button', { name: /Show secret/i });
    fireEvent.change(appInput, { target: { value: 'bad-id-typo' } });
    fireEvent.click(appToggle);
    expect(appInput.type).toBe('text');

    // 4. Failed save preserves revealed text so user can fix typo
    fireEvent.submit(credForm);
    await waitFor(() => {
      expect(within(credForm).getByRole('alert')).toHaveTextContent(/Invalid App ID format/i);
    });
    expect(appInput.type).toBe('text');
    expect(appToggle).toHaveAttribute('aria-pressed', 'true');

    // 5. While saving, toggle is aria-disabled (ignores clicks) and on success clears + re-masks
    failFirstSave = false;
    holdSave = true;
    fireEvent.change(appInput, { target: { value: '11111111-2222-3333-4444-555555555555' } });
    fireEvent.click(within(credForm).getByRole('button', { name: /Save to Keyring/i }));
    expect(appToggle).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(appToggle);
    expect(appInput.type).toBe('text'); // Ignored while saving

    await act(async () => {
      deferredSave.resolve?.({ status: 'stored', has_credentials: true });
      await new Promise((r) => setTimeout(r, 0));
    });
    await waitFor(() => {
      expect(appInput.value).toBe('');
      expect(appInput.type).toBe('password');
      expect(appToggle).toHaveAttribute('aria-pressed', 'false');
    });

    // 6. Switching demo -> live mode re-masks immediately before the async switch even finishes
    fireEvent.click(appToggle);
    expect(appInput.type).toBe('text');
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    expect(appInput.type).toBe('password');
    await waitFor(() => {
      expect(appToggle).toHaveAttribute('aria-pressed', 'false');
    });
  });

  it('validates API v18 expectations, flags API v17 stale servers, supports Overview->Accounts institution jump and app_update_account', async () => {
    expect(EXPECTED_SERVER_API_VERSION).toBe(18);
    expect(REQUIRED_APP_TOOLS).toContain('app_check_plugin_updates');
    expect(REQUIRED_APP_TOOLS).toContain('app_install_plugin_update');
    expect(REQUIRED_APP_TOOLS).toContain('app_list_ingested_documents');
    expect(REQUIRED_APP_TOOLS).toContain('app_get_ingested_document_preview');
    expect(REQUIRED_APP_TOOLS).toContain('app_update_ingested_doc_status');
    expect(REQUIRED_APP_TOOLS).toContain('app_update_account');
    expect(REQUIRED_APP_TOOLS).toContain('app_upsert_property');
    expect(REQUIRED_APP_TOOLS).toContain('app_upsert_property_portal');
    expect(REQUIRED_APP_TOOLS).toContain('app_set_ticker_category');
    expect(REQUIRED_APP_TOOLS).toContain('app_import_ticker_categories');
    expect(REQUIRED_APP_TOOLS).toContain('app_reclassify_holdings');
    expect(REQUIRED_APP_TOOLS).toContain('app_list_backups');
    expect(REQUIRED_APP_TOOLS).toContain('app_export_backup');
    expect(REQUIRED_APP_TOOLS).toContain('app_inspect_backup');
    expect(REQUIRED_APP_TOOLS).toContain('app_import_backup');
    expect(REQUIRED_APP_TOOLS).toContain('app_rebuild_net_worth_history');
    expect(REQUIRED_APP_TOOLS).toContain('app_upsert_balance_checkpoint');
    expect(extractMissingServerTool(new Error('Unknown tool: check_plugin_updates'))).toBe('check_plugin_updates');
    expect(extractMissingServerTool(new Error('Unknown tool: update_plugin'))).toBe('update_plugin');
    expect(extractMissingServerTool(new Error('Unknown tool: get_accounts_overview'))).toBe('get_accounts_overview');
    expect(extractMissingServerTool(new Error('Unknown tool: rebuild_net_worth_history'))).toBe(
      'rebuild_net_worth_history',
    );
    expect(extractMissingServerTool(new Error('Unknown tool: export_database_backup'))).toBe(
      'export_database_backup',
    );
    expect(extractMissingServerTool(new Error('Unknown tool: manage_real_estate_asset'))).toBe('manage_real_estate_asset');
    expect(extractMissingServerTool(new Error('Unknown tool: app_set_ticker_category'))).toBe(
      'app_set_ticker_category',
    );
    expect(
      detectStaleServerPayload(
        { server_api_version: 17, server_app_tools: [...REQUIRED_APP_TOOLS] },
        'dashboard_state',
      ),
    ).toMatch(/older than this dashboard UI.*requires v18/i);
    expect(
      detectStaleServerPayload(
        {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: REQUIRED_APP_TOOLS.filter((t) => t !== 'app_export_backup'),
        },
        'dashboard_state',
      ),
    ).toMatch(/missing required dashboard tool\(s\): app_export_backup/i);

    const nwWithInstSummary: NetWorthSummary = {
      ...SAMPLE_NW,
      institution_summary: [
        {
          institution_id: 'demo_ibkr',
          name: 'Demo Global Broker',
          country_group: 'US',
          kind: 'broker',
          brokers_usd: 750000,
          cash_usd: 0,
          debt_usd: 0,
          total_usd: 750000,
          accounts_count: 1,
          holdings_count: 1,
          is_fresh_24h: true,
          last_synced_at: '2026-11-27T12:00:00Z',
        },
        {
          institution_id: 'demo_us_bank',
          name: 'Demo US Bank',
          country_group: 'US',
          kind: 'bank',
          brokers_usd: 0,
          cash_usd: 80000,
          debt_usd: 0,
          total_usd: 80000,
          accounts_count: 1,
          holdings_count: 0,
          is_fresh_24h: true,
          last_synced_at: '2026-11-27T12:00:00Z',
        },
      ],
    };

    const updatedAccounts: AccountsOverviewReport = {
      ...SAMPLE_ACCOUNTS,
      broker_institutions: [
        {
          ...SAMPLE_ACCOUNTS.broker_institutions[0],
          accounts: [
            {
              ...SAMPLE_ACCOUNTS.broker_institutions[0].accounts[0],
              display_name: 'Primary IBKR Trust',
              effective_name: 'Primary IBKR Trust',
            },
          ],
        },
      ],
    };

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_update_account') {
        return {
          status: 'ok',
          account: updatedAccounts.broker_institutions[0].accounts[0],
          accounts_overview: updatedAccounts,
          net_worth: nwWithInstSummary,
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'accounts') {
        return {
          tab: 'accounts',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          accounts_overview: SAMPLE_ACCOUNTS,
        };
      }
      return {
        tab: String(args.tab ?? 'overview'),
        currency: 'USD',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        net_worth: nwWithInstSummary,
      };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'overview', currency: 'USD', net_worth: nwWithInstSummary }}
      />,
    );

    // Overview renders clickable Accounts by Institution card
    const instRegion = screen.getByRole('region', { name: /Accounts by Institution/i });
    const ibkrRow = within(instRegion).getByRole('button', { name: /Demo Global Broker/i });
    fireEvent.click(ibkrRow);

    // Switches straight to Accounts tab filtered to demo_ibkr
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: 'Accounts' })).toHaveAttribute('aria-selected', 'true');
      expect((screen.getByLabelText(/Filter by Institution/i) as HTMLSelectElement).value).toBe('demo_ibkr');
      expect(screen.getByText('Demo Taxable Brokerage')).toBeInTheDocument();
      expect(screen.queryByText('Demo US Checking')).not.toBeInTheDocument();
    });

    // Inline nickname edit submits app_update_account and updates rendered account name
    fireEvent.click(screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i }));
    const editForm = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.change(within(editForm).getByLabelText(/Custom Nickname/i), {
      target: { value: 'Primary IBKR Trust' },
    });
    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_account', {
        account_id: 'demo_ibkr_taxable',
        currency: 'USD',
        display_name: 'Primary IBKR Trust',
      });
      expect(screen.getByText('Primary IBKR Trust')).toBeInTheDocument();
    });
  });

  it('clears stale accountsOverview on live<->demo switch, guards handleUpdateAccount races, supports missing-accounts_overview fallback, handles incomplete accounts Retry, and displays standalone-loan bank net balance on Overview', async () => {
    // 1. Standalone-loan-only bank on Overview shows -$25,000 (total_usd - brokers_usd) matching AccountsTab net_usd
    const nwStandaloneLoan: NetWorthSummary = {
      ...SAMPLE_NW,
      institution_summary: [
        {
          institution_id: 'demo_loan_bank',
          name: 'Demo Auto Loan Lender',
          country_group: 'US',
          kind: 'bank',
          brokers_usd: 0,
          cash_usd: 0,
          debt_usd: 25000,
          total_usd: -25000,
          accounts_count: 1,
          holdings_count: 0,
          is_fresh_24h: false,
          last_synced_at: null,
        },
      ],
    };

    const liveAccounts: AccountsOverviewReport = {
      ...SAMPLE_ACCOUNTS,
      broker_institutions: [
        {
          ...SAMPLE_ACCOUNTS.broker_institutions[0],
          accounts: [
            {
              ...SAMPLE_ACCOUNTS.broker_institutions[0].accounts[0],
              effective_name: 'Private Live Brokerage',
              name: 'Private Live Brokerage',
            },
          ],
        },
      ],
    };
    const updatedLiveAccounts: AccountsOverviewReport = {
      ...liveAccounts,
      broker_institutions: [
        {
          ...liveAccounts.broker_institutions[0],
          accounts: [
            {
              ...liveAccounts.broker_institutions[0].accounts[0],
              display_name: 'Renamed Live Brokerage',
              effective_name: 'Renamed Live Brokerage',
            },
          ],
        },
      ],
    };

    let failDemoAccounts = false;
    let returnIncompleteAccounts = false;
    let omitAccountsInUpdateResponse = false;
    const deferredFetch: { resolve?: (v: Record<string, unknown>) => void } = {};
    let holdAccountsFetch = false;
    let currentAccountsPayload: AccountsOverviewReport = liveAccounts;

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'load_demo_data') {
        failDemoAccounts = true;
        return { status: 'seeded', data_mode: 'demo' };
      }
      if (name === 'app_update_account') {
        currentAccountsPayload = updatedLiveAccounts;
        if (omitAccountsInUpdateResponse) {
          return { status: 'ok', account: updatedLiveAccounts.broker_institutions[0].accounts[0] };
        }
        return {
          status: 'ok',
          account: updatedLiveAccounts.broker_institutions[0].accounts[0],
          accounts_overview: updatedLiveAccounts,
          net_worth: nwStandaloneLoan,
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'accounts') {
        if (failDemoAccounts) {
          throw new Error('Demo accounts error');
        }
        if (returnIncompleteAccounts) {
          return {
            tab: 'accounts',
            currency: 'USD',
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
          };
        }
        if (holdAccountsFetch) {
          holdAccountsFetch = false;
          return new Promise<Record<string, unknown>>((resolve) => {
            deferredFetch.resolve = resolve;
          });
        }
        return {
          tab: 'accounts',
          currency: String(args.currency ?? 'USD'),
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          accounts_overview: currentAccountsPayload,
        };
      }
      return {
        tab: String(args.tab ?? 'overview'),
        currency: 'USD',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        net_worth: nwStandaloneLoan,
        connections: { ...SAMPLE_CONNECTIONS, data_mode: 'live' },
      };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: nwStandaloneLoan,
          accounts_overview: liveAccounts,
        }}
      />,
    );

    const bankGroup = screen.getByRole('group', { name: 'Bank institutions' });
    expect(within(bankGroup).getByRole('button', { name: /Demo Auto Loan Lender/i })).toHaveTextContent('-$25,000');

    // 2. Earlier in-flight accounts fetch MUST NOT clobber a newer app_update_account save
    holdAccountsFetch = true;
    fireEvent.click(screen.getByRole('tab', { name: 'Accounts' }));
    expect(screen.getByText('Private Live Brokerage')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Edit account Private Live Brokerage/i }));
    const editForm = screen.getByRole('form', { name: /Edit account Private Live Brokerage/i });
    fireEvent.change(within(editForm).getByLabelText(/Custom Nickname/i), {
      target: { value: 'Renamed Live Brokerage' },
    });
    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(screen.getByText('Renamed Live Brokerage')).toBeInTheDocument();
    });

    // Resolve earlier stale fetch -> MUST NOT overwrite Renamed Live Brokerage back to Private Live Brokerage!
    await act(async () => {
      deferredFetch.resolve?.({
        tab: 'accounts',
        currency: 'USD',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        accounts_overview: liveAccounts,
      });
      await Promise.resolve();
    });
    expect(screen.getByText('Renamed Live Brokerage')).toBeInTheDocument();

    // 3. Fallback refetch when app_update_account omits accounts_overview
    omitAccountsInUpdateResponse = true;
    const callsBeforeFallback = callServerTool.mock.calls.filter(
      ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'accounts',
    ).length;
    fireEvent.click(screen.getByRole('button', { name: /Edit account Renamed Live Brokerage/i }));
    fireEvent.click(
      within(screen.getByRole('form', { name: /Edit account Renamed Live Brokerage/i })).getByRole('button', {
        name: /Reset Overrides/i,
      }),
    );
    await waitFor(() => {
      const callsAfter = callServerTool.mock.calls.filter(
        ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'accounts',
      ).length;
      expect(callsAfter).toBe(callsBeforeFallback + 1);
    });
    omitAccountsInUpdateResponse = false;

    // 4. Switching Live -> Demo clears live accountsOverview immediately so private live accounts NEVER leak under Demo Mode
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Load Isolated Demo Data/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('tab', { name: 'Accounts' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Unable to load Accounts data: Demo accounts error/i);
    });
    expect(screen.queryByText('Renamed Live Brokerage')).not.toBeInTheDocument();
    expect(screen.queryByText('Private Live Brokerage')).not.toBeInTheDocument();

    // 5. Incomplete accounts payload -> Retry recovers cleanly
    failDemoAccounts = false;
    returnIncompleteAccounts = true;
    fireEvent.click(screen.getByRole('button', { name: /Retry loading Accounts/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/missing accounts_overview/i);
    });
    returnIncompleteAccounts = false;
    currentAccountsPayload = SAMPLE_ACCOUNTS;
    fireEvent.click(screen.getByRole('button', { name: /Retry loading Accounts/i }));
    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(screen.getByText('Demo Taxable Brokerage')).toBeInTheDocument();
    });
  });

  it('rolls back Real Estate period on error with Retry, clears stale realEstate on Demo switch, and offers hoa_statement Drive hint', async () => {
    let failPeriod2025 = true;
    const baseRe = {
      display_currency: 'USD' as const,
      period: 'TTM',
      available_years: [2026, 2025],
      fx_usd_per_eur: 1.1,
      fx_as_of: '2026-10-15',
      summary: {
        total_real_estate_value_usd: 300000,
        total_mortgage_debt_usd: 150000,
        primary_residence_equity_usd: 0,
        rental_equity_usd: 150000,
        rental_annual_noi_usd: 18000,
        rental_annual_debt_service_usd: 12000,
        rental_annual_net_cashflow_usd: 6000,
        portfolio_cap_rate_pct: 6.0,
        portfolio_roe_pct: 4.0,
        rental_count: 1,
        primary_residence_count: 0,
      },
      portals: [],
      primary_residences: [],
      rentals: [
        {
          id: 'live_prop_1',
          name: 'Private Live Rental',
          property_role: 'managed_rental',
          property_manager: 'appfolio',
          country: 'US',
          currency: 'USD',
          estimated_value_local: 300000,
          estimated_value_usd: 300000,
          mortgage_balance_usd: 150000,
          equity_usd: 150000,
          ltv_pct: 50,
          cashflow_basis: 'estimated_targets',
          months_observed: 0,
          annual_gross_rent_usd: 24000,
          annual_operating_expenses_usd: 6000,
          annual_noi_usd: 18000,
          annual_capex_usd: 0,
          annual_debt_service_usd: 12000,
          annual_net_cashflow_usd: 6000,
          cap_rate_pct: 6.0,
          cash_on_equity_roe_pct: 4.0,
          dscr: 1.5,
          mortgages: [],
          recent_statements: [],
        },
      ],
      warnings: [],
      advisory_disclaimer: 'Disclaimer',
    };

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'load_demo_data') return { status: 'ok', data_mode: 'demo' };
      if (name === 'app_get_dashboard_state' && args.tab === 'connections') {
        return {
          tab: 'connections',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: SAMPLE_CONNECTIONS,
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'real_estate') {
        const reqPeriod = (args.filters as { period?: string } | undefined)?.period || 'TTM';
        if (reqPeriod === '2025' && failPeriod2025) {
          throw new Error('Period 2025 backend error');
        }
        return {
          tab: 'real_estate',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          real_estate: { ...baseRe, period: reqPeriod },
        };
      }
      return {
        tab: args.tab,
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
      };
    });

    const bridge = makeBridge({ callServerTool });
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'real_estate',
          data_mode: 'live',
          currency: 'USD',
          real_estate: baseRe,
          connections: SAMPLE_CONNECTIONS,
        }}
      />,
    );

    // 1. Period switch failure rolls back pressed button to TTM and offers Retry recovery
    const btnTTM = screen.getByRole('button', { name: 'TTM' });
    const btn2025 = screen.getByRole('button', { name: '2025' });
    expect(btnTTM).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(btn2025);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Retry loading Real Estate/i })).toBeInTheDocument();
      expect(btnTTM).toHaveAttribute('aria-pressed', 'true');
      expect(btn2025).toHaveAttribute('aria-pressed', 'false');
    });

    failPeriod2025 = false;
    fireEvent.click(screen.getByRole('button', { name: /Retry loading Real Estate/i }));
    await waitFor(() => {
      expect(btn2025).toHaveAttribute('aria-pressed', 'true');
    });

    // 2. ConnectionsTab Drive folder parser hint includes hoa_statement option
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Load Isolated Demo Data/i })).toBeInTheDocument();
    });
    const parserSelect = screen.getByLabelText(/Parser Hint/i);
    expect(within(parserSelect).getByRole('option', { name: /HOA/i })).toHaveValue('hoa_statement');

    // 3. Switching Live -> Demo clears live realEstate immediately
    callServerTool.mockImplementationOnce(async () => ({ status: 'ok', data_mode: 'demo' }));
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });
    callServerTool.mockImplementationOnce(async () => {
      throw new Error('Demo RE error');
    });
    fireEvent.click(screen.getByRole('tab', { name: /Real Estate/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Demo RE error/i);
    });
    expect(screen.queryByText('Private Live Rental')).not.toBeInTheDocument();
  });

  it('syncs ticker category edits, auto-categorize, and allocation targets across Accounts and Allocation tabs and clears overrides on live<->demo switch', async () => {
    const accountsWithVoo: AccountsOverviewReport = {
      ...SAMPLE_ACCOUNTS,
      available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
    };
    const accountsAfterEdit: AccountsOverviewReport = {
      ...accountsWithVoo,
      broker_institutions: accountsWithVoo.broker_institutions.map((inst) => ({
        ...inst,
        accounts: inst.accounts.map((acct) => ({
          ...acct,
          holdings: acct.holdings.map((h) =>
            h.ticker === 'VOO' ? { ...h, asset_category: 'US Equity', category_locked: true } : h,
          ),
        })),
      })),
    };
    const rebalAfterEdit: RebalancingPlan = {
      ...SAMPLE_REBAL,
      available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
      categories: [
        {
          ...SAMPLE_REBAL.categories[0],
          category: 'US Equity',
          holdings_count: 1,
          holdings: [
            {
              ticker: 'VOO',
              normalized_ticker: 'VOO',
              name: 'Vanguard S&P 500 ETF',
              value_usd: 60000,
              weight_pct: 60,
              account_count: 1,
              category_locked: true,
            },
          ],
        },
        SAMPLE_REBAL.categories[1],
      ],
    };
    const rebalAfterTargetSave: RebalancingPlan = {
      ...rebalAfterEdit,
      categories: rebalAfterEdit.categories.map((c) =>
        c.category === 'US Equity' ? { ...c, target_pct: 60 } : { ...c, target_pct: 40 },
      ),
    };

    let currentAccounts = accountsWithVoo;
    let currentRebal = SAMPLE_REBAL;
    let currentMappings = [
      { normalized_ticker: 'LIVE_ONLY', category: 'Private Bucket', source: 'user', updated_at: '2026-12-06T09:00:00Z' },
    ];
    let currentMode: 'live' | 'demo' = 'live';

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_set_ticker_category') {
        const flt = (args.allocation_filters ?? {}) as Record<string, unknown>;
        currentAccounts = accountsAfterEdit;
        currentRebal = {
          ...rebalAfterEdit,
          contribution_usd:
            typeof flt.contribution_usd === 'number' ? flt.contribution_usd : rebalAfterEdit.contribution_usd,
          mode:
            flt.mode === 'cash_only' || flt.mode === 'tax_advantaged_first' || flt.mode === 'full_tax_aware'
              ? flt.mode
              : rebalAfterEdit.mode,
        };
        currentMappings = [
          ...currentMappings,
          { normalized_ticker: 'VOO', category: 'US Equity', source: 'user', updated_at: '2026-12-06T10:00:00Z' },
        ];
        return {
          status: 'ok',
          mapping: { normalized_ticker: 'VOO', category: 'US Equity', source: 'user', holdings_updated: 1 },
          accounts_overview: currentAccounts,
          rebalancing: currentRebal,
          ticker_categories: currentMappings,
          available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
        };
      }
      if (name === 'app_save_profile_settings') {
        currentRebal = rebalAfterTargetSave;
        return {
          status: 'saved',
          section: 'allocation_targets',
          rebalancing: currentRebal,
          ticker_categories: currentMappings,
          available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
        };
      }
      if (name === 'load_demo_data') {
        currentMode = 'demo';
        currentMappings = [];
        currentAccounts = SAMPLE_ACCOUNTS;
        currentRebal = { ...SAMPLE_REBAL, contribution_usd: 0, mode: 'cash_only' };
        return { status: 'seeded', data_mode: 'demo' };
      }
      if (name === 'app_get_dashboard_state') {
        const tab = String(args.tab ?? 'accounts');
        const base: Record<string, unknown> = {
          tab,
          currency: 'USD',
          data_mode: currentMode,
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          ticker_categories: currentMappings,
          available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
        };
        if (tab === 'accounts') base.accounts_overview = currentAccounts;
        if (tab === 'allocation') {
          const flt = (args.filters ?? {}) as Record<string, unknown>;
          base.rebalancing = {
            ...currentRebal,
            contribution_usd:
              typeof flt.contribution_usd === 'number' ? flt.contribution_usd : currentRebal.contribution_usd,
            mode:
              flt.mode === 'cash_only' || flt.mode === 'tax_advantaged_first' || flt.mode === 'full_tax_aware'
                ? flt.mode
                : currentRebal.mode,
          };
        }
        if (tab === 'connections') base.connections = { ...SAMPLE_CONNECTIONS, data_mode: currentMode };
        return base;
      }
      return {};
    });

    const bridge = makeBridge({ callServerTool });
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'accounts',
          currency: 'USD',
          data_mode: 'live',
          accounts_overview: accountsWithVoo,
          rebalancing: SAMPLE_REBAL,
          ticker_categories: currentMappings,
          available_categories: ['S&P 500', 'US Equity', 'International Equity', 'Tech'],
        }}
      />,
    );

    // 1. Change VOO category inline on Accounts tab -> calls app_set_ticker_category & updates both Accounts + Allocation
    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: 'US Equity' } });
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_set_ticker_category', {
        ticker: 'VOO',
        category: 'US Equity',
        currency: 'USD',
        allocation_filters: { contribution_usd: 10000, mode: 'cash_only' },
      });
      expect(screen.getByLabelText('Category sync-locked for VOO')).toBeInTheDocument();
    });

    // 2. Switch to Allocation -> sees US Equity category with expandable VOO holding, then saves updated targets
    fireEvent.click(screen.getByRole('tab', { name: 'Allocation' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /US Equity.*\(1\)/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Edit Targets/i }));
    const editor = screen.getByRole('region', { name: 'Edit Target Allocations' });
    fireEvent.change(within(editor).getByLabelText('Target percent row 1'), { target: { value: '60' } });
    fireEvent.change(within(editor).getByLabelText('Target percent row 2'), { target: { value: '40' } });
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_save_profile_settings', {
        section: 'allocation_targets',
        payload: {
          targets: [
            {
              category: 'US Equity',
              target_pct: 60,
              drift_band_abs_pct: 2,
              drift_band_rel_pct: 20,
              preferred_ticker: 'VOO',
            },
            {
              category: 'International Equity',
              target_pct: 40,
              drift_band_abs_pct: 2,
              drift_band_rel_pct: 20,
              preferred_ticker: 'VEA',
            },
          ],
          allocation_filters: { contribution_usd: 10000, mode: 'cash_only' },
        },
      });
      expect(screen.queryByRole('region', { name: 'Edit Target Allocations' })).not.toBeInTheDocument();
    });

    // 3. Switching Live -> Demo clears live ticker_categories AND resets allocationFilters so live filters/overrides never leak in Demo Mode
    fireEvent.change(screen.getByLabelText(/Cash Contribution/i), { target: { value: '15000' } });
    fireEvent.change(screen.getByLabelText(/Mode:/i), { target: { value: 'full_tax_aware' } });
    fireEvent.click(screen.getByRole('button', { name: 'Recalculate Plan' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_get_dashboard_state', {
        tab: 'allocation',
        currency: 'USD',
        filters: { contribution_usd: 15000, mode: 'full_tax_aware' },
      });
    });

    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Load Isolated Demo Data/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('tab', { name: 'Accounts' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Manage Categories/i })).toBeInTheDocument();
    });

    // Category mutation in Demo mode must use reset allocation_filters { contribution_usd: 0, mode: 'cash_only' } (NOT leaked 15000/full_tax_aware)
    callServerTool.mockClear();
    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: 'Tech' } });
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_set_ticker_category', {
        ticker: 'VOO',
        category: 'Tech',
        currency: 'USD',
        allocation_filters: { contribution_usd: 0, mode: 'cash_only' },
      });
    });

    fireEvent.click(screen.getByRole('button', { name: /Manage Categories/i }));
    expect(screen.queryByText('LIVE_ONLY')).not.toBeInTheDocument();

    // Switching to Allocation in Demo mode also requests { contribution_usd: 0, mode: 'cash_only' }
    fireEvent.click(screen.getByRole('tab', { name: 'Allocation' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_get_dashboard_state', {
        tab: 'allocation',
        currency: 'USD',
        filters: { contribution_usd: 0, mode: 'cash_only' },
      });
    });
  });

  it('wires app_import_ticker_categories and app_reclassify_holdings and guards mid-flight currency toggles against stale category mutation responses', async () => {
    const deferredSet: { resolve?: (v: Record<string, unknown>) => void } = {};
    let holdSet = false;
    const eurAccounts: AccountsOverviewReport = {
      ...SAMPLE_ACCOUNTS,
      display_currency: 'EUR',
      available_categories: ['S&P 500', 'US Equity', 'Tech'],
    };
    const usdStaleAccounts: AccountsOverviewReport = {
      ...SAMPLE_ACCOUNTS,
      display_currency: 'USD',
      broker_institutions: SAMPLE_ACCOUNTS.broker_institutions.map((inst) => ({
        ...inst,
        accounts: inst.accounts.map((a) => ({ ...a, effective_name: 'Stale USD Account Name' })),
      })),
    };

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_import_ticker_categories') {
        return {
          status: 'ok',
          imported_count: 2,
          holdings_updated: 1,
          skipped_rows: 0,
          warnings: [],
          reclassified_count: 1,
          accounts_overview: SAMPLE_ACCOUNTS,
          rebalancing: SAMPLE_REBAL,
          ticker_categories: [
            { normalized_ticker: 'QQQ', category: 'Tech', source: 'csv_import', updated_at: '2026-12-06T12:00:00Z' },
          ],
          available_categories: ['S&P 500', 'Tech', 'International Equity'],
        };
      }
      if (name === 'app_reclassify_holdings') {
        return {
          status: 'ok',
          updated_count: 3,
          unchanged_count: 1,
          locked_count: 1,
          changes: [],
          accounts_overview: SAMPLE_ACCOUNTS,
          rebalancing: SAMPLE_REBAL,
          ticker_categories: [
            { normalized_ticker: 'QQQ', category: 'Tech', source: 'csv_import', updated_at: '2026-12-06T12:00:00Z' },
          ],
          available_categories: ['S&P 500', 'Tech', 'International Equity'],
        };
      }
      if (name === 'app_set_ticker_category') {
        if (holdSet) {
          return new Promise<Record<string, unknown>>((resolve) => {
            deferredSet.resolve = resolve;
          });
        }
        return {
          status: 'ok',
          mapping: { normalized_ticker: 'VOO', category: 'Tech', holdings_updated: 1 },
          accounts_overview: usdStaleAccounts,
          rebalancing: SAMPLE_REBAL,
          ticker_categories: [],
          available_categories: ['S&P 500', 'Tech'],
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'accounts') {
        return {
          tab: 'accounts',
          currency: String(args.currency ?? 'USD'),
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          accounts_overview: args.currency === 'EUR' ? eurAccounts : SAMPLE_ACCOUNTS,
          ticker_categories: [],
          available_categories: ['S&P 500', 'Tech'],
        };
      }
      return {};
    });

    const bridge = makeBridge({ callServerTool });
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'accounts',
          currency: 'USD',
          data_mode: 'demo',
          accounts_overview: SAMPLE_ACCOUNTS,
          rebalancing: SAMPLE_REBAL,
        }}
      />,
    );

    // 1. app_import_ticker_categories via Manage Categories paste flow
    fireEvent.click(screen.getByRole('button', { name: /Manage Categories/i }));
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    fireEvent.change(within(mgr).getByLabelText('Paste ticker category mappings'), {
      target: { value: 'QQQ\tUSD\tTech' },
    });
    fireEvent.click(within(mgr).getByLabelText(/Also auto-categorize remaining unlocked holdings/i));
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_import_ticker_categories', {
        raw_text: 'QQQ\tUSD\tTech',
        apply_auto_reclassify: true,
        currency: 'USD',
        allocation_filters: { contribution_usd: 10000, mode: 'cash_only' },
      });
      expect(within(mgr).getByRole('table', { name: 'Saved ticker category overrides' })).toHaveTextContent('QQQ');
    });

    // 2. app_reclassify_holdings via toolbar Auto-Categorize
    fireEvent.click(within(mgr).getByRole('button', { name: 'Close ticker category manager' }));
    fireEvent.click(screen.getByRole('button', { name: /^Auto-Categorize$/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_reclassify_holdings', {
        currency: 'USD',
        allocation_filters: { contribution_usd: 10000, mode: 'cash_only' },
      });
    });

    // 3. Mid-flight currency toggle (USD -> EUR) while app_set_ticker_category is pending:
    //    resolving the stale USD mutation MUST NOT overwrite EUR accounts with Stale USD Account Name,
    //    and triggers a fresh EUR accounts refetch!
    holdSet = true;
    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: 'Tech' } });
    fireEvent.click(screen.getByRole('button', { name: 'EUR (€)' }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'EUR (€)' })).toHaveAttribute('aria-pressed', 'true');
    });

    const eurFetchesBeforeResolve = callServerTool.mock.calls.filter(
      ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'accounts' && a?.currency === 'EUR',
    ).length;

    await act(async () => {
      deferredSet.resolve?.({
        status: 'ok',
        mapping: { normalized_ticker: 'VOO', category: 'Tech', holdings_updated: 1 },
        accounts_overview: usdStaleAccounts,
        rebalancing: SAMPLE_REBAL,
        ticker_categories: [],
        available_categories: ['S&P 500', 'Tech'],
      });
      await Promise.resolve();
    });

    await waitFor(() => {
      const eurFetchesAfter = callServerTool.mock.calls.filter(
        ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'accounts' && a?.currency === 'EUR',
      ).length;
      expect(eurFetchesAfter).toBeGreaterThan(eurFetchesBeforeResolve);
    });
    expect(screen.queryByText('Stale USD Account Name')).not.toBeInTheDocument();
  });

  it('configures Enable Banking Transaction History Lookback (up to 730 days) on create and edit', async () => {
    const ebConnections: ConnectionsPayload = {
      ...SAMPLE_CONNECTIONS,
      institutions: [
        {
          id: 'demo_es_bank',
          name: 'Demo ES Bank',
          connector_type: 'enable_banking',
          country_group: 'ES',
          require_vpn_match: true,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: { aspsp_name: 'DemoBank', aspsp_country: 'ES', tx_lookback_days: 120 },
          accounts_count: 1,
          is_fresh_24h: false,
          has_credentials: true,
        },
      ],
    };

    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_add_institution') return { status: 'saved', institution_id: 'demo_es_bank' };
      return { connections: ebConnections };
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: ebConnections }}
      />,
    );

    // 1. Edit existing institution with custom tx_lookback_days=120 -> change to 730 (2 years)
    fireEvent.click(screen.getByRole('button', { name: /Edit Demo ES Bank/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    const lookbackSelect = within(editForm).getByLabelText(/Transaction History Lookback/i) as HTMLSelectElement;
    expect(lookbackSelect.value).toBe('120');

    fireEvent.change(lookbackSelect, { target: { value: '730' } });
    fireEvent.click(within(editForm).getByRole('button', { name: /Save Changes/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'update',
          id: 'demo_es_bank',
          config: { tx_lookback_days: 730 },
        }),
      });
    });

    // 2. Edit again and reset lookback back to Default (90 days) -> sends tx_lookback_days: null
    callServerTool.mockClear();
    fireEvent.click(screen.getByRole('button', { name: /Edit Demo ES Bank/i }));
    const editForm2 = screen.getByRole('form', { name: /Edit Institution/i });
    fireEvent.change(within(editForm2).getByLabelText(/Transaction History Lookback/i), {
      target: { value: '' },
    });
    fireEvent.click(within(editForm2).getByRole('button', { name: /Save Changes/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'update',
          id: 'demo_es_bank',
          config: { tx_lookback_days: null },
        }),
      });
    });

    // 3. Create new Enable Banking institution with 730-day lookback
    callServerTool.mockClear();
    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'enable_banking' } });
    fireEvent.change(within(addForm).getByLabelText(/^Institution Slug$/i), { target: { value: 'new_es_bank' } });
    fireEvent.change(within(addForm).getByLabelText(/Institution Display Name/i), { target: { value: 'New ES Bank' } });
    fireEvent.change(within(addForm).getByLabelText(/Transaction History Lookback/i), { target: { value: '730' } });
    fireEvent.click(within(addForm).getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'create',
          id: 'new_es_bank',
          config: { tx_lookback_days: 730 },
        }),
      });
    });
  });

  it('renders header version chip from bundled version and respects server plugin_version override', () => {
    const { rerender } = render(
      <App
        testBridge={{
          canMessage: true,
          canUpdateContext: true,
          canOpenLinks: true,
          callServerTool: vi.fn(async () => ({})),
          sendMessage: vi.fn(async () => {}),
          updateModelContext: vi.fn(async () => {}),
          openLink: vi.fn(async () => {}),
        }}
        initialState={{
          active_tab: 'overview',
          net_worth: SAMPLE_NW,
        }}
      />,
    );

    const badge = screen.getByTestId('header-version-badge');
    expect(badge).toHaveTextContent(/^v\d+\.\d+\.\d+$/);
    expect(badge).toHaveAttribute('title', `Financial Planner ${badge.textContent}`);
    expect(screen.queryByTestId('header-update-badge')).not.toBeInTheDocument();

    rerender(
      <App
        key="server-ver"
        testBridge={{
          canMessage: true,
          canUpdateContext: true,
          canOpenLinks: true,
          callServerTool: vi.fn(async () => ({})),
          sendMessage: vi.fn(async () => {}),
          updateModelContext: vi.fn(async () => {}),
          openLink: vi.fn(async () => {}),
        }}
        initialState={{
          active_tab: 'overview',
          plugin_version: 'v2.3.4',
          net_worth: SAMPLE_NW,
        }}
      />,
    );

    const serverBadge = screen.getByTestId('header-version-badge');
    expect(serverBadge).toHaveTextContent('v2.3.4');
    expect(serverBadge).toHaveAttribute('title', 'Financial Planner v2.3.4');
  });

  it('renders dynamic header currency toggle pills from profile base_currency and secondary_currency (GBP/JPY)', async () => {
    const callServerTool = vi.fn().mockImplementation(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state') {
        const ccy = (args.currency as string) || 'GBP';
        return {
          structuredContent: {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            active_tab: 'overview',
            display_currency: ccy,
            data_mode: 'demo',
            profile: {
              base_currency: 'GBP',
              secondary_currency: 'JPY',
              tax_residency_pack: 'US_ES',
              ip_preflight_enabled: true,
              default_sync_cadence_hours: 24,
              country_groups: { GLOBAL: { label: 'Global', expected_ip_countries: [] } },
              swap_pairs: {},
              planning_assumptions: {
                birth_date: null,
                current_age: 40,
                retirement_age: 55,
                life_expectancy: 92,
                annual_spend: 90000,
                annual_spend_currency: 'GBP',
                expected_equity_return_real: 0.055,
                expected_bond_return_real: 0.018,
                equity_volatility: 0.16,
                bond_volatility: 0.06,
                inflation_rate: 0.025,
                withdrawal_strategy: 'guardrails',
                social_security_age: 67,
                social_security_annual_usd: 28000,
                eu_pension_age: 65,
                eu_pension_annual_eur: 14000,
              },
            },
            net_worth: {
              ...SAMPLE_NW,
              display_currency: ccy,
              fx_rates_usd: { USD: 1, EUR: 1.1, GBP: 1.28, CHF: 1.13, JPY: 1 / 150 },
            },
          },
        };
      }
      return { structuredContent: {} };
    });

    const bridge = makeBridge({ callServerTool });
    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'overview',
          currency: 'GBP',
          profile: {
            base_currency: 'GBP',
            secondary_currency: 'JPY',
            tax_residency_pack: 'US_ES',
            ip_preflight_enabled: true,
            default_sync_cadence_hours: 24,
            country_groups: { GLOBAL: { label: 'Global', expected_ip_countries: [] } },
            swap_pairs: {},
            planning_assumptions: {
              birth_date: null,
              current_age: 40,
              retirement_age: 55,
              life_expectancy: 92,
              annual_spend: 90000,
              annual_spend_currency: 'GBP',
              expected_equity_return_real: 0.055,
              expected_bond_return_real: 0.018,
              equity_volatility: 0.16,
              bond_volatility: 0.06,
              inflation_rate: 0.025,
              withdrawal_strategy: 'guardrails',
              social_security_age: 67,
              social_security_annual_usd: 28000,
              eu_pension_age: 65,
              eu_pension_annual_eur: 14000,
            },
          },
          net_worth: {
            ...SAMPLE_NW,
            display_currency: 'GBP',
            fx_rates_usd: { USD: 1, EUR: 1.1, GBP: 1.28, CHF: 1.13, JPY: 1 / 150 },
          },
        }}
      />,
    );

    const gbpBtn = screen.getByRole('button', { name: 'GBP (£)' });
    const jpyBtn = screen.getByRole('button', { name: 'JPY (¥)' });
    expect(gbpBtn).toHaveAttribute('aria-pressed', 'true');
    expect(jpyBtn).toHaveAttribute('aria-pressed', 'false');
    expect(screen.queryByRole('button', { name: 'USD ($)' })).not.toBeInTheDocument();

    fireEvent.click(jpyBtn);
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({ currency: 'JPY' }),
      );
    });
  });

  it('does not commit planningFilters or falsely mark SWR tier Applied when Planning recalculation fails in App', async () => {
    const baseBridge = makeBridge();
    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state' && args.tab === 'planning') {
        throw new Error('Drawdown RPC failed');
      }
      return baseBridge.callServerTool(name, args);
    });

    const drawdownWithSwr = {
      inputs: {
        fx_usd_per_eur: 1.14,
        retirement_age: 55,
        life_expectancy: 92,
        annual_spend: 75000,
        annual_spend_currency: 'USD',
        strategy: 'guardrails',
        runs: 2000,
        fx_stress_pct: 0,
      },
      summary: {
        success_probability_pct: 91.5,
        median_ending_balance_usd: 2100000,
        p10_ending_balance_usd: 450000,
        p90_ending_balance_usd: 4800000,
        starting_portfolio_at_retirement_usd: 1850000,
        initial_withdrawal_rate_pct: 3.6,
        fx_usd_per_eur_stressed: 1.14,
        mortgage_payoff_events: [],
      },
      safe_withdrawal_guide: {
        mode: 'target_success' as const,
        spend_currency: 'USD' as const,
        tiers: [
          {
            label: 'Conservative',
            target_success_pct: 95,
            achievable: true,
            safe_annual_spend_usd: 72000,
            safe_annual_spend_in_spend_ccy: 72000,
            safe_initial_withdrawal_usd: 62000,
            safe_initial_withdrawal_rate_pct: 3.35,
            achieved_success_pct: 95.1,
          },
          {
            label: 'Balanced',
            target_success_pct: 90,
            achievable: true,
            safe_annual_spend_usd: 84000,
            safe_annual_spend_in_spend_ccy: 84000,
            safe_initial_withdrawal_usd: 74000,
            safe_initial_withdrawal_rate_pct: 4.0,
            achieved_success_pct: 90.2,
          },
          {
            label: 'Flexible',
            target_success_pct: 85,
            achievable: true,
            safe_annual_spend_usd: 94000,
            safe_annual_spend_in_spend_ccy: 94000,
            safe_initial_withdrawal_usd: 84000,
            safe_initial_withdrawal_rate_pct: 4.54,
            achieved_success_pct: 85.0,
          },
        ],
      },
      trajectories: [
        { year: 2037, age: 55, p10_usd: 1500000, p25_usd: 1700000, p50_usd: 1850000, p75_usd: 2000000, p90_usd: 2200000 },
        { year: 2074, age: 92, p10_usd: 450000, p25_usd: 1200000, p50_usd: 2100000, p75_usd: 3500000, p90_usd: 4800000 },
      ],
      cashflow_bridge: [
        {
          year: 2037,
          age: 55,
          total_spend_usd: 75000,
          rental_net_usd: 10000,
          pensions_usd: 0,
          rmd_usd: 0,
          portfolio_withdrawal_usd: 65000,
          mortgage_payoff_note: null,
        },
      ],
      historical_stress: [],
      warnings: [],
      advisory_disclaimer: 'Planning estimate only.',
    };

    render(
      <App
        testBridge={{ ...baseBridge, callServerTool }}
        initialState={{
          active_tab: 'planning',
          currency: 'USD',
          data_mode: 'demo',
          net_worth: SAMPLE_NW,
          accumulation: {
            inputs: { monthly_surplus_usd: 3500, horizon_years: 10, extra_mortgage_usd: 0 },
            summary: {
              current_investable_usd: 750000,
              monthly_surplus_usd: 3500,
              annual_spend_usd: 75000,
              rental_offset_annual_usd: 10000,
              fi_target_usd: 1625000,
              coast_fi_target_usd: 700000,
              years_to_fi: 9.0,
              fi_age: 53,
              emergency_fund_target_usd: 37500,
              emergency_fund_current_usd: 50000,
              emergency_fund_gap_usd: 0,
            },
            waterfall: [],
            mortgage_vs_invest: {
              target_mortgage_id: null,
              property_name: null,
              mortgage_apr_pct: null,
              extra_monthly_usd: 0,
              interest_saved_usd: 0,
              months_shaved: 0,
              projected_invest_value_usd: 0,
              net_invest_advantage_usd: 0,
              recommendation: '',
            },
            diversification_schedule: [],
            trajectory: [],
            warnings: [],
            advisory_disclaimer: 'Estimate only.',
          },
          drawdown: drawdownWithSwr,
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    const apply90 = screen.getByRole('button', {
      name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i,
    });
    fireEvent.click(apply90);

    await waitFor(() => {
      expect(screen.getAllByRole('alert').some((el) => /Drawdown RPC failed/i.test(el.textContent || ''))).toBe(true);
    });
    // Button must NOT falsely flip to "Applied" on failed RPC, and Annual Spend rolls back to 75000
    expect(
      screen.queryByRole('button', { name: /^Applied — Balanced 90% safe annual spend$/i }),
    ).not.toBeInTheDocument();
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(75000);

    // Clicking the Retry loading Planning banner button re-dispatches the target 84000 via onRetry and commits Applied
    const appliedDrawdown = {
      ...drawdownWithSwr,
      inputs: { ...drawdownWithSwr.inputs, annual_spend: 84000 },
    };
    callServerTool.mockImplementationOnce(async () => ({
      data_mode: 'demo',
      server_api_version: EXPECTED_SERVER_API_VERSION,
      server_app_tools: [...REQUIRED_APP_TOOLS],
      accumulation: {
        inputs: { monthly_surplus_usd: 3500, horizon_years: 10, extra_mortgage_usd: 0 },
        summary: {
          current_investable_usd: 750000,
          monthly_surplus_usd: 3500,
          annual_spend_usd: 84000,
          rental_offset_annual_usd: 10000,
          fi_target_usd: 1850000,
          coast_fi_target_usd: 700000,
          years_to_fi: 9.5,
          fi_age: 53,
          emergency_fund_target_usd: 42000,
          emergency_fund_current_usd: 50000,
          emergency_fund_gap_usd: 0,
        },
        waterfall: [],
        mortgage_vs_invest: {
          target_mortgage_id: null,
          property_name: null,
          mortgage_apr_pct: null,
          extra_monthly_usd: 0,
          interest_saved_usd: 0,
          months_shaved: 0,
          projected_invest_value_usd: 0,
          net_invest_advantage_usd: 0,
          recommendation: '',
        },
        diversification_schedule: [],
        trajectory: [],
        warnings: [],
        advisory_disclaimer: 'Estimate only.',
      },
      drawdown: appliedDrawdown,
    }));

    fireEvent.click(screen.getByRole('button', { name: /Retry loading Planning/i }));
    await waitFor(() => {
      expect(
        screen.getByRole('button', { name: /^Applied — Balanced 90% safe annual spend$/i }),
      ).toBeInTheDocument();
    });
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(84000);
    // Both App banner AND PlanningTab inline actionError clear after retry succeeds
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('drops superseded Planning Apply when currency toggle arrives first and isolates PlanningTab state across data-mode switches', async () => {
    const baseBridge = makeBridge();
    let resolveSlowApply!: (val: Record<string, unknown>) => void;
    let planningCallCount = 0;

    const makePlanningPayload = (spend: number, ccy: 'USD' | 'EUR' = 'USD', mode: 'demo' | 'live' = 'demo') => ({
      data_mode: mode,
      server_api_version: EXPECTED_SERVER_API_VERSION,
      server_app_tools: [...REQUIRED_APP_TOOLS],
      profile: {
        base_currency: 'USD',
        secondary_currency: 'EUR',
        tax_residency_pack: 'US_ES',
        ip_preflight_enabled: true,
        default_sync_cadence_hours: 24,
        country_groups: { GLOBAL: { label: 'Global', expected_ip_countries: [] } },
        swap_pairs: {},
        planning_assumptions: {
          birth_date: null,
          current_age: 42,
          retirement_age: 55,
          life_expectancy: 92,
          annual_spend: spend,
          annual_spend_currency: 'USD',
          expected_equity_return_real: 0.055,
          expected_bond_return_real: 0.018,
          equity_volatility: 0.16,
          bond_volatility: 0.06,
          inflation_rate: 0.025,
          withdrawal_strategy: 'guardrails',
          social_security_age: 67,
          social_security_annual_usd: 28000,
          eu_pension_age: 65,
          eu_pension_annual_eur: 14000,
        },
      },
      accumulation: {
        inputs: { monthly_surplus_usd: 3500, horizon_years: 10, extra_mortgage_usd: 0 },
        summary: {
          current_investable_usd: 750000,
          monthly_surplus_usd: 3500,
          annual_spend_usd: spend,
          rental_offset_annual_usd: 10000,
          fi_target_usd: 1625000,
          coast_fi_target_usd: 700000,
          years_to_fi: 9.0,
          fi_age: 53,
          emergency_fund_target_usd: 37500,
          emergency_fund_current_usd: 50000,
          emergency_fund_gap_usd: 0,
        },
        waterfall: [],
        mortgage_vs_invest: {
          target_mortgage_id: null,
          property_name: null,
          mortgage_apr_pct: null,
          extra_monthly_usd: 0,
          interest_saved_usd: 0,
          months_shaved: 0,
          projected_invest_value_usd: 0,
          net_invest_advantage_usd: 0,
          recommendation: '',
        },
        diversification_schedule: [],
        trajectory: [],
        warnings: [],
        advisory_disclaimer: 'Estimate only.',
      },
      drawdown: {
        inputs: {
          fx_usd_per_eur: 1.14,
          retirement_age: 55,
          life_expectancy: 92,
          annual_spend: spend,
          annual_spend_currency: 'USD',
          strategy: 'guardrails',
          runs: 2000,
          fx_stress_pct: 0,
        },
        summary: {
          success_probability_pct: 91.5,
          median_ending_balance_usd: 2100000,
          p10_ending_balance_usd: 450000,
          p90_ending_balance_usd: 4800000,
          starting_portfolio_at_retirement_usd: 1850000,
          initial_withdrawal_rate_pct: 3.6,
          fx_usd_per_eur_stressed: 1.14,
          mortgage_payoff_events: [],
        },
        safe_withdrawal_guide: {
          mode: 'target_success' as const,
          spend_currency: 'USD' as const,
          tiers: [
            {
              label: 'Conservative',
              target_success_pct: 95,
              achievable: true,
              safe_annual_spend_usd: 72000,
              safe_annual_spend_in_spend_ccy: 72000,
              safe_initial_withdrawal_usd: 62000,
              safe_initial_withdrawal_rate_pct: 3.35,
              achieved_success_pct: 95.1,
            },
            {
              label: 'Balanced',
              target_success_pct: 90,
              achievable: true,
              safe_annual_spend_usd: 84000,
              safe_annual_spend_in_spend_ccy: 84000,
              safe_initial_withdrawal_usd: 74000,
              safe_initial_withdrawal_rate_pct: 4.0,
              achieved_success_pct: 90.2,
            },
            {
              label: 'Flexible',
              target_success_pct: 85,
              achievable: true,
              safe_annual_spend_usd: 94000,
              safe_annual_spend_in_spend_ccy: 94000,
              safe_initial_withdrawal_usd: 84000,
              safe_initial_withdrawal_rate_pct: 4.54,
              achieved_success_pct: 85.0,
            },
          ],
        },
        trajectories: [
          { year: 2037, age: 55, p10_usd: 1500000, p25_usd: 1700000, p50_usd: 1850000, p75_usd: 2000000, p90_usd: 2200000 },
          { year: 2074, age: 92, p10_usd: 450000, p25_usd: 1200000, p50_usd: 2100000, p75_usd: 3500000, p90_usd: 4800000 },
        ],
        cashflow_bridge: [],
        historical_stress: [],
        warnings: [],
        advisory_disclaimer: 'Planning estimate only.',
      },
      net_worth: { ...SAMPLE_NW, display_currency: ccy },
    });

    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state' && args.tab === 'planning') {
        planningCallCount += 1;
        if (planningCallCount === 1) {
          return new Promise<Record<string, unknown>>((resolve) => {
            resolveSlowApply = resolve;
          });
        }
        return makePlanningPayload(75000, args.currency === 'EUR' ? 'EUR' : 'USD');
      }
      return baseBridge.callServerTool(name, args);
    });

    const initialPayload = makePlanningPayload(75000);
    render(
      <App
        testBridge={{ ...baseBridge, callServerTool }}
        initialState={{
          active_tab: 'planning',
          currency: 'USD',
          data_mode: 'demo',
          net_worth: SAMPLE_NW,
          accumulation: initialPayload.accumulation,
          drawdown: initialPayload.drawdown,
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    fireEvent.click(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    );

    // Supersede the in-flight Apply with a currency toggle USD -> EUR
    fireEvent.click(screen.getByRole('button', { name: /EUR \(€\)/i }));
    await waitFor(() => {
      expect(planningCallCount).toBe(2);
    });

    // Late resolution of the superseded Apply must NOT commit 84000 or flip button to Applied
    await act(async () => {
      resolveSlowApply(makePlanningPayload(84000, 'USD'));
      await Promise.resolve();
    });

    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(75000);
    expect(
      screen.queryByRole('button', { name: /^Applied — Balanced 90% safe annual spend$/i }),
    ).not.toBeInTheDocument();

    // Switching data mode (demo -> live via ConnectionsTab) remounts PlanningTab via key={dataMode},
    // resets planningUserEditedRef, and hydrates the live mode's planning inputs cleanly
    let resolveLivePlanning!: (val: Record<string, unknown>) => void;
    callServerTool.mockImplementation(async (name: string, args: Record<string, unknown>) => {
      if (name === 'switch_data_mode') {
        return { data_mode: 'live' };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'connections') {
        return {
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: {
            data_mode: 'demo',
            imports_dir: '/tmp/imports',
            ip_preflight_enabled: false,
            country_groups: { GLOBAL: { label: 'Global', expected_ip_countries: [] } },
            institutions: [],
            institutions_by_country: {},
            gdrive_folders: [],
            gdrive_standalone_oauth_configured: false,
            recent_documents: [],
          },
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'planning') {
        return new Promise<Record<string, unknown>>((resolve) => {
          resolveLivePlanning = resolve;
        });
      }
      return baseBridge.callServerTool(name, args);
    });

    // Leave an unsaved edit in Demo PlanningTab, then switch to Live in ConnectionsTab and return to Planning
    fireEvent.change(screen.getByLabelText(/^Annual Spend:/i), { target: { value: '99999' } });
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Switch to Live Ledger/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('switch_data_mode', { mode: 'live' });
    });

    fireEvent.click(screen.getByRole('tab', { name: /Planning/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({ tab: 'planning', filters: {} }),
      );
    });
    await act(async () => {
      resolveLivePlanning(makePlanningPayload(62000, 'EUR', 'live'));
      await Promise.resolve();
    });
    // key={dataMode} remounted PlanningTab so activeMode reset to Accumulation and live spend hydrated to 62000
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Working Years Accumulation/i })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
    });
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(62000);

    // Saving Planning Assumptions via SettingsDialog bumps planningFilterSeqRef so a slow in-flight Apply
    // cannot overwrite the saved filters even if it settles after Settings save completes
    let resolveBlockedApply!: (val: Record<string, unknown>) => void;
    let savedSettings = false;
    callServerTool.mockImplementation(async (name: string, args: Record<string, unknown>) => {
      if (name === 'app_save_profile_settings') {
        savedSettings = true;
        return {
          status: 'saved',
          section: 'planning_assumptions',
          profile: {
            base_currency: 'USD',
            secondary_currency: 'EUR',
            tax_residency_pack: 'US_ES',
            ip_preflight_enabled: true,
            default_sync_cadence_hours: 24,
            country_groups: { GLOBAL: { label: 'Global', expected_ip_countries: [] } },
            swap_pairs: {},
            planning_assumptions: {
              birth_date: null,
              current_age: 42,
              retirement_age: 58,
              life_expectancy: 92,
              annual_spend: 105000,
              annual_spend_currency: 'USD',
              expected_equity_return_real: 0.055,
              expected_bond_return_real: 0.018,
              equity_volatility: 0.16,
              bond_volatility: 0.06,
              inflation_rate: 0.025,
              withdrawal_strategy: 'guardrails',
              social_security_age: 67,
              social_security_annual_usd: 28000,
              eu_pension_age: 65,
              eu_pension_annual_eur: 14000,
            },
          },
        };
      }
      if (name === 'app_get_dashboard_state' && args.tab === 'planning') {
        if (!savedSettings) {
          return new Promise<Record<string, unknown>>((resolve) => {
            resolveBlockedApply = resolve;
          });
        }
        return {
          ...makePlanningPayload(105000, 'USD', 'live'),
          drawdown: {
            ...makePlanningPayload(105000, 'USD', 'live').drawdown,
            inputs: {
              ...makePlanningPayload(105000, 'USD', 'live').drawdown.inputs,
              retirement_age: 58,
            },
          },
        };
      }
      return baseBridge.callServerTool(name, args);
    });

    fireEvent.click(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    );
    fireEvent.click(screen.getByTestId('planning-edit-assumptions-btn'));
    const saveSettingsBtn = await screen.findByRole('button', { name: /Save Planning Assumptions/i });
    fireEvent.click(saveSettingsBtn);
    await waitFor(() => {
      expect(savedSettings).toBe(true);
    });
    // Resolve the superseded Apply late -> must NOT clobber 105000 / retirement_age 58
    await act(async () => {
      resolveBlockedApply(makePlanningPayload(84000, 'USD', 'live'));
      await Promise.resolve();
    });
    fireEvent.click(screen.getByRole('button', { name: /Close settings/i }));
    // Saving Planning Assumptions from Drawdown must keep Retirement Drawdown active without snapping back to Accumulation
    expect(screen.getByRole('button', { name: /Retirement Drawdown/i })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(105000);
    expect(screen.getByLabelText(/Retirement Age:/i)).toHaveValue(58);
  });

  it('renders a subtle Live Ledger badge in Live Mode and switches to Demo Mode (Isolated) via PlanningTab Load Demo Dataset', async () => {
    let mode: 'live' | 'demo' = 'live';
    const emptyDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      summary: {
        ...SAMPLE_DRAWDOWN.summary,
        starting_portfolio_at_retirement_usd: 0,
        success_probability_pct: 0,
        median_ending_balance_usd: 0,
        p10_ending_balance_usd: 0,
        p90_ending_balance_usd: 0,
        initial_withdrawal_rate_pct: 0,
      },
      warnings: ['Starting investable portfolio is $0; sync broker accounts or load demo data to model drawdown.'],
    };
    const emptyAccumulation: AccumulationPlanReport = {
      ...SAMPLE_ACCUMULATION,
      summary: {
        ...SAMPLE_ACCUMULATION.summary,
        current_investable_usd: 0,
      },
    };
    let resolveLoadDemo: (() => void) | null = null;
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'load_demo_data') {
        await new Promise<void>((resolve) => {
          resolveLoadDemo = resolve;
        });
        mode = 'demo';
        return { status: 'ok', data_mode: 'demo' };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          data_mode: mode,
          currency: 'USD',
          connections: { ...SAMPLE_CONNECTIONS, institutions: [], gdrive_folders: [] },
          accumulation: mode === 'demo' ? SAMPLE_ACCUMULATION : emptyAccumulation,
          drawdown: mode === 'demo' ? SAMPLE_DRAWDOWN : emptyDrawdown,
        };
      }
      return {};
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'planning',
          data_mode: 'live',
          currency: 'USD',
          net_worth: EMPTY_NW,
          rebalancing: SAMPLE_REBAL,
          connections: { ...SAMPLE_CONNECTIONS, institutions: [], gdrive_folders: [] },
          accumulation: emptyAccumulation,
          drawdown: emptyDrawdown,
        }}
      />,
    );

    expect(screen.getByTestId('header-data-mode-badge')).toHaveTextContent('Live Ledger');

    // Open Connections navigates to Connections tab from empty-Live Planning Notes
    fireEvent.click(screen.getByTestId('planning-open-connections-btn'));
    await waitFor(() => {
      expect(screen.getByRole('tab', { name: /Connections/i })).toHaveAttribute('aria-selected', 'true');
    });

    // Return to Planning and dispatch two synchronous clicks inside a single act() while
    // load_demo_data is pending (before disabled={true} flushes) -> modeSwitchingRef deduplicates to 1 call
    fireEvent.click(screen.getByRole('tab', { name: /Planning/i }));
    const loadBtn = await screen.findByTestId('planning-load-demo-btn');
    act(() => {
      loadBtn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
      loadBtn.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
    });
    expect(callServerTool.mock.calls.filter(([n]) => n === 'load_demo_data')).toHaveLength(1);
    act(() => {
      resolveLoadDemo?.();
    });
    await waitFor(() => {
      expect(screen.getByTestId('header-data-mode-badge')).toHaveTextContent('Demo Mode (Isolated)');
    });
    expect(callServerTool.mock.calls.filter(([n]) => n === 'load_demo_data')).toHaveLength(1);
    expect(screen.queryByTestId('planning-load-demo-btn')).not.toBeInTheDocument();
  });

  it('clamps Analyst benchmarks hydrated from initialState and applyPayload to MAX_ANALYST_BENCHMARKS (12)', async () => {
    const thirteenBenchmarks = Array.from({ length: 13 }, (_, idx) => ({
      ...SAMPLE_ANALYST.benchmarks[0],
      symbol: idx === 0 ? '^GSPC' : `BM${idx}`,
      label: idx === 0 ? 'S&P 500' : `Bench ${idx}`,
    }));
    const callServerTool = vi.fn(async (name: string, _args?: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state') {
        return {
          tab: 'analyst',
          currency: 'USD',
          data_mode: 'live',
          analyst: { ...SAMPLE_ANALYST, benchmarks: thirteenBenchmarks },
        };
      }
      return {};
    });
    const bridge = makeBridge({ callServerTool });

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'analyst',
          data_mode: 'live',
          currency: 'USD',
          analyst: { ...SAMPLE_ANALYST, benchmarks: thirteenBenchmarks },
        }}
      />,
    );

    // First filter click from initialState (13 benchmarks) MUST send at most 12
    fireEvent.click(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => {
      const analystCalls = callServerTool.mock.calls.filter(
        ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'analyst',
      );
      expect(analystCalls.length).toBeGreaterThanOrEqual(1);
      const firstFilters = (analystCalls[0][1] as { filters?: { benchmarks?: string[] } }).filters;
      expect(firstFilters?.benchmarks).toHaveLength(12);
    });

    // Second click after applyPayload (also returning 13 benchmarks) MUST stay clamped at 12
    await waitFor(() => expect(screen.getByRole('button', { name: '1Y' })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: '1Y' }));
    await waitFor(() => {
      const analystCalls = callServerTool.mock.calls.filter(
        ([n, a]) => n === 'app_get_dashboard_state' && a?.tab === 'analyst',
      );
      expect(analystCalls.length).toBeGreaterThanOrEqual(2);
      const lastFilters = (analystCalls[analystCalls.length - 1][1] as { filters?: { benchmarks?: string[] } }).filters;
      expect(lastFilters?.benchmarks).toHaveLength(12);
    });
  });
});
