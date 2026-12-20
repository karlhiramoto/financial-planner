import type { CurrencyCode, FxRatesUsd, HostBridge } from '../../types';

export interface SpendingCategorySlice {
  category: string;
  total_usd: number;
  total_eur: number;
  total_display?: number;
  monthly_avg_usd: number;
  monthly_avg_eur?: number;
  monthly_avg_display?: number;
  share_pct: number;
  tx_count: number;
}

export interface SpendingCurrencySlice {
  currency: string;
  spend_local: number;
  spend_usd: number;
  share_pct: number;
}

export interface SpendingMonthlyPoint {
  month: string;
  spend_usd: number;
  income_usd: number;
  net_usd: number;
  spend_eur: number;
  income_eur: number;
  spend_display?: number;
  income_display?: number;
}

export interface RecurringChargeItem {
  merchant: string;
  category: string;
  cadence: 'monthly' | 'annual' | string;
  avg_amount_usd: number;
  annualized_usd: number;
  occurrences: number;
  last_date: string;
}

export interface SpendingTransactionItem {
  id: number | string;
  account_id: string;
  account_name: string;
  booking_date: string;
  merchant: string;
  description: string;
  category: string;
  category_locked?: boolean;
  can_categorize?: boolean;
  tx_type: string;
  amount_local: number;
  currency: string;
  amount_usd: number;
  amount_eur: number;
  amount_display?: number;
  is_internal_transfer: boolean;
  transfer_pair_tx_id?: number | null;
  is_recurring: boolean;
  property_id?: string | null;
  is_rental_excluded?: boolean;
}

export interface CategoryRuleItem {
  id: number | string;
  pattern: string;
  category: string;
  tx_type: string | null;
  property_id?: string | null;
  priority: number;
}

export interface UncategorizedSummary {
  total_usd: number;
  total_eur: number;
  total_display?: number;
  share_pct: number;
  tx_count: number;
  group_count: number;
  total_spend_tx_count: number;
  categorized_tx_count: number;
  categorized_pct: number;
}

export interface UncategorizedMerchantGroup {
  group_key: string;
  display_name: string;
  sample_merchant: string;
  sample_description: string;
  suggested_pattern: string;
  tx_count: number;
  tx_ids: number[];
  tx_ids_truncated?: boolean;
  total_usd: number;
  total_eur: number;
  total_display?: number;
  share_of_uncategorized_pct: number;
  latest_date: string;
  currencies: string[];
  accounts: string[];
  connections?: string[];
  sources?: string[];
}

export interface CategoryRulePreview {
  valid: boolean;
  error: string | null;
  pattern: string;
  match_count: number;
  uncategorized_match_count: number;
  already_categorized_match_count: number;
  locked_match_count: number;
  sample_matches: Array<{
    id: number;
    booking_date: string;
    account_name: string;
    merchant: string;
    description: string;
    category: string;
    tx_type: string;
    amount_local: number;
    currency: string;
  }>;
}

export interface SpendingAnalysisReport {
  start_date: string | null;
  end_date: string | null;
  months_covered: number;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  include_pending: boolean;
  active_category_filter?: string | null;
  summary: {
    total_spend_usd: number;
    total_spend_eur: number;
    total_spend_display?: number;
    total_income_usd: number;
    total_income_eur: number;
    total_income_display?: number;
    net_savings_usd: number;
    net_savings_eur?: number;
    net_savings_display?: number;
    monthly_burn_usd: number;
    monthly_burn_eur: number;
    monthly_burn_display?: number;
    monthly_income_usd: number;
    monthly_income_eur?: number;
    monthly_income_display?: number;
    savings_rate_pct: number | null;
    internal_transfers_excluded_count: number;
    internal_transfers_excluded_usd: number;
    rental_cashflow_excluded_count?: number;
    rental_expenses_excluded_usd?: number;
    rental_expenses_excluded_eur?: number;
    rental_expenses_excluded_display?: number;
    rental_income_excluded_usd?: number;
    rental_income_excluded_eur?: number;
    rental_income_excluded_display?: number;
    recurring_monthly_usd: number;
  };
  by_category: SpendingCategorySlice[];
  by_currency: SpendingCurrencySlice[];
  monthly_trend: SpendingMonthlyPoint[];
  recurring_charges: RecurringChargeItem[];
  uncategorized_summary?: UncategorizedSummary;
  uncategorized_groups?: UncategorizedMerchantGroup[];
  available_categories?: string[];
  available_properties?: Array<{ id: string; name: string; property_role: string }>;
  sold_properties?: Array<{ id: string; name: string; property_role: string }>;
  transactions: SpendingTransactionItem[];
  transactions_total_count: number;
  transactions_filtered_count?: number;
  category_rules: CategoryRuleItem[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface SpendingTabFilters {
  window: '30D' | '90D' | '6M' | '12M' | 'ALL';
  include_pending: boolean;
  category?: string;
}

export interface SpendingTabProps {
  spending: SpendingAnalysisReport | null;
  currency: CurrencyCode;
  secondaryCurrency?: CurrencyCode;
  filters: SpendingTabFilters;
  bridge: HostBridge;
  onChangeFilters: (next: SpendingTabFilters) => Promise<void>;
  onRefresh: () => Promise<void>;
}

export interface TriageDraft {
  category: string;
  customCategory: string;
  txType: string;
  propertyId: string;
}
