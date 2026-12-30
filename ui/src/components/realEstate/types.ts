import type { CurrencyCode, FxRatesUsd, HostBridge, NetWorthSummary } from '../../types';

export interface MortgageSummary {
  id: number | string;
  servicer: string | null;
  portal_id?: string | null;
  portal_name?: string | null;
  portal_url?: string | null;
  loan_suffix?: string | null;
  currency: string;
  principal_balance_local: number;
  principal_balance_usd: number;
  interest_rate_pct: number;
  monthly_pi_local: number;
  monthly_pi_usd: number;
  monthly_escrow_local?: number;
  monthly_escrow_usd?: number;
  escrow_balance_local?: number | null;
  escrow_balance_usd?: number | null;
  escrow_includes_tax?: boolean;
  escrow_includes_insurance?: boolean;
  maturity_date: string | null;
  origination_date?: string | null;
  original_principal?: number | null;
  balance_as_of?: string | null;
  projected_payoff_date: string | null;
  months_remaining: number | null;
  total_interest_remaining_usd: number | null;
  amortizing?: boolean;
}

export interface PropertyPortalItem {
  id: string;
  name: string;
  portal_kind: 'property_manager' | 'mortgage_servicer' | 'hoa' | 'tax_authority' | 'insurance' | 'other' | string;
  platform: string | null;
  portal_url: string;
  country_group: string;
  require_vpn_match: boolean;
  parser_hint: string;
  last_synced_at: string | null;
  last_sync_status: string | null;
  notes: string | null;
  linked_property_ids: string[];
  linked_property_names: string[];
  linked_mortgage_ids: string[];
}

export interface PropertyStatementRef {
  month: string;
  source: string;
  gross_rent: number;
  repairs?: number | null;
  noi: number;
  net_cashflow: number;
  owner_draw?: number;
  checksum_verified: boolean | null;
  source_document_id: number | string | null;
  filename: string | null;
  source_url: string | null;
}

export interface PropertyLedgerEntryItem {
  id: number;
  mortgage_id: string | null;
  entry_date: string;
  period_month: string;
  entry_type: string;
  currency: string;
  amount_total: number;
  amount_usd: number;
  principal_amount: number;
  interest_amount: number;
  escrow_amount: number;
  fee_amount: number;
  ending_balance: number | null;
  payee: string | null;
  description: string | null;
  source: string;
  source_document_id: number | string | null;
  filename: string | null;
  source_url: string | null;
}

export interface PropertyExpenseBreakdown {
  vacancy_loss_usd: number;
  management_fee_usd: number;
  repairs_usd: number;
  taxes_insurance_usd: number;
  hoa_usd: number;
  utilities_other_usd: number;
  capex_usd: number;
  debt_service_pi_usd: number;
}

export interface PropertyCostSources {
  tax_insurance_basis: string;
  hoa_basis: string;
  debt_service_basis: string;
}

export interface PropertyAnnualHistoryRow {
  year: number;
  months_observed: number;
  gross_rent_usd: number;
  management_fee_usd: number;
  /** `null` when bank-tagged expenses are not itemized, so repairs are unknown. */
  repairs_usd: number | null;
  taxes_insurance_usd: number;
  hoa_usd: number;
  utilities_other_usd: number;
  operating_expenses_usd: number;
  noi_usd: number;
  capex_usd: number;
  debt_service_usd: number;
  mortgage_interest_usd: number;
  mortgage_principal_usd: number;
  owner_draw_usd: number;
  net_cashflow_usd: number;
  cap_rate_pct: number | null;
  roe_pct: number | null;
  /** Past year without a valuation on record: rates use today's value and equity. */
  rates_use_current_value?: boolean;
}

export interface PortfolioAnnualHistoryRow {
  year: number;
  gross_rent_usd: number;
  operating_expenses_usd: number;
  noi_usd: number;
  capex_usd: number;
  debt_service_usd: number;
  mortgage_interest_usd: number;
  mortgage_principal_usd: number;
  net_cashflow_usd: number;
}

export interface BankReconciliationSummary {
  tagged_tx_count: number;
  bank_rent_inflows_usd: number;
  pm_owner_draws_usd: number;
  draw_variance_usd: number | null;
  bank_expense_outflows_usd: number;
  ledger_outflows_usd: number;
  outflow_variance_usd: number | null;
  reconciled: boolean;
}

export interface PrimaryResidenceItem {
  id: number | string;
  name: string;
  property_role: string;
  country: string;
  currency: string;
  estimated_value_local: number;
  estimated_value_usd: number;
  valuation_as_of?: string | null;
  acquired_date?: string | null;
  purchase_price_local?: number | null;
  disposed_date?: string | null;
  mortgage_balance_usd: number;
  equity_usd: number;
  ltv_pct: number | null;
  annual_property_tax?: number;
  annual_insurance?: number;
  monthly_hoa?: number;
  hoa_portal_id?: string | null;
  hoa_portal_url?: string | null;
  hoa_name?: string | null;
  hoa_billing_frequency?: string;
  hoa_paid_by?: string;
  tax_insurance_paid_by?: string;
  statement_match_aliases?: string[];
  annual_carrying_cost_usd: number;
  mortgages: MortgageSummary[];
  excluded_from_rental_noi: boolean;
}

