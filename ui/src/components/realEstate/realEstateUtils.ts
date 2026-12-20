import type React from 'react';
import type {
  LedgerFormState,
  MortgageFormState,
  PortalFormState,
  PropertyFormState,
} from './types';

export const DEFAULT_DISCLAIMER =
  'Real estate analytics and mortgage amortization schedules are deterministic estimates from local ledger records and ingested owner statements. Verify property tax, depreciation, and loan payoff quotes with your CPA and lender.';

export const PORTAL_KIND_LABELS: Record<string, string> = {
  property_manager: 'Property Manager',
  mortgage_servicer: 'Mortgage Servicer',
  hoa: 'HOA Portal',
  tax_authority: 'Tax Authority',
  insurance: 'Insurance Portal',
  other: 'Other Portal',
};

export const ENTRY_TYPE_LABELS: Record<string, string> = {
  mortgage_payment: 'Mortgage Payment',
  hoa_dues: 'HOA Dues',
  hoa_assessment: 'HOA Assessment',
  property_tax: 'Property Tax',
  insurance: 'Insurance',
  repair: 'Repair / Maint.',
  capex: 'CapEx',
  utility: 'Utility',
  other_expense: 'Other Expense',
  rent_credit: 'Rent Credit',
};

export function formatBasisLabel(basis: string): string {
  switch (basis.toLowerCase()) {
    case 'estimated_targets':
      return 'Estimated Targets';
    case 'observed_statements':
    case 'owner_statements':
    case 'property_cashflows':
      return 'Owner Statements';
    case 'bank_transactions':
      return 'Bank Transactions';
    case 'observed_escrow':
      return 'Observed Escrow';
    case 'configured_escrow':
      return 'Mortgage Escrow';
    case 'observed_ledger':
      return 'Observed Ledger';
    case 'pm_statement':
      return 'PM Statement';
    case 'configured_estimate':
      return 'Configured Est.';
    case 'mortgage_schedule':
      return 'Mortgage Sched.';
    case 'free_and_clear':
      return 'Free & Clear';
    case 'mixed':
      return 'Mixed Sources';
    case 'none':
      return 'None';
    default:
      return basis.replace(/_/g, ' ').replace(/\b\w/g, (ch) => ch.toUpperCase());
  }
}

export function dscrColor(dscr: number | null): string | undefined {
  if (dscr === null || !Number.isFinite(dscr)) return undefined;
  if (dscr >= 1.25) return 'var(--fp-success)';
  if (dscr >= 1.0) return 'var(--fp-warning)';
  return 'var(--fp-danger)';
}

export function slugifySuggestion(raw: string, fallbackPrefix: string): string {
  const clean = raw
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .slice(0, 48);
  if (clean.length < 2) {
    return `${fallbackPrefix}_${clean || '1'}`;
  }
  return clean;
}

export function defaultParserHintForKind(kind: string, platform: string): string {
  const p = platform.trim().toLowerCase();
  if (kind === 'property_manager') {
    if (p === 'appfolio') return 'appfolio_pdf';
    if (p === 'propertyware') return 'propertyware_pdf';
    return 'auto';
  }
  if (kind === 'mortgage_servicer') return 'mortgage_pdf';
  if (kind === 'hoa') return 'hoa_statement';
  if (kind === 'tax_authority') return 'tax_doc_pdf';
  return 'auto';
}

export function makeEmptyPropertyForm(): PropertyFormState {
  return {
    isEdit: false,
    id: '',
    name: '',
    property_role: 'managed_rental',
    country: 'US',
    currency: 'USD',
    estimated_value: '',
    valuation_as_of: '',
    acquired_date: '',
    purchase_price_local: '',
    property_manager: '',
    pm_portal_id: '',
    hoa_portal_id: '',
    hoa_name: '',
    hoa_billing_frequency: 'monthly',
    hoa_paid_by: 'auto',
    tax_insurance_paid_by: 'auto',
    monthly_rent_target: '',
    annual_property_tax: '',
    annual_insurance: '',
    monthly_hoa: '',
    statement_match_aliases: '',
  };
}

export function makeEmptyPortalForm(): PortalFormState {
  return {
    isEdit: false,
    id: '',
    name: '',
    portal_kind: 'property_manager',
    platform: 'appfolio',
    portal_url: '',
    country_group: 'US',
    require_vpn_match: true,
    parser_hint: 'appfolio_pdf',
    notes: '',
    linked_property_ids: [],
  };
}

export function makeEmptyMortgageForm(propertyId: string, defaultCurrency: string): MortgageFormState {
  return {
    isEdit: false,
    property_id: propertyId,
    id: '',
    servicer: '',
    portal_id: '',
    loan_suffix: '',
    currency: defaultCurrency || 'USD',
    principal_balance: '',
    interest_rate_pct: '',
    monthly_pi: '',
    monthly_escrow: '',
    escrow_balance: '',
    escrow_includes_tax: true,
    escrow_includes_insurance: true,
    maturity_date: '',
    origination_date: '',
    original_principal: '',
    balance_as_of: '',
  };
}

export function makeEmptyLedgerForm(propertyId: string, defaultCurrency: string): LedgerFormState {
  return {
    property_id: propertyId,
    mortgage_id: '',
    entry_date: new Date().toISOString().slice(0, 10),
    entry_type: 'hoa_dues',
    currency: defaultCurrency || 'USD',
    amount_total: '',
    principal_amount: '',
    interest_amount: '',
    escrow_amount: '',
    fee_amount: '',
    payee: '',
    description: '',
  };
}

export const FIELD_LABEL_STYLE: React.CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 2,
  fontSize: 11,
  color: 'var(--fp-text-muted)',
};