export interface RentalPropertyItem {
  id: number | string;
  name: string;
  property_role: 'managed_rental' | 'self_managed_rental' | string;
  property_manager: string | null;
  pm_portal_id?: string | null;
  pm_portal_name?: string | null;
  pm_portal_url?: string | null;
  hoa_portal_id?: string | null;
  hoa_portal_name?: string | null;
  hoa_portal_url?: string | null;
  hoa_name?: string | null;
  hoa_billing_frequency?: string;
  hoa_paid_by?: string;
  tax_insurance_paid_by?: string;
  statement_match_aliases?: string[];
  monthly_rent_target?: number;
  annual_property_tax?: number;
  annual_insurance?: number;
  monthly_hoa?: number;
  valuation_as_of?: string | null;
  acquired_date?: string | null;
  purchase_price_local?: number | null;
  disposed_date?: string | null;
  country: string;
  currency: string;
  estimated_value_local: number;
  estimated_value_usd: number;
  mortgage_balance_usd: number;
  equity_usd: number;
  ltv_pct: number | null;
  cashflow_basis: string;
  months_observed: number;
  annual_gross_rent_usd: number;
  annual_operating_expenses_usd: number;
  annual_noi_usd: number;
  annual_capex_usd: number;
  annual_debt_service_usd: number;
  annual_net_cashflow_usd: number;
  annual_mortgage_interest_usd?: number;
  annual_mortgage_principal_usd?: number;
  cap_rate_pct: number | null;
  cash_on_equity_roe_pct: number | null;
  total_return_roe_pct?: number | null;
  dscr: number | null;
  expense_breakdown?: PropertyExpenseBreakdown;
  cost_sources?: PropertyCostSources;
  mortgages: MortgageSummary[];
  recent_statements: PropertyStatementRef[];
  recent_ledger_entries?: PropertyLedgerEntryItem[];
  ledger_entries_total_count?: number;
  annual_history?: PropertyAnnualHistoryRow[];
  bank_reconciliation?: BankReconciliationSummary | null;
}

export interface RealEstateSummaryReport {
  display_currency: CurrencyCode;
  period?: string;
  available_years?: number[];
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  summary: {
    total_real_estate_value_usd: number;
    total_mortgage_debt_usd: number;
    primary_residence_equity_usd: number;
    rental_equity_usd: number;
    rental_annual_noi_usd: number;
    rental_annual_debt_service_usd: number;
    rental_annual_net_cashflow_usd: number;
    rental_annual_principal_paydown_usd?: number;
    portfolio_cap_rate_pct: number | null;
    portfolio_roe_pct: number | null;
    portfolio_total_return_roe_pct?: number | null;
    rental_count: number;
    primary_residence_count: number;
    portals_count?: number;
  };
  portals?: PropertyPortalItem[];
  primary_residences: PrimaryResidenceItem[];
  rentals: RentalPropertyItem[];
  sold_properties?: Array<{ id: string; name: string; property_role: string; disposed_date?: string | null }>;
  portfolio_annual_history?: PortfolioAnnualHistoryRow[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface RealEstateTabProps {
  realEstate: RealEstateSummaryReport | null;
  currency: CurrencyCode;
  bridge: HostBridge;
  period?: string;
  canEdit?: boolean;
  onChangePeriod?: (period: string) => Promise<void>;
  onMutateRealEstate?: (toolName: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;
  onDataUpdated?: (realEstate: RealEstateSummaryReport, netWorth?: NetWorthSummary) => void;
}

export interface PropertyFormState {
  isEdit: boolean;
  id: string;
  name: string;
  property_role: string;
  country: string;
  currency: string;
  estimated_value: string;
  valuation_as_of: string;
  acquired_date: string;
  purchase_price_local: string;
  property_manager: string;
  pm_portal_id: string;
  hoa_portal_id: string;
  hoa_name: string;
  hoa_billing_frequency: string;
  hoa_paid_by: string;
  tax_insurance_paid_by: string;
  monthly_rent_target: string;
  annual_property_tax: string;
  annual_insurance: string;
  monthly_hoa: string;
  statement_match_aliases: string;
}

export interface PortalFormState {
  isEdit: boolean;
  id: string;
  name: string;
  portal_kind: string;
  platform: string;
  portal_url: string;
  country_group: string;
  require_vpn_match: boolean;
  parser_hint: string;
  notes: string;
  linked_property_ids: string[];
}

export interface MortgageFormState {
  isEdit: boolean;
  property_id: string;
  id: string;
  servicer: string;
  portal_id: string;
  loan_suffix: string;
  currency: string;
  principal_balance: string;
  interest_rate_pct: string;
  monthly_pi: string;
  monthly_escrow: string;
  escrow_balance: string;
  escrow_includes_tax: boolean;
  escrow_includes_insurance: boolean;
  maturity_date: string;
  origination_date: string;
  original_principal: string;
  balance_as_of: string;
}

export interface LedgerFormState {
  property_id: string;
  mortgage_id: string;
  entry_date: string;
  entry_type: string;
  currency: string;
  amount_total: string;
  principal_amount: string;
  interest_amount: string;
  escrow_amount: string;
  fee_amount: string;
  payee: string;
  description: string;
}
