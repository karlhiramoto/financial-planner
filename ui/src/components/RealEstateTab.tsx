import React, { useEffect, useId, useRef, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { keepSeriesOrder } from '../lib/charts';
import {
  AlertTriangle,
  Archive,
  Building2,
  Calendar,
  CheckCircle2,
  ExternalLink,
  Globe,
  Home,
  MessageSquare,
  Pencil,
  Plus,
  Receipt,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X,
} from 'lucide-react';
import {
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  NetWorthSummary,
  convertUsdToDisplay,
  formatMoney,
  formatSignedCurrency,
  isSafeHttpUrl,
} from '../types';
import {
  errMsg,
  formatCompactCurrency,
  formatFxPairLabel,
  formatLocalAmount,
  formatPct as fmtPct,
  resolveFxRates,
} from '../lib/format';
import { LoadingCard } from './LoadingCard';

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
  repairs_usd: number;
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

interface PropertyFormState {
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

interface PortalFormState {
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

interface MortgageFormState {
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

interface LedgerFormState {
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

const DEFAULT_DISCLAIMER =
  'Real estate analytics and mortgage amortization schedules are deterministic estimates from local ledger records and ingested owner statements. Verify property tax, depreciation, and loan payoff quotes with your CPA and lender.';

const PORTAL_KIND_LABELS: Record<string, string> = {
  property_manager: 'Property Manager',
  mortgage_servicer: 'Mortgage Servicer',
  hoa: 'HOA Portal',
  tax_authority: 'Tax Authority',
  insurance: 'Insurance Portal',
  other: 'Other Portal',
};

const ENTRY_TYPE_LABELS: Record<string, string> = {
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

function formatBasisLabel(basis: string): string {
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

function dscrColor(dscr: number | null): string | undefined {
  if (dscr === null || !Number.isFinite(dscr)) return undefined;
  if (dscr >= 1.25) return 'var(--fp-success)';
  if (dscr >= 1.0) return 'var(--fp-warning)';
  return 'var(--fp-danger)';
}

function slugifySuggestion(raw: string, fallbackPrefix: string): string {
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

function defaultParserHintForKind(kind: string, platform: string): string {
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

function makeEmptyPropertyForm(): PropertyFormState {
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

function makeEmptyPortalForm(): PortalFormState {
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

function makeEmptyMortgageForm(propertyId: string, defaultCurrency: string): MortgageFormState {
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

function makeEmptyLedgerForm(propertyId: string, defaultCurrency: string): LedgerFormState {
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

const FIELD_LABEL_STYLE: React.CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 2,
  fontSize: 11,
  color: 'var(--fp-muted)',
};

function parseValidatedNumber(
  raw: string,
  label: string,
  options: { required?: boolean; min?: number; max?: number } = {},
): { value: number | null; error?: string } {
  const trimmed = raw.trim();
  if (!trimmed) {
    if (options.required) return { value: null, error: `${label} is required.` };
    return { value: null };
  }
  const num = Number(trimmed);
  if (!Number.isFinite(num)) {
    return { value: null, error: `${label} must be a valid finite number.` };
  }
  const minVal = options.min ?? 0;
  const maxVal = options.max ?? 1e12;
  if (num < minVal || num > maxVal) {
    return { value: null, error: `${label} must be between ${minVal} and ${maxVal}.` };
  }
  return { value: num };
}

export const RealEstateTab: React.FC<RealEstateTabProps> = ({
  realEstate,
  currency,
  bridge,
  period,
  canEdit = true,
  onChangePeriod,
  onMutateRealEstate,
  onDataUpdated,
}) => {
  const confirmDescId = useId();
  const [busyChat, setBusyChat] = useState(false);
  const [busyPeriod, setBusyPeriod] = useState(false);
  const [busySave, setBusySave] = useState(false);
  const [actionError, setActionError] = useState<{ message: string; source: 'period' | 'action' } | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const [propertyForm, setPropertyForm] = useState<PropertyFormState | null>(null);
  const [portalForm, setPortalForm] = useState<PortalFormState | null>(null);
  const [mortgageForm, setMortgageForm] = useState<MortgageFormState | null>(null);
  const [ledgerForm, setLedgerForm] = useState<LedgerFormState | null>(null);
  const [propertyFormOpenNonce, setPropertyFormOpenNonce] = useState(0);
  const [portalFormOpenNonce, setPortalFormOpenNonce] = useState(0);

  const [confirmDelete, setConfirmDelete] = useState<{
    kind: 'property' | 'mortgage' | 'portal' | 'ledger';
    id: string | number;
    label: string;
  } | null>(null);

  const mountedRef = useRef(true);
  const busySaveRef = useRef(false);
  const busyPeriodRef = useRef(false);
  const propertyFormRef = useRef<HTMLFormElement | null>(null);
  const portalFormRef = useRef<HTMLFormElement | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Reconcile open forms and delete confirmations whenever realEstate refreshes or switches mode
  useEffect(() => {
    if (!realEstate) {
      setPropertyForm(null);
      setPortalForm(null);
      setMortgageForm(null);
      setLedgerForm(null);
      setConfirmDelete(null);
      return;
    }
    const rentalPropIds = new Set<string>(realEstate.rentals.map((r) => String(r.id)));
    const propIds = new Set<string>([
      ...rentalPropIds,
      ...realEstate.primary_residences.map((p) => String(p.id)),
    ]);
    const activePortals = realEstate.portals ?? [];
    const portalIds = new Set<string>(activePortals.map((pt) => pt.id));
    const pmPortalIds = new Set<string>(
      activePortals.filter((pt) => pt.portal_kind === 'property_manager').map((pt) => pt.id),
    );
    const hoaPortalIds = new Set<string>(
      activePortals.filter((pt) => pt.portal_kind === 'hoa').map((pt) => pt.id),
    );
    const mtgPortalIds = new Set<string>(
      activePortals
        .filter((pt) => pt.portal_kind === 'mortgage_servicer' || pt.portal_kind === 'other')
        .map((pt) => pt.id),
    );
    const mortgagesByProp = new Map<string, Set<string>>();
    const allMortgageIds = new Set<string>();
    const allLedgerIds = new Set<number>();
    for (const p of [...realEstate.rentals, ...realEstate.primary_residences]) {
      const mSet = new Set(p.mortgages.map((m) => String(m.id)));
      mortgagesByProp.set(String(p.id), mSet);
      for (const mid of mSet) allMortgageIds.add(mid);
    }
    for (const r of realEstate.rentals) {
      for (const e of r.recent_ledger_entries ?? []) {
        allLedgerIds.add(e.id);
      }
    }

    setPropertyForm((prev) => {
      if (!prev) return null;
      if (prev.isEdit && !propIds.has(prev.id)) return null;
      const nextPmPortal = prev.pm_portal_id && !pmPortalIds.has(prev.pm_portal_id) ? '' : prev.pm_portal_id;
      const nextHoaPortal = prev.hoa_portal_id && !hoaPortalIds.has(prev.hoa_portal_id) ? '' : prev.hoa_portal_id;
      if (nextPmPortal !== prev.pm_portal_id || nextHoaPortal !== prev.hoa_portal_id) {
        return { ...prev, pm_portal_id: nextPmPortal, hoa_portal_id: nextHoaPortal };
      }
      return prev;
    });
    setPortalForm((prev) => {
      if (!prev) return null;
      if (prev.isEdit && !portalIds.has(prev.id)) return null;
      const filteredLinks = prev.linked_property_ids.filter((id) =>
        prev.portal_kind === 'property_manager' ? rentalPropIds.has(id) : propIds.has(id),
      );
      return filteredLinks.length === prev.linked_property_ids.length
        ? prev
        : { ...prev, linked_property_ids: filteredLinks };
    });
    setMortgageForm((prev) => {
      if (!prev) return null;
      if (!propIds.has(prev.property_id)) return null;
      if (prev.isEdit && !mortgagesByProp.get(prev.property_id)?.has(prev.id)) return null;
      if (prev.portal_id && !mtgPortalIds.has(prev.portal_id)) {
        return { ...prev, portal_id: '' };
      }
      return prev;
    });
    setLedgerForm((prev) => {
      if (!prev) return null;
      if (!rentalPropIds.has(prev.property_id)) return null;
      if (prev.mortgage_id && !mortgagesByProp.get(prev.property_id)?.has(prev.mortgage_id)) {
        return { ...prev, mortgage_id: '' };
      }
      return prev;
    });
    setConfirmDelete((prev) => {
      if (!prev) return null;
      if (prev.kind === 'property' && !propIds.has(String(prev.id))) return null;
      if (prev.kind === 'portal' && !portalIds.has(String(prev.id))) return null;
      if (prev.kind === 'mortgage' && !allMortgageIds.has(String(prev.id))) return null;
      if (prev.kind === 'ledger' && !allLedgerIds.has(Number(prev.id))) return null;
      return prev;
    });
    setActionError((prev) => (prev?.source === 'period' ? null : prev));
    setSoldSaleDates({});
  }, [realEstate]);

  const [soldSaleDates, setSoldSaleDates] = useState<Record<string, string>>({});

  // Close open edit forms and delete confirmations if editing capability is disabled
  useEffect(() => {
    if (!canEdit) {
      setPropertyForm(null);
      setPortalForm(null);
      setMortgageForm(null);
      setLedgerForm(null);
      setConfirmDelete(null);
    }
  }, [canEdit]);

  // Support Escape key closing inline delete confirmations or open edit forms (ignoring SyncStatusDrawer Escape)
  useEffect(() => {
    const hasOverlay = Boolean(confirmDelete || propertyForm || portalForm || mortgageForm || ledgerForm);
    if (!hasOverlay) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented || busySaveRef.current) return;
      if (e.target instanceof Element && e.target.closest('[data-testid="sync-status-drawer"]')) return;
      if (confirmDelete) {
        setConfirmDelete(null);
      } else if (ledgerForm) {
        setLedgerForm(null);
      } else if (mortgageForm) {
        setMortgageForm(null);
      } else if (portalForm) {
        setPortalForm(null);
      } else if (propertyForm) {
        setPropertyForm(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [confirmDelete, propertyForm, portalForm, mortgageForm, ledgerForm]);

  // Scroll & focus top-level forms only when explicitly opened/switched (never while editing slug!)
  useEffect(() => {
    if (propertyFormOpenNonce === 0) return;
    const formEl = propertyFormRef.current;
    if (formEl) {
      if (typeof formEl.scrollIntoView === 'function') {
        formEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      const firstInput = formEl.querySelector<HTMLElement>('input, select');
      firstInput?.focus();
    }
  }, [propertyFormOpenNonce]);

  useEffect(() => {
    if (portalFormOpenNonce === 0) return;
    const formEl = portalFormRef.current;
    if (formEl) {
      if (typeof formEl.scrollIntoView === 'function') {
        formEl.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      const firstInput = formEl.querySelector<HTMLElement>('input, select');
      firstInput?.focus();
    }
  }, [portalFormOpenNonce]);

  if (!realEstate) {
    return <LoadingCard message="Loading Real Estate & Mortgage analytics..." />;
  }

  const fx = resolveFxRates(realEstate.fx_rates_usd, realEstate.fx_usd_per_eur);
  const s = realEstate.summary;
  const activePeriod = (period || realEstate.period || 'TTM').toUpperCase();
  const availableYears = realEstate.available_years ?? [];
  const portals = realEstate.portals ?? [];
  const soldProperties = realEstate.sold_properties ?? [];
  const portfolioAnnualHistory = realEstate.portfolio_annual_history ?? [];
  const pmPortals = portals.filter((pt) => pt.portal_kind === 'property_manager');
  const hoaPortals = portals.filter((pt) => pt.portal_kind === 'hoa');
  const mortgagePortals = portals.filter(
    (pt) => pt.portal_kind === 'mortgage_servicer' || pt.portal_kind === 'other',
  );
  const allPropertiesList = [
    ...realEstate.rentals.map((r) => ({ id: String(r.id), name: r.name, role: r.property_role })),
    ...realEstate.primary_residences.map((p) => ({ id: String(p.id), name: p.name, role: p.property_role })),
  ];


  const applyToolRefresh = (res: Record<string, unknown>) => {
    if (!onDataUpdated) return;
    if (res && typeof res.real_estate === 'object' && res.real_estate !== null) {
      const nw =
        res.net_worth && typeof res.net_worth === 'object'
          ? (res.net_worth as unknown as NetWorthSummary)
          : undefined;
      onDataUpdated(res.real_estate as unknown as RealEstateSummaryReport, nw);
    }
  };

  const runMutation = async (toolName: string, args: Record<string, unknown>) => {
    if (onMutateRealEstate) {
      return await onMutateRealEstate(toolName, args);
    }
    const res = await bridge.callServerTool(toolName, {
      ...args,
      currency,
      period: activePeriod,
    });
    if (mountedRef.current) applyToolRefresh(res);
    return res;
  };

  const handleOpenLink = async (url: string) => {
    setActionError(null);
    if (!isSafeHttpUrl(url)) {
      setActionError({
        source: 'action',
        message: 'Blocked unsafe external link: only http:// and https:// URLs without credentials are allowed.',
      });
      return;
    }
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (mountedRef.current) {
        setActionError({ source: 'action', message: `Could not open statement link: ${errMsg(err)}` });
      }
    }
  };

  const handleSelectPeriod = async (nextPeriod: string) => {
    if (busyPeriodRef.current || busySaveRef.current || nextPeriod === activePeriod) return;
    setActionError(null);
    busyPeriodRef.current = true;
    setBusyPeriod(true);
    try {
      if (onChangePeriod) {
        await onChangePeriod(nextPeriod);
      } else {
        const res = await bridge.callServerTool('app_get_dashboard_state', {
          tab: 'real_estate',
          currency,
          filters: { period: nextPeriod },
        });
        if (mountedRef.current) applyToolRefresh(res);
      }
    } catch (err) {
      if (mountedRef.current) {
        setActionError({ source: 'period', message: `Could not load period ${nextPeriod}: ${errMsg(err)}` });
      }
    } finally {
      busyPeriodRef.current = false;
      if (mountedRef.current) setBusyPeriod(false);
    }
  };

  const handleSyncPortalInChat = async (portal: PropertyPortalItem) => {
    if (!bridge.canMessage) return;
    setActionError(null);
    setBusyChat(true);
    try {
      const linkedNote =
        portal.linked_property_names.length > 0
          ? `Linked properties: ${portal.linked_property_names.join(', ')}.`
          : 'No properties linked yet.';
      const vpnNote = portal.require_vpn_match
        ? `Verify VPN matches country group ${portal.country_group}.`
        : 'No VPN match required.';
      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(
          `Real Estate Portal Sync Request: portal_id="${portal.id}", name="${portal.name}", kind="${portal.portal_kind}", platform="${portal.platform || 'other'}", url="${portal.portal_url}", parser_hint="${portal.parser_hint}", drop_folder="imports/manual/${portal.id}/". ${linkedNote} ${vpnNote}`,
        );
      }
      await bridge.sendMessage(
        `Help me download and ingest statements from my "${portal.name}" portal (${portal.portal_url}) using the human-in-the-loop browser-statement-sync workflow (open the portal in an external browser window by default). Pause for me to log in / complete MFA, save downloaded statements into imports/manual/${portal.id}/, and run ingest_documents with portal_id="${portal.id}".`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setActionError({ source: 'action', message: `Could not start portal sync in chat: ${errMsg(err)}` });
      }
    } finally {
      if (mountedRef.current) setBusyChat(false);
    }
  };

  const handleDiscuss = async () => {
    setBusyChat(true);
    setActionError(null);
    try {
      const rentalBrief = realEstate.rentals
        .map(
          (r) =>
            `${r.name} (${r.property_role}): NOI ${formatMoney(r.annual_noi_usd, currency, fx)}, Net CF ${formatMoney(r.annual_net_cashflow_usd, currency, fx)}, Cap ${fmtPct(r.cap_rate_pct)}, ROE ${fmtPct(r.cash_on_equity_roe_pct)}, DSCR ${r.dscr !== null ? `${r.dscr.toFixed(2)}x` : 'Free & Clear'}`,
        )
        .join('; ');
      const ctx =
        `Real Estate Summary (${currency}, Period ${activePeriod}, ${formatFxPairLabel(currency, fx)}): Total RE Value ${formatMoney(s.total_real_estate_value_usd, currency, fx)}, ` +
        `Total Mortgage Debt ${formatMoney(s.total_mortgage_debt_usd, currency, fx)}, Primary Residence Equity ${formatMoney(s.primary_residence_equity_usd, currency, fx)} (excluded from rental NOI), ` +
        `Rental Equity ${formatMoney(s.rental_equity_usd, currency, fx)}, Rental Annual NOI ${formatMoney(s.rental_annual_noi_usd, currency, fx)} (Cap Rate ${fmtPct(s.portfolio_cap_rate_pct)}), ` +
        `Rental Annual Net Cash Flow ${formatMoney(s.rental_annual_net_cashflow_usd, currency, fx)} (ROE ${fmtPct(s.portfolio_roe_pct)}). ` +
        `Rentals: ${rentalBrief || 'none'}.`;

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          'Review my real estate portfolio: compare my primary residence mortgage payoff vs. my rental properties (NOI, Cap Rate, ROE, Total Return ROE, LTV, DSCR, expense breakdown, multi-year history, and owner statement checksums), and highlight any underperforming equity or refinancing/paydown opportunities.',
        );
      }
    } catch (err) {
      if (mountedRef.current) {
        setActionError({ source: 'action', message: `Could not send real estate summary to chat: ${errMsg(err)}` });
      }
    } finally {
      if (mountedRef.current) setBusyChat(false);
    }
  };

  const openEditProperty = (prop: RentalPropertyItem | PrimaryResidenceItem) => {
    const isRental = prop.property_role !== 'primary_residence';
    const r = isRental ? (prop as RentalPropertyItem) : null;
    setActionError(null);
    setStatusMessage(null);
    setPortalForm(null);
    setPropertyForm({
      isEdit: true,
      id: String(prop.id),
      name: prop.name,
      property_role: prop.property_role,
      country: prop.country || 'US',
      currency: prop.currency || 'USD',
      estimated_value: prop.estimated_value_local ? String(prop.estimated_value_local) : '',
      valuation_as_of: prop.valuation_as_of || '',
      acquired_date: prop.acquired_date || '',
      purchase_price_local:
        prop.purchase_price_local !== null && prop.purchase_price_local !== undefined
          ? String(prop.purchase_price_local)
          : '',
      property_manager: r?.property_manager && r.property_manager !== 'self' ? r.property_manager : '',
      pm_portal_id: r?.pm_portal_id || '',
      hoa_portal_id: prop.hoa_portal_id || '',
      hoa_name: prop.hoa_name || '',
      hoa_billing_frequency: prop.hoa_billing_frequency || 'monthly',
      hoa_paid_by: prop.hoa_paid_by || 'auto',
      tax_insurance_paid_by: prop.tax_insurance_paid_by || 'auto',
      monthly_rent_target: r?.monthly_rent_target ? String(r.monthly_rent_target) : '',
      annual_property_tax: prop.annual_property_tax ? String(prop.annual_property_tax) : '',
      annual_insurance: prop.annual_insurance ? String(prop.annual_insurance) : '',
      monthly_hoa: prop.monthly_hoa ? String(prop.monthly_hoa) : '',
      statement_match_aliases: (prop.statement_match_aliases ?? []).join(', '),
    });
    setPropertyFormOpenNonce((n) => n + 1);
  };

  const openEditPortal = (pt: PropertyPortalItem) => {
    setActionError(null);
    setStatusMessage(null);
    setPropertyForm(null);
    setPortalForm({
      isEdit: true,
      id: pt.id,
      name: pt.name,
      portal_kind: pt.portal_kind,
      platform: pt.platform || 'other',
      portal_url: pt.portal_url,
      country_group: pt.country_group || 'US',
      require_vpn_match: pt.require_vpn_match,
      parser_hint: pt.parser_hint || 'auto',
      notes: pt.notes || '',
      linked_property_ids: [...pt.linked_property_ids],
    });
    setPortalFormOpenNonce((n) => n + 1);
  };

  const openEditMortgage = (propertyId: string, m: MortgageSummary) => {
    setActionError(null);
    setStatusMessage(null);
    setLedgerForm(null);
    setMortgageForm({
      isEdit: true,
      property_id: propertyId,
      id: String(m.id),
      servicer: m.servicer || '',
      portal_id: m.portal_id || '',
      loan_suffix: m.loan_suffix || '',
      currency: m.currency || 'USD',
      principal_balance: String(m.principal_balance_local ?? 0),
      interest_rate_pct: String(m.interest_rate_pct ?? 0),
      monthly_pi: String(m.monthly_pi_local ?? 0),
      monthly_escrow: m.monthly_escrow_local ? String(m.monthly_escrow_local) : '',
      escrow_balance:
        m.escrow_balance_local !== null && m.escrow_balance_local !== undefined
          ? String(m.escrow_balance_local)
          : '',
      escrow_includes_tax: m.escrow_includes_tax ?? true,
      escrow_includes_insurance: m.escrow_includes_insurance ?? true,
      maturity_date: m.maturity_date || '',
      origination_date: m.origination_date || '',
      original_principal:
        m.original_principal !== null && m.original_principal !== undefined
          ? String(m.original_principal)
          : '',
      balance_as_of: m.balance_as_of || '',
    });
  };

  const handleSaveProperty = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!propertyForm || busySaveRef.current || busyPeriodRef.current) return;
    const cleanName = propertyForm.name.trim();
    const cleanId = (propertyForm.id.trim() || slugifySuggestion(cleanName, 'prop'))
      .toLowerCase()
      .replace(/ /g, '_');
    if (!cleanName) {
      setActionError({ source: 'action', message: 'Property display name is required.' });
      return;
    }
    const soldMatch = propertyForm.isEdit ? undefined : soldProperties.find((p) => p.id === cleanId);
    if (soldMatch) {
      setActionError({
        source: 'action',
        message: `The slug '${cleanId}' is already used by the sold property '${soldMatch.name}'. Reactivate it, or choose another slug.`,
      });
      return;
    }
    const cleanCcy = (propertyForm.currency.trim().toUpperCase() || 'USD');
    if (!/^[A-Z]{3}$/.test(cleanCcy)) {
      setActionError({ source: 'action', message: 'Property currency must be a 3-letter ISO code (e.g. USD, EUR).' });
      return;
    }
    const estVal = parseValidatedNumber(propertyForm.estimated_value, 'Estimated Value');
    const purchPrice = parseValidatedNumber(propertyForm.purchase_price_local, 'Purchase Price');
    const rentTgt = parseValidatedNumber(propertyForm.monthly_rent_target, 'Monthly Rent Target');
    const annTax = parseValidatedNumber(propertyForm.annual_property_tax, 'Annual Property Tax');
    const annIns = parseValidatedNumber(propertyForm.annual_insurance, 'Annual Insurance');
    const moHoa = parseValidatedNumber(propertyForm.monthly_hoa, 'Monthly HOA Estimate');
    const firstNumErr = estVal.error || purchPrice.error || rentTgt.error || annTax.error || annIns.error || moHoa.error;
    if (firstNumErr) {
      setActionError({ source: 'action', message: firstNumErr });
      return;
    }

    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const isPrimary = propertyForm.property_role === 'primary_residence';
      const aliases = propertyForm.statement_match_aliases
        .split(',')
        .map((a) => a.trim())
        .filter(Boolean);
      const payload: Record<string, unknown> = {
        id: cleanId,
        name: cleanName,
        property_role: propertyForm.property_role,
        country: propertyForm.country.trim().toUpperCase() || 'US',
        currency: cleanCcy,
        estimated_value: estVal.value ?? 0,
        valuation_as_of: propertyForm.valuation_as_of.trim() || null,
        acquired_date: propertyForm.acquired_date.trim() || null,
        purchase_price_local: purchPrice.value,
        property_manager: isPrimary ? null : propertyForm.property_manager.trim() || null,
        pm_portal_id: isPrimary ? null : propertyForm.pm_portal_id || null,
        hoa_portal_id: propertyForm.hoa_portal_id || null,
        hoa_name: propertyForm.hoa_name.trim() || null,
        hoa_billing_frequency: propertyForm.hoa_billing_frequency,
        hoa_paid_by: propertyForm.hoa_paid_by,
        tax_insurance_paid_by: propertyForm.tax_insurance_paid_by,
        monthly_rent_target: isPrimary ? 0 : (rentTgt.value ?? 0),
        annual_property_tax: annTax.value ?? 0,
        annual_insurance: annIns.value ?? 0,
        monthly_hoa: moHoa.value ?? 0,
        statement_match_aliases: aliases,
      };
      await runMutation('app_upsert_property', { payload });
      if (!mountedRef.current) return;
      setPropertyForm(null);
      setStatusMessage(
        `Saved property '${cleanName}' (${cleanId}) to your private local ledger.`,
      );
    } catch (err) {
      if (mountedRef.current) setActionError({ source: 'action', message: `Could not save property: ${errMsg(err)}` });
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleSavePortal = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!portalForm || busySaveRef.current || busyPeriodRef.current) return;
    const cleanName = portalForm.name.trim();
    const cleanUrl = portalForm.portal_url.trim();
    const cleanId = (portalForm.id.trim() || slugifySuggestion(cleanName, 'portal')).toLowerCase();
    if (!cleanName || !cleanUrl) {
      setActionError({ source: 'action', message: 'Portal name and https:// URL are required.' });
      return;
    }
    if (!isSafeHttpUrl(cleanUrl)) {
      setActionError({
        source: 'action',
        message: 'Portal URL must be a valid http:// or https:// URL without embedded credentials.',
      });
      return;
    }
    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const payload: Record<string, unknown> = {
        id: cleanId,
        name: cleanName,
        portal_kind: portalForm.portal_kind,
        platform: portalForm.platform.trim() || null,
        portal_url: cleanUrl,
        country_group: portalForm.country_group.trim().toUpperCase() || 'US',
        require_vpn_match: portalForm.country_group === 'GLOBAL' ? false : portalForm.require_vpn_match,
        parser_hint: portalForm.parser_hint,
        notes: portalForm.notes.trim() || null,
      };
      if (portalForm.portal_kind === 'property_manager') {
        const rentalIdSet = new Set(realEstate.rentals.map((r) => String(r.id)));
        payload.linked_property_ids = portalForm.linked_property_ids.filter((id) => rentalIdSet.has(id));
      } else if (portalForm.portal_kind === 'hoa') {
        payload.linked_property_ids = portalForm.linked_property_ids;
      }
      await runMutation('app_upsert_property_portal', { payload });
      if (!mountedRef.current) return;
      setPortalForm(null);
      setStatusMessage(`Saved portal '${cleanName}' (${cleanId}).`);
    } catch (err) {
      if (mountedRef.current) setActionError({ source: 'action', message: `Could not save portal: ${errMsg(err)}` });
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleSaveMortgage = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!mortgageForm || busySaveRef.current || busyPeriodRef.current) return;
    const cleanCcy = mortgageForm.currency.trim().toUpperCase() || 'USD';
    if (!/^[A-Z]{3}$/.test(cleanCcy)) {
      setActionError({ source: 'action', message: 'Mortgage currency must be a 3-letter ISO code (e.g. USD, EUR).' });
      return;
    }
    const prinBal = parseValidatedNumber(mortgageForm.principal_balance, 'Principal Balance', { required: true });
    const apr = parseValidatedNumber(mortgageForm.interest_rate_pct, 'Interest Rate APR %', {
      required: true,
      min: 0,
      max: 50,
    });
    const moPi = parseValidatedNumber(mortgageForm.monthly_pi, 'Monthly P&I', { required: true });
    const moEsc = parseValidatedNumber(mortgageForm.monthly_escrow, 'Monthly Escrow');
    const escBal = parseValidatedNumber(mortgageForm.escrow_balance, 'Escrow Balance', { min: -1e12 });
    const origPrin = parseValidatedNumber(mortgageForm.original_principal, 'Original Principal');
    const firstErr = prinBal.error || apr.error || moPi.error || moEsc.error || escBal.error || origPrin.error;
    if (firstErr) {
      setActionError({ source: 'action', message: firstErr });
      return;
    }

    const cleanId = (
      mortgageForm.id.trim() ||
      slugifySuggestion(`${mortgageForm.property_id}_${mortgageForm.servicer || 'mtg'}`, 'mtg')
    ).toLowerCase();
    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const payload: Record<string, unknown> = {
        id: cleanId,
        property_id: mortgageForm.property_id,
        servicer: mortgageForm.servicer.trim() || null,
        portal_id: mortgageForm.portal_id || null,
        loan_suffix: mortgageForm.loan_suffix.trim() || null,
        currency: cleanCcy,
        principal_balance: prinBal.value ?? 0,
        interest_rate_pct: apr.value ?? 0,
        monthly_pi: moPi.value ?? 0,
        monthly_escrow: moEsc.value ?? 0,
        escrow_balance: escBal.value,
        escrow_includes_tax: mortgageForm.escrow_includes_tax,
        escrow_includes_insurance: mortgageForm.escrow_includes_insurance,
        maturity_date: mortgageForm.maturity_date.trim() || null,
        origination_date: mortgageForm.origination_date.trim() || null,
        original_principal: origPrin.value,
        balance_as_of: mortgageForm.balance_as_of.trim() || null,
      };
      await runMutation('app_upsert_mortgage', { payload });
      if (!mountedRef.current) return;
      setMortgageForm(null);
      setStatusMessage(`Saved mortgage '${cleanId}'.`);
    } catch (err) {
      if (mountedRef.current) setActionError({ source: 'action', message: `Could not save mortgage: ${errMsg(err)}` });
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleSaveLedgerEntry = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!ledgerForm || busySaveRef.current || busyPeriodRef.current) return;
    const cleanCcy = ledgerForm.currency.trim().toUpperCase() || 'USD';
    if (!/^[A-Z]{3}$/.test(cleanCcy)) {
      setActionError({ source: 'action', message: 'Entry currency must be a 3-letter ISO code (e.g. USD, EUR).' });
      return;
    }
    const amtTot = parseValidatedNumber(ledgerForm.amount_total, 'Total Amount', {
      required: true,
      min: 0.01,
    });
    if (amtTot.error || amtTot.value === null) {
      setActionError({ source: 'action', message: 'Enter a positive payment amount.' });
      return;
    }
    const isMortgagePayment = ledgerForm.entry_type === 'mortgage_payment';
    let principalAmount = 0;
    let interestAmount = 0;
    let escrowAmount = 0;
    let feeAmount = 0;
    if (isMortgagePayment) {
      const pAmt = parseValidatedNumber(ledgerForm.principal_amount, 'Principal Amount');
      const iAmt = parseValidatedNumber(ledgerForm.interest_amount, 'Interest Amount');
      const eAmt = parseValidatedNumber(ledgerForm.escrow_amount, 'Escrow Amount');
      const fAmt = parseValidatedNumber(ledgerForm.fee_amount, 'Fee Amount');
      const splitErr = pAmt.error || iAmt.error || eAmt.error || fAmt.error;
      if (splitErr) {
        setActionError({ source: 'action', message: splitErr });
        return;
      }
      principalAmount = pAmt.value ?? 0;
      interestAmount = iAmt.value ?? 0;
      escrowAmount = eAmt.value ?? 0;
      feeAmount = fAmt.value ?? 0;
    }

    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const payload: Record<string, unknown> = {
        property_id: ledgerForm.property_id,
        mortgage_id: isMortgagePayment && ledgerForm.mortgage_id ? ledgerForm.mortgage_id : null,
        entry_date: ledgerForm.entry_date,
        entry_type: ledgerForm.entry_type,
        currency: cleanCcy,
        amount_total: amtTot.value,
        principal_amount: principalAmount,
        interest_amount: interestAmount,
        escrow_amount: escrowAmount,
        fee_amount: feeAmount,
        payee: ledgerForm.payee.trim() || null,
        description: ledgerForm.description.trim() || null,
        source: 'manual',
      };
      await runMutation('app_upsert_property_ledger_entry', { payload });
      if (!mountedRef.current) return;
      setLedgerForm(null);
      setStatusMessage(
        `Recorded ${ENTRY_TYPE_LABELS[ledgerForm.entry_type] || ledgerForm.entry_type} entry (${ledgerForm.entry_date}).`,
      );
    } catch (err) {
      if (mountedRef.current) setActionError({ source: 'action', message: `Could not save ledger entry: ${errMsg(err)}` });
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleSetPropertySold = async (prop: { id: string | number; name: string }, sold: boolean) => {
    if (busySaveRef.current || busyPeriodRef.current) return;
    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      await runMutation('app_upsert_property', { payload: { id: String(prop.id), active: !sold } });
      if (!mountedRef.current) return;
      setStatusMessage(
        sold ? `Marked '${prop.name}' as sold. Its history is kept.` : `Reactivated '${prop.name}'.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setActionError({
          source: 'action',
          message: `Could not ${sold ? `mark '${prop.name}' as sold` : `reactivate '${prop.name}'`}: ${errMsg(err)}`,
        });
      }
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleSaveSoldSaleDate = async (prop: { id: string | number; name: string; disposed_date?: string | null }) => {
    if (busySaveRef.current || busyPeriodRef.current) return;
    const pid = String(prop.id);
    const rawDate = (soldSaleDates[pid] ?? prop.disposed_date ?? '').trim();
    if (rawDate && !/^\d{4}-\d{2}-\d{2}$/.test(rawDate)) {
      setActionError({ source: 'action', message: 'Sale date must be in YYYY-MM-DD format.' });
      return;
    }
    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      await runMutation('app_upsert_property', {
        payload: { id: pid, disposed_date: rawDate || null },
      });
      if (!mountedRef.current) return;
      setSoldSaleDates((prev) => {
        if (!(pid in prev)) return prev;
        const next = { ...prev };
        delete next[pid];
        return next;
      });
      setStatusMessage(
        rawDate
          ? `Saved sale date (${rawDate}) for '${prop.name}'.`
          : `Cleared sale date for '${prop.name}'.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setActionError({
          source: 'action',
          message: `Could not update sale date for '${prop.name}': ${errMsg(err)}`,
        });
      }
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!confirmDelete || busySaveRef.current || busyPeriodRef.current) return;
    const target = confirmDelete;
    busySaveRef.current = true;
    setBusySave(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      if (target.kind === 'property') {
        await runMutation('app_delete_property', { property_id: String(target.id) });
      } else if (target.kind === 'mortgage') {
        await runMutation('app_delete_mortgage', { mortgage_id: String(target.id) });
      } else if (target.kind === 'portal') {
        await runMutation('app_delete_property_portal', { portal_id: String(target.id) });
      } else {
        await runMutation('app_delete_property_ledger_entry', { entry_id: Number(target.id) });
      }
      if (!mountedRef.current) return;
      setStatusMessage(`Deleted ${target.label}.`);
      setConfirmDelete(null);
    } catch (err) {
      if (mountedRef.current) setActionError({ source: 'action', message: `Could not delete ${target.label}: ${errMsg(err)}` });
    } finally {
      busySaveRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const busyAny = busySave || busyPeriod;
  const yearStrings = Array.from(
    new Set([
      ...availableYears.map(String),
      ...(/^\d{4}$/.test(activePeriod) ? [activePeriod] : []),
    ]),
  ).sort((a, b) => Number(b) - Number(a));
  const periodChoices = ['TTM', 'YTD', ...yearStrings, 'ALL'];

  const annualChartData = portfolioAnnualHistory.map((row) => ({
    year: String(row.year),
    Rent: Math.round(convertUsdToDisplay(row.gross_rent_usd, currency, fx)),
    NOI: Math.round(convertUsdToDisplay(row.noi_usd, currency, fx)),
    'Net CF': Math.round(convertUsdToDisplay(row.net_cashflow_usd, currency, fx)),
  }));

  const renderMortgageTable = (propertyId: string, mortgages: MortgageSummary[], showEscrowCol: boolean) => (
    <div className="fp-table-wrap">
      <table className="fp-table">
        <thead>
          <tr>
            <th>Servicer</th>
            <th className="num">Balance</th>
            <th className="num">APR</th>
            <th className="num">Monthly P&I</th>
            {showEscrowCol && <th className="num">Escrow</th>}
            <th>Projected Payoff</th>
            <th className="num">Remaining</th>
            {canEdit && <th>Actions</th>}
          </tr>
        </thead>
        <tbody>
          {mortgages.map((m) => {
            const isDeletingThis = confirmDelete?.kind === 'mortgage' && String(confirmDelete.id) === String(m.id);
            return (
              <tr key={String(m.id)}>
                <td className="fp-cell-wrap">
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4 }}>
                    <span>{m.servicer || '—'}</span>
                    {m.loan_suffix && <span className="fp-kpi-sub">({m.loan_suffix})</span>}
                    {m.portal_url && bridge.canOpenLinks && (
                      <button
                        type="button"
                        className="fp-btn fp-btn--xs"
                        aria-label={`Open mortgage portal for ${m.servicer || m.id}`}
                        onClick={() => handleOpenLink(m.portal_url!)}
                      >
                        <ExternalLink size={10} aria-hidden="true" /> Portal
                      </button>
                    )}
                  </div>
                </td>
                <td className="num">{formatMoney(m.principal_balance_usd, currency, fx)}</td>
                <td className="num">{m.interest_rate_pct.toFixed(2)}%</td>
                <td className="num">{formatMoney(m.monthly_pi_usd, currency, fx)}</td>
                {showEscrowCol && (
                  <td className="num">
                    {(m.monthly_escrow_usd ?? 0) > 0 ? (
                      <div>
                        <span>{formatMoney(m.monthly_escrow_usd ?? 0, currency, fx)}/mo</span>
                        {m.escrow_balance_usd !== null && m.escrow_balance_usd !== undefined && (
                          <div className="fp-kpi-sub">
                            Bal {formatMoney(m.escrow_balance_usd, currency, fx)}
                          </div>
                        )}
                      </div>
                    ) : (
                      '—'
                    )}
                  </td>
                )}
                <td>
                  {m.projected_payoff_date ? (
                    <strong>{m.projected_payoff_date}</strong>
                  ) : (
                    <span className="fp-badge fp-badge--warn">
                      {m.maturity_date || 'Non-amortizing'}
                    </span>
                  )}
                </td>
                <td className="num">
                  {m.months_remaining !== null ? `${m.months_remaining} mo` : '—'}
                </td>
                {canEdit && (
                  <td>
                    {isDeletingThis ? (
                      <div className="fp-controls">
                        <span id={confirmDescId} className="fp-sr-only">
                          Confirm deletion of {confirmDelete.label}
                        </span>
                        <button
                          type="button"
                          className="fp-btn fp-btn--danger fp-btn--xs"
                          disabled={busyAny}
                          aria-describedby={confirmDescId}
                          title={`Confirm delete ${confirmDelete.label}`}
                          onClick={handleConfirmDelete}
                        >
                          Confirm
                        </button>
                        <button
                          type="button"
                          className="fp-btn fp-btn--xs"
                          disabled={busyAny}
                          aria-describedby={confirmDescId}
                          onClick={() => setConfirmDelete(null)}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div className="fp-controls">
                        <button
                          type="button"
                          className="fp-btn fp-btn--xs"
                          disabled={busyAny}
                          aria-label={`Edit mortgage ${m.servicer || m.id}`}
                          onClick={() => openEditMortgage(propertyId, m)}
                        >
                          <Pencil size={10} aria-hidden="true" />
                        </button>
                        <button
                          type="button"
                          className="fp-btn fp-btn--xs"
                          disabled={busyAny}
                          aria-label={`Delete mortgage ${m.servicer || m.id}`}
                          onClick={() =>
                            setConfirmDelete({
                              kind: 'mortgage',
                              id: String(m.id),
                              label: `mortgage '${m.servicer || m.id}'`,
                            })
                          }
                        >
                          <Trash2 size={10} aria-hidden="true" />
                        </button>
                      </div>
                    )}
                  </td>
                )}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );

  const renderInlineMortgageForm = (propertyId: string) => {
    if (!canEdit || !mortgageForm || mortgageForm.property_id !== propertyId) return null;
    return (
      <form
        className="fp-card"
        aria-label={mortgageForm.isEdit ? 'Edit Mortgage' : 'Add Mortgage'}
        onSubmit={handleSaveMortgage}
      >
        <div className="fp-card-header">
          <strong>{mortgageForm.isEdit ? `Edit Mortgage (${mortgageForm.id})` : 'Add Mortgage'}</strong>
          <button
            type="button"
            className="fp-btn fp-btn--xs"
            disabled={busyAny}
            onClick={() => setMortgageForm(null)}
          >
            <X size={11} aria-hidden="true" /> Cancel
          </button>
        </div>
        <div className="fp-form-row">
          <label style={{ ...FIELD_LABEL_STYLE, flex: '1 1 160px' }}>
            <span>Mortgage Servicer</span>
            <input
              aria-label="Mortgage Servicer"
              className="fp-input"
              placeholder="e.g. Demo Loan Servicing"
              value={mortgageForm.servicer}
              onChange={(e) => setMortgageForm({ ...mortgageForm, servicer: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Mortgage Slug</span>
            <input
              aria-label="Mortgage Slug"
              className="fp-input"
              readOnly={mortgageForm.isEdit}
              placeholder="Auto if blank"
              value={mortgageForm.id}
              onChange={(e) => setMortgageForm({ ...mortgageForm, id: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Mortgage Portal</span>
            <select
              aria-label="Mortgage Portal"
              className="fp-select"
              value={mortgageForm.portal_id}
              onChange={(e) => setMortgageForm({ ...mortgageForm, portal_id: e.target.value })}
            >
              <option value="">No Mortgage Portal Linked</option>
              {mortgagePortals.map((pt) => (
                <option key={pt.id} value={pt.id}>
                  {pt.name}
                </option>
              ))}
            </select>
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Masked Loan Suffix</span>
            <input
              aria-label="Masked Loan Suffix"
              className="fp-input"
              style={{ width: 120 }}
              placeholder="Last 4 (e.g. 4821)"
              value={mortgageForm.loan_suffix}
              onChange={(e) => setMortgageForm({ ...mortgageForm, loan_suffix: e.target.value })}
            />
          </label>
        </div>
        <div className="fp-form-row">
          <label style={FIELD_LABEL_STYLE}>
            <span>Principal Balance</span>
            <input
              aria-label="Principal Balance"
              type="number"
              step="0.01"
              min="0"
              required
              className="fp-input"
              placeholder="Principal Balance"
              value={mortgageForm.principal_balance}
              onChange={(e) => setMortgageForm({ ...mortgageForm, principal_balance: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Interest Rate APR %</span>
            <input
              aria-label="Interest Rate APR %"
              type="number"
              step="0.001"
              min="0"
              max="50"
              required
              className="fp-input"
              placeholder="APR %"
              value={mortgageForm.interest_rate_pct}
              onChange={(e) => setMortgageForm({ ...mortgageForm, interest_rate_pct: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Monthly P&I</span>
            <input
              aria-label="Monthly P&I"
              type="number"
              step="0.01"
              min="0"
              required
              className="fp-input"
              placeholder="Monthly P&I"
              value={mortgageForm.monthly_pi}
              onChange={(e) => setMortgageForm({ ...mortgageForm, monthly_pi: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Monthly Escrow</span>
            <input
              aria-label="Monthly Escrow"
              type="number"
              step="0.01"
              min="0"
              className="fp-input"
              placeholder="Optional"
              value={mortgageForm.monthly_escrow}
              onChange={(e) => setMortgageForm({ ...mortgageForm, monthly_escrow: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Escrow Balance</span>
            <input
              aria-label="Escrow Balance"
              type="number"
              step="0.01"
              className="fp-input"
              placeholder="Optional"
              value={mortgageForm.escrow_balance}
              onChange={(e) => setMortgageForm({ ...mortgageForm, escrow_balance: e.target.value })}
            />
          </label>
        </div>
        <div className="fp-form-row" style={{ alignItems: 'flex-end' }}>
          <label style={FIELD_LABEL_STYLE}>
            <span>Currency</span>
            <input
              aria-label="Currency"
              className="fp-input"
              style={{ width: 76 }}
              maxLength={3}
              value={mortgageForm.currency}
              onChange={(e) => setMortgageForm({ ...mortgageForm, currency: e.target.value.toUpperCase() })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Maturity Date</span>
            <input
              aria-label="Maturity Date"
              type="date"
              className="fp-input"
              value={mortgageForm.maturity_date}
              onChange={(e) => setMortgageForm({ ...mortgageForm, maturity_date: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Origination Date</span>
            <input
              aria-label="Origination Date"
              type="date"
              className="fp-input"
              value={mortgageForm.origination_date}
              onChange={(e) => setMortgageForm({ ...mortgageForm, origination_date: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Original Principal</span>
            <input
              aria-label="Original Principal"
              type="number"
              step="0.01"
              min="0"
              className="fp-input"
              placeholder="Optional"
              value={mortgageForm.original_principal}
              onChange={(e) => setMortgageForm({ ...mortgageForm, original_principal: e.target.value })}
            />
          </label>
          <label style={FIELD_LABEL_STYLE}>
            <span>Balance As Of</span>
            <input
              aria-label="Balance As Of Date"
              type="date"
              className="fp-input"
              value={mortgageForm.balance_as_of}
              onChange={(e) => setMortgageForm({ ...mortgageForm, balance_as_of: e.target.value })}
            />
          </label>
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <input
              type="checkbox"
              checked={mortgageForm.escrow_includes_tax}
              onChange={(e) => setMortgageForm({ ...mortgageForm, escrow_includes_tax: e.target.checked })}
            />
            Escrow incl. Tax
          </label>
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <input
              type="checkbox"
              checked={mortgageForm.escrow_includes_insurance}
              onChange={(e) =>
                setMortgageForm({ ...mortgageForm, escrow_includes_insurance: e.target.checked })
              }
            />
            Escrow incl. Ins.
          </label>
          <button type="submit" className="fp-btn fp-btn--primary" disabled={busyAny}>
            {busySave ? 'Saving...' : 'Save Mortgage'}
          </button>
        </div>
      </form>
    );
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
          <h3 className="fp-card-title">
            <Building2 size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Real Estate
            Portfolio & Mortgages
          </h3>
          <div className="fp-form-row">
            <span className="fp-badge fp-badge--readonly">
              <ShieldCheck size={12} aria-hidden="true" /> Primary Residence Isolated from Rental NOI
            </span>
            {canEdit && (
              <>
                <button
                  type="button"
                  className="fp-btn"
                  disabled={busyAny}
                  onClick={() => {
                    setActionError(null);
                    setStatusMessage(null);
                    setPortalForm(null);
                    setPropertyForm(makeEmptyPropertyForm());
                    setPropertyFormOpenNonce((n) => n + 1);
                  }}
                >
                  <Plus size={13} aria-hidden="true" /> Add Property
                </button>
                <button
                  type="button"
                  className="fp-btn"
                  disabled={busyAny}
                  onClick={() => {
                    setActionError(null);
                    setStatusMessage(null);
                    setPropertyForm(null);
                    setPortalForm(makeEmptyPortalForm());
                    setPortalFormOpenNonce((n) => n + 1);
                  }}
                >
                  <Globe size={13} aria-hidden="true" /> Add Portal
                </button>
              </>
            )}
            {bridge.canMessage && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={busyChat}
                onClick={handleDiscuss}
              >
                <MessageSquare size={13} aria-hidden="true" /> Discuss Real Estate in Chat
              </button>
            )}
          </div>
        </div>

        <div className="fp-form-row" role="group" aria-label="Real Estate Period Selector">
          <span className="fp-kpi-sub">
            <Calendar size={12} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Period:
          </span>
          {periodChoices.map((p) => (
            <button
              key={p}
              type="button"
              disabled={busyAny}
              aria-pressed={activePeriod === p}
              className={`fp-btn fp-btn--xs ${activePeriod === p ? 'fp-btn--primary' : ''}`}
              onClick={() => handleSelectPeriod(p)}
            >
              {p}
            </button>
          ))}
        </div>

        <div className="fp-kpi-sub">
          Display {currency} • Period {activePeriod} • {formatFxPairLabel(currency, fx)} (as of{' '}
          {realEstate.fx_as_of || 'latest'}) • {s.primary_residence_count} primary residence
          {s.primary_residence_count === 1 ? '' : 's'} & {s.rental_count} rental propert
          {s.rental_count === 1 ? 'y' : 'ies'}
          {portals.length > 0 ? ` • ${portals.length} portal${portals.length === 1 ? '' : 's'}` : ''}
        </div>
        {statusMessage && (
          <div role="status" aria-live="polite" className="fp-alert">
            {statusMessage}
          </div>
        )}
        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError.message}
          </div>
        )}
      </div>

      {canEdit && propertyForm && (
        <form
          ref={propertyFormRef}
          className="fp-card"
          aria-label={propertyForm.isEdit ? 'Edit Property' : 'Add Property'}
          onSubmit={handleSaveProperty}
        >
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              {propertyForm.isEdit ? `Edit Property (${propertyForm.id})` : 'Add Property'}
            </h3>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={busyAny}
              onClick={() => setPropertyForm(null)}
            >
              <X size={12} aria-hidden="true" /> Cancel
            </button>
          </div>
          <div className="fp-form-row">
            <label style={{ ...FIELD_LABEL_STYLE, flex: '1 1 200px' }}>
              <span>Property Display Name</span>
              <input
                aria-label="Property Display Name"
                required
                className="fp-input"
                placeholder="e.g. 123 Oak St Rental"
                value={propertyForm.name}
                onChange={(e) => setPropertyForm({ ...propertyForm, name: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Property Slug</span>
              <input
                aria-label="Property Slug"
                readOnly={propertyForm.isEdit}
                className="fp-input"
                placeholder="Auto if blank"
                value={propertyForm.id}
                onChange={(e) => setPropertyForm({ ...propertyForm, id: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Property Role</span>
              <select
                aria-label="Property Role"
                className="fp-select"
                value={propertyForm.property_role}
                onChange={(e) => {
                  const nextRole = e.target.value;
                  setPropertyForm({
                    ...propertyForm,
                    property_role: nextRole,
                    ...(nextRole === 'primary_residence'
                      ? { pm_portal_id: '', property_manager: '', monthly_rent_target: '' }
                      : {}),
                  });
                }}
              >
                <option value="managed_rental">Managed Rental (PM)</option>
                <option value="self_managed_rental">Self-Managed Rental</option>
                <option value="primary_residence">Primary Residence</option>
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Country</span>
              <input
                aria-label="Property Country"
                className="fp-input"
                style={{ width: 64 }}
                maxLength={2}
                placeholder="US"
                value={propertyForm.country}
                onChange={(e) => setPropertyForm({ ...propertyForm, country: e.target.value.toUpperCase() })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Currency</span>
              <input
                aria-label="Property Currency"
                className="fp-input"
                style={{ width: 72 }}
                maxLength={3}
                placeholder="USD"
                value={propertyForm.currency}
                onChange={(e) => setPropertyForm({ ...propertyForm, currency: e.target.value.toUpperCase() })}
              />
            </label>
          </div>
          <div className="fp-form-row">
            <label style={FIELD_LABEL_STYLE}>
              <span>Estimated Value</span>
              <input
                aria-label="Estimated Value"
                type="number"
                step="0.01"
                min="0"
                className="fp-input"
                placeholder="Estimated Value"
                value={propertyForm.estimated_value}
                onChange={(e) => setPropertyForm({ ...propertyForm, estimated_value: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Valuation Date</span>
              <input
                aria-label="Valuation Date"
                type="date"
                className="fp-input"
                value={propertyForm.valuation_as_of}
                onChange={(e) => setPropertyForm({ ...propertyForm, valuation_as_of: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Acquisition Date</span>
              <input
                aria-label="Acquisition Date"
                type="date"
                className="fp-input"
                value={propertyForm.acquired_date}
                onChange={(e) => setPropertyForm({ ...propertyForm, acquired_date: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Purchase Price</span>
              <input
                aria-label="Purchase Price"
                type="number"
                step="0.01"
                min="0"
                className="fp-input"
                placeholder="Optional"
                value={propertyForm.purchase_price_local}
                onChange={(e) => setPropertyForm({ ...propertyForm, purchase_price_local: e.target.value })}
              />
            </label>
            {propertyForm.property_role !== 'primary_residence' && (
              <>
                <label style={FIELD_LABEL_STYLE}>
                  <span>Monthly Rent Target</span>
                  <input
                    aria-label="Monthly Rent Target"
                    type="number"
                    step="0.01"
                    min="0"
                    className="fp-input"
                    placeholder="Monthly Rent Target"
                    value={propertyForm.monthly_rent_target}
                    onChange={(e) =>
                      setPropertyForm({ ...propertyForm, monthly_rent_target: e.target.value })
                    }
                  />
                </label>
                <label style={FIELD_LABEL_STYLE}>
                  <span>Property Manager Portal</span>
                  <select
                    aria-label="Property Manager Portal"
                    className="fp-select"
                    value={propertyForm.pm_portal_id}
                    onChange={(e) => setPropertyForm({ ...propertyForm, pm_portal_id: e.target.value })}
                  >
                    <option value="">PM Portal: None / Unlinked</option>
                    {pmPortals.map((pt) => (
                      <option key={pt.id} value={pt.id}>
                        {pt.name} ({pt.platform || 'PM'})
                      </option>
                    ))}
                  </select>
                </label>
                <label style={FIELD_LABEL_STYLE}>
                  <span>Property Manager Label</span>
                  <input
                    aria-label="Property Manager Label"
                    className="fp-input"
                    placeholder="e.g. appfolio"
                    value={propertyForm.property_manager}
                    onChange={(e) => setPropertyForm({ ...propertyForm, property_manager: e.target.value })}
                  />
                </label>
              </>
            )}
          </div>
          <div className="fp-form-row">
            <label style={FIELD_LABEL_STYLE}>
              <span>Taxes & Insurance Paid By</span>
              <select
                aria-label="Taxes & Insurance Paid By"
                className="fp-select"
                value={propertyForm.tax_insurance_paid_by}
                onChange={(e) => setPropertyForm({ ...propertyForm, tax_insurance_paid_by: e.target.value })}
              >
                <option value="auto">Tax/Ins Paid By: Auto</option>
                <option value="escrow">Tax/Ins: Mortgage Escrow</option>
                <option value="property_manager">Tax/Ins: Property Manager</option>
                <option value="owner_direct">Tax/Ins: Owner Direct</option>
                <option value="mixed">Tax/Ins: Mixed (PM + Escrow/Direct)</option>
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Annual Property Tax (est.)</span>
              <input
                aria-label="Annual Property Tax"
                type="number"
                step="0.01"
                min="0"
                className="fp-input"
                placeholder="Annual Property Tax"
                value={propertyForm.annual_property_tax}
                onChange={(e) => setPropertyForm({ ...propertyForm, annual_property_tax: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Annual Insurance (est.)</span>
              <input
                aria-label="Annual Insurance"
                type="number"
                step="0.01"
                min="0"
                className="fp-input"
                placeholder="Annual Insurance"
                value={propertyForm.annual_insurance}
                onChange={(e) => setPropertyForm({ ...propertyForm, annual_insurance: e.target.value })}
              />
            </label>
          </div>
          <div className="fp-form-row">
            <label style={FIELD_LABEL_STYLE}>
              <span>HOA Paid By</span>
              <select
                aria-label="HOA Paid By"
                className="fp-select"
                value={propertyForm.hoa_paid_by}
                onChange={(e) => setPropertyForm({ ...propertyForm, hoa_paid_by: e.target.value })}
              >
                <option value="auto">HOA Paid By: Auto</option>
                <option value="owner_direct">HOA: Owner Direct (HOA Portal)</option>
                <option value="property_manager">HOA: Property Manager</option>
                <option value="escrow">HOA: Escrow</option>
                <option value="none">HOA: None (No HOA)</option>
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>HOA Billing Frequency</span>
              <select
                aria-label="HOA Billing Frequency"
                className="fp-select"
                value={propertyForm.hoa_billing_frequency}
                onChange={(e) => setPropertyForm({ ...propertyForm, hoa_billing_frequency: e.target.value })}
              >
                <option value="monthly">HOA Billing: Monthly</option>
                <option value="quarterly">HOA Billing: Quarterly</option>
                <option value="semi_annual">HOA Billing: Semi-Annual</option>
                <option value="annual">HOA Billing: Annual</option>
                <option value="none">HOA Billing: None</option>
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Monthly HOA Estimate</span>
              <input
                aria-label="Monthly HOA Estimate"
                type="number"
                step="0.01"
                min="0"
                className="fp-input"
                placeholder="Monthly HOA Equiv."
                value={propertyForm.monthly_hoa}
                onChange={(e) => setPropertyForm({ ...propertyForm, monthly_hoa: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>HOA Name</span>
              <input
                aria-label="HOA Name"
                className="fp-input"
                placeholder="Optional"
                value={propertyForm.hoa_name}
                onChange={(e) => setPropertyForm({ ...propertyForm, hoa_name: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>HOA Portal</span>
              <select
                aria-label="HOA Portal"
                className="fp-select"
                value={propertyForm.hoa_portal_id}
                onChange={(e) => setPropertyForm({ ...propertyForm, hoa_portal_id: e.target.value })}
              >
                <option value="">HOA Portal: None / Unlinked</option>
                {hoaPortals.map((pt) => (
                  <option key={pt.id} value={pt.id}>
                    {pt.name}
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="fp-form-row" style={{ alignItems: 'flex-end' }}>
            <label style={{ ...FIELD_LABEL_STYLE, flex: 1 }}>
              <span>Statement Match Aliases</span>
              <input
                aria-label="Statement Match Aliases"
                className="fp-input"
                placeholder="Comma-separated street/unit names for multi-property PDFs"
                value={propertyForm.statement_match_aliases}
                onChange={(e) =>
                  setPropertyForm({ ...propertyForm, statement_match_aliases: e.target.value })
                }
              />
            </label>
            <button type="submit" className="fp-btn fp-btn--primary" disabled={busyAny}>
              {busySave ? 'Saving...' : propertyForm.isEdit ? 'Save Property' : 'Create Property'}
            </button>
          </div>
        </form>
      )}

      {canEdit && portalForm && (
        <form
          ref={portalFormRef}
          className="fp-card"
          aria-label={portalForm.isEdit ? 'Edit Real Estate Portal' : 'Add Real Estate Portal'}
          onSubmit={handleSavePortal}
        >
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              {portalForm.isEdit ? `Edit Portal (${portalForm.id})` : 'Add Real Estate Portal (PM / Mortgage / HOA)'}
            </h3>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={busyAny}
              onClick={() => setPortalForm(null)}
            >
              <X size={12} aria-hidden="true" /> Cancel
            </button>
          </div>
          <div className="fp-form-row">
            <label style={{ ...FIELD_LABEL_STYLE, flex: '1 1 180px' }}>
              <span>Portal Name</span>
              <input
                aria-label="Portal Name"
                required
                className="fp-input"
                placeholder="e.g. Regional PM — Propertyware"
                value={portalForm.name}
                onChange={(e) => setPortalForm({ ...portalForm, name: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Portal Slug</span>
              <input
                aria-label="Portal Slug"
                readOnly={portalForm.isEdit}
                className="fp-input"
                placeholder="Auto if blank"
                value={portalForm.id}
                onChange={(e) => setPortalForm({ ...portalForm, id: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Portal Kind</span>
              <select
                aria-label="Portal Kind"
                className="fp-select"
                value={portalForm.portal_kind}
                onChange={(e) => {
                  const nextKind = e.target.value;
                  const nextPlatform =
                    nextKind === 'property_manager'
                      ? portalForm.platform || 'appfolio'
                      : nextKind === 'mortgage_servicer'
                        ? 'mortgage_servicer'
                        : nextKind === 'hoa'
                          ? 'hoa_portal'
                          : 'other';
                  const rentalIds = new Set(realEstate.rentals.map((r) => String(r.id)));
                  setPortalForm({
                    ...portalForm,
                    portal_kind: nextKind,
                    platform: nextPlatform,
                    parser_hint: defaultParserHintForKind(nextKind, nextPlatform),
                    linked_property_ids:
                      nextKind === 'property_manager'
                        ? portalForm.linked_property_ids.filter((id) => rentalIds.has(id))
                        : portalForm.linked_property_ids,
                  });
                }}
              >
                <option value="property_manager">Property Manager</option>
                <option value="mortgage_servicer">Mortgage Servicer</option>
                <option value="hoa">HOA Portal</option>
                <option value="tax_authority">Tax Authority</option>
                <option value="insurance">Insurance Portal</option>
                <option value="other">Other</option>
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Portal Platform</span>
              <select
                aria-label="Portal Platform"
                className="fp-select"
                value={portalForm.platform}
                onChange={(e) => {
                  const nextPlatform = e.target.value;
                  setPortalForm({
                    ...portalForm,
                    platform: nextPlatform,
                    parser_hint: defaultParserHintForKind(portalForm.portal_kind, nextPlatform),
                  });
                }}
              >
                <option value="appfolio">AppFolio</option>
                <option value="propertyware">Propertyware</option>
                <option value="mortgage_servicer">Mortgage Servicer</option>
                <option value="hoa_portal">HOA Web Portal</option>
                <option value="other">Other</option>
                {portalForm.platform &&
                  !['appfolio', 'propertyware', 'mortgage_servicer', 'hoa_portal', 'other'].includes(
                    portalForm.platform,
                  ) && <option value={portalForm.platform}>{portalForm.platform}</option>}
              </select>
            </label>
          </div>
          <div className="fp-form-row" style={{ alignItems: 'flex-end' }}>
            <label style={{ ...FIELD_LABEL_STYLE, flex: '1 1 260px' }}>
              <span>Portal Login URL</span>
              <input
                aria-label="Portal Login URL"
                required
                className="fp-input"
                placeholder="https://..."
                value={portalForm.portal_url}
                onChange={(e) => setPortalForm({ ...portalForm, portal_url: e.target.value })}
              />
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Country Group</span>
              <select
                aria-label="Portal Country Group"
                className="fp-select"
                value={portalForm.country_group}
                onChange={(e) =>
                  setPortalForm({
                    ...portalForm,
                    country_group: e.target.value,
                    require_vpn_match: e.target.value !== 'GLOBAL',
                  })
                }
              >
                <option value="US">Country: US</option>
                <option value="ES">Country: ES</option>
                <option value="EU">Country: EU</option>
                <option value="GLOBAL">Country: GLOBAL</option>
                {portalForm.country_group &&
                  !['US', 'ES', 'EU', 'GLOBAL'].includes(portalForm.country_group) && (
                    <option value={portalForm.country_group}>Country: {portalForm.country_group}</option>
                  )}
              </select>
            </label>
            <label style={FIELD_LABEL_STYLE}>
              <span>Parser Hint</span>
              <select
                aria-label="Portal Parser Hint"
                className="fp-select"
                value={portalForm.parser_hint}
                onChange={(e) => setPortalForm({ ...portalForm, parser_hint: e.target.value })}
              >
                <option value="auto">Parser: Auto</option>
                <option value="appfolio_pdf">AppFolio Owner PDF / CSV</option>
                <option value="propertyware_pdf">Propertyware Owner PDF / CSV</option>
                <option value="mortgage_pdf">Mortgage PDF / Payment CSV</option>
                <option value="hoa_statement">HOA Statement PDF / CSV</option>
                <option value="tax_doc_pdf">Tax Forms (1098 / 1099)</option>
              </select>
            </label>
            <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <input
                type="checkbox"
                checked={portalForm.require_vpn_match}
                disabled={portalForm.country_group === 'GLOBAL'}
                onChange={(e) => setPortalForm({ ...portalForm, require_vpn_match: e.target.checked })}
              />
              VPN match
            </label>
          </div>
          {(portalForm.portal_kind === 'property_manager' || portalForm.portal_kind === 'hoa') && (() => {
            const linkableProps =
              portalForm.portal_kind === 'property_manager'
                ? allPropertiesList.filter((prop) => prop.role !== 'primary_residence')
                : allPropertiesList;
            if (linkableProps.length === 0) return null;
            return (
              <div className="fp-form-row" role="group" aria-label="Linked Properties">
                <span className="fp-kpi-sub">Linked Properties (supports 1-to-many):</span>
                {linkableProps.map((prop) => {
                  const checked = portalForm.linked_property_ids.includes(prop.id);
                  return (
                    <label
                      key={prop.id}
                      className="fp-badge"
                      style={{ cursor: 'pointer', userSelect: 'none' }}
                    >
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(e) => {
                          const next = e.target.checked
                            ? Array.from(new Set([...portalForm.linked_property_ids, prop.id]))
                            : portalForm.linked_property_ids.filter((id) => id !== prop.id);
                          setPortalForm({ ...portalForm, linked_property_ids: next });
                        }}
                      />
                      {prop.name}
                    </label>
                  );
                })}
              </div>
            );
          })()}
          <div className="fp-form-row" style={{ alignItems: 'flex-end' }}>
            <label style={{ ...FIELD_LABEL_STYLE, flex: 1 }}>
              <span>Portal Notes</span>
              <input
                aria-label="Portal Notes"
                className="fp-input"
                placeholder="Optional notes (e.g. Download Owner Statement PDFs + CSV yearly ledger)"
                value={portalForm.notes}
                onChange={(e) => setPortalForm({ ...portalForm, notes: e.target.value })}
              />
            </label>
            <button type="submit" className="fp-btn fp-btn--primary" disabled={busyAny}>
              {busySave ? 'Saving...' : portalForm.isEdit ? 'Save Portal' : 'Create Portal'}
            </button>
          </div>
        </form>
      )}

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Total Real Estate Value</div>
          <div className="fp-kpi-value">{formatMoney(s.total_real_estate_value_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {s.primary_residence_count} primary • {s.rental_count} rental
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Total Mortgage Debt</div>
          <div className="fp-kpi-value">{formatMoney(s.total_mortgage_debt_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            Rental debt service: {formatMoney(s.rental_annual_debt_service_usd, currency, fx)}/yr
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Primary Residence Equity</div>
          <div className="fp-kpi-value">{formatMoney(s.primary_residence_equity_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Excluded from rental NOI & Cap Rate</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Rental Equity</div>
          <div className="fp-kpi-value">{formatMoney(s.rental_equity_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {s.rental_count} income-producing asset{s.rental_count === 1 ? '' : 's'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">
            Rental Annual NOI & Cap Rate{activePeriod !== 'TTM' ? ` (${activePeriod} annualized)` : ''}
          </div>
          <div className="fp-kpi-value" style={{ color: 'var(--fp-success)' }}>
            {formatMoney(s.rental_annual_noi_usd, currency, fx)}
          </div>
          <div className="fp-kpi-sub">Portfolio Cap Rate: {fmtPct(s.portfolio_cap_rate_pct, 2)}</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">
            Rental Net Cash Flow & ROE{activePeriod !== 'TTM' ? ` (${activePeriod} annualized)` : ''}
          </div>
          <div
            className="fp-kpi-value"
            style={{
              color: s.rental_annual_net_cashflow_usd >= 0 ? 'var(--fp-success)' : 'var(--fp-danger)',
            }}
          >
            {formatMoney(s.rental_annual_net_cashflow_usd, currency, fx)}
          </div>
          <div className="fp-kpi-sub">
            Portfolio ROE: {fmtPct(s.portfolio_roe_pct, 2)}
            {s.portfolio_total_return_roe_pct !== null &&
              s.portfolio_total_return_roe_pct !== undefined &&
              (s.rental_annual_principal_paydown_usd ?? 0) > 0 && (
                <> • Total Return ROE: {fmtPct(s.portfolio_total_return_roe_pct, 2)}</>
              )}
          </div>
        </div>
      </div>

      {portfolioAnnualHistory.length >= 2 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Multi-Year Rental Portfolio Performance ({currency})</h3>
            <span className="fp-kpi-sub">Calendar-year actuals (never extrapolated)</span>
          </div>
          <div style={{ width: '100%', height: 210 }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={annualChartData}>
                <CartesianGrid strokeDasharray="3 3" stroke="var(--fp-border)" />
                <XAxis dataKey="year" tick={{ fontSize: 11 }} />
                <YAxis tick={{ fontSize: 11 }} tickFormatter={(v) => formatCompactCurrency(Number(v) || 0, currency)} />
                <Tooltip
                  itemSorter={keepSeriesOrder}
                  formatter={(value: unknown) =>
                    formatSignedCurrency(Number(value) || 0, currency, 0)
                  }
                />
                <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                <Bar dataKey="Rent" fill="#0d9488" />
                <Bar dataKey="NOI" fill="#2563eb" />
                <Bar dataKey="Net CF" fill="#16a34a" />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      {realEstate.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Real Estate
            Notes
          </strong>
          {realEstate.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      {(portals.length > 0 || canEdit) && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              <Globe size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Real Estate Portals
              ({portals.length})
            </h3>
            <span className="fp-kpi-sub">
              Property Managers (AppFolio / Propertyware), Mortgage Servicers & HOA Websites
            </span>
          </div>

          {portals.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No real estate portals saved yet. Click <strong>Add Portal</strong> above to save Property
              Manager (1-to-many properties), Mortgage Servicer, or HOA login URLs privately in your local
              ledger.
            </p>
          ) : (
            <div className="fp-table-wrap">
              <table className="fp-table">
                <thead>
                  <tr>
                    <th>Portal</th>
                    <th>Type / Platform</th>
                    <th>Linked Properties</th>
                    <th>VPN / Sync</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {portals.map((pt) => {
                    const isDeleting = confirmDelete?.kind === 'portal' && confirmDelete.id === pt.id;
                    return (
                      <tr key={pt.id}>
                        <td>
                          <strong>{pt.name}</strong>
                          <div className="fp-kpi-sub">
                            <code>imports/manual/{pt.id}/</code>
                          </div>
                        </td>
                        <td>
                          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                            <span className="fp-badge">
                              {PORTAL_KIND_LABELS[pt.portal_kind] || pt.portal_kind}
                            </span>
                            {pt.platform && <span className="fp-badge fp-badge--readonly">{pt.platform}</span>}
                          </div>
                        </td>
                        <td>
                          {pt.linked_property_names.length > 0 ? (
                            <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                              {pt.linked_property_names.length >= 2 && (
                                <span className="fp-badge fp-badge--ok">
                                  {pt.linked_property_names.length} properties
                                </span>
                              )}
                              {pt.linked_property_names.map((nm, idx) => (
                                <span key={pt.linked_property_ids[idx] ?? `${idx}-${nm}`} className="fp-badge">
                                  {nm}
                                </span>
                              ))}
                            </div>
                          ) : (
                            <span className="fp-kpi-sub">Unlinked</span>
                          )}
                        </td>
                        <td>
                          <span className="fp-badge">{pt.country_group}</span>{' '}
                          <span className="fp-kpi-sub">
                            {pt.last_synced_at ? pt.last_synced_at.slice(0, 10) : 'Never synced'}
                          </span>
                        </td>
                        <td>
                          {canEdit && isDeleting ? (
                            <div className="fp-controls">
                              <span id={confirmDescId} className="fp-sr-only">
                                Confirm deletion of {confirmDelete.label}
                              </span>
                              <button
                                type="button"
                                className="fp-btn fp-btn--danger fp-btn--xs"
                                disabled={busyAny}
                                aria-describedby={confirmDescId}
                                onClick={handleConfirmDelete}
                              >
                                Confirm Delete
                              </button>
                              <button
                                type="button"
                                className="fp-btn fp-btn--xs"
                                disabled={busyAny}
                                aria-describedby={confirmDescId}
                                onClick={() => setConfirmDelete(null)}
                              >
                                Cancel
                              </button>
                            </div>
                          ) : (
                            <div className="fp-controls" style={{ flexWrap: 'wrap' }}>
                              {bridge.canOpenLinks && (
                                <button
                                  type="button"
                                  className="fp-btn fp-btn--xs"
                                  aria-label={`Open portal ${pt.name}`}
                                  onClick={() => handleOpenLink(pt.portal_url)}
                                >
                                  <ExternalLink size={11} aria-hidden="true" /> Open
                                </button>
                              )}
                              {bridge.canMessage && (
                                <button
                                  type="button"
                                  className="fp-btn fp-btn--xs fp-btn--primary"
                                  disabled={busyChat}
                                  aria-label={`Sync statements from ${pt.name}`}
                                  onClick={() => handleSyncPortalInChat(pt)}
                                >
                                  <RefreshCw size={11} aria-hidden="true" /> Sync Statements
                                </button>
                              )}
                              {canEdit && (
                                <>
                                  <button
                                    type="button"
                                    className="fp-btn fp-btn--xs"
                                    disabled={busyAny}
                                    aria-label={`Edit portal ${pt.name}`}
                                    onClick={() => openEditPortal(pt)}
                                  >
                                    <Pencil size={11} aria-hidden="true" /> Edit
                                  </button>
                                  <button
                                    type="button"
                                    className="fp-btn fp-btn--xs"
                                    disabled={busyAny}
                                    aria-label={`Delete portal ${pt.name}`}
                                    onClick={() =>
                                      setConfirmDelete({
                                        kind: 'portal',
                                        id: pt.id,
                                        label: `portal '${pt.name}'`,
                                      })
                                    }
                                  >
                                    <Trash2 size={11} aria-hidden="true" />
                                  </button>
                                </>
                              )}
                            </div>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Home size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Primary Residence
            ({realEstate.primary_residences.length})
          </h3>
          <span className="fp-badge fp-badge--readonly">Primary Residence — Excluded from Rental NOI</span>
        </div>

        {realEstate.primary_residences.length === 0 ? (
          <p className="fp-muted" style={{ margin: 0 }}>
            No primary residence recorded in the local ledger.
          </p>
        ) : (
          <div className="fp-property-list">
            {realEstate.primary_residences.map((home) => {
              const homeId = String(home.id);
              const isDeletingHome = confirmDelete?.kind === 'property' && String(confirmDelete.id) === homeId;
              return (
                <div key={homeId} className="fp-alert fp-property-card" style={{ gap: 8 }}>
                  <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
                    <strong>{home.name}</strong>
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', alignItems: 'center' }}>
                      <span className="fp-badge">{home.country}</span>
                      <span className="fp-badge">{home.currency}</span>
                      {canEdit && !isDeletingHome && (
                        <>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Edit property ${home.name}`}
                            onClick={() => openEditProperty(home)}
                          >
                            <Pencil size={10} aria-hidden="true" /> Edit
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Add mortgage for ${home.name}`}
                            onClick={() => {
                              setActionError(null);
                              setStatusMessage(null);
                              setLedgerForm(null);
                              setMortgageForm(makeEmptyMortgageForm(homeId, home.currency));
                            }}
                          >
                            <Plus size={10} aria-hidden="true" /> Mortgage
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Delete property ${home.name}`}
                            onClick={() =>
                              setConfirmDelete({
                                kind: 'property',
                                id: homeId,
                                label: `property '${home.name}'`,
                              })
                            }
                          >
                            <Trash2 size={10} aria-hidden="true" />
                          </button>
                        </>
                      )}
                      {canEdit && isDeletingHome && (
                        <>
                          <span id={confirmDescId} className="fp-sr-only">
                            Confirm deletion of {confirmDelete.label}
                          </span>
                          <button
                            type="button"
                            className="fp-btn fp-btn--danger fp-btn--xs"
                            disabled={busyAny}
                            aria-describedby={confirmDescId}
                            onClick={handleConfirmDelete}
                          >
                            Confirm Delete
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-describedby={confirmDescId}
                            onClick={() => setConfirmDelete(null)}
                          >
                            Cancel
                          </button>
                        </>
                      )}
                    </div>
                  </div>

                  <div className="fp-grid">
                    <div>
                      <div className="fp-kpi-sub">Estimated Value</div>
                      <strong>{formatMoney(home.estimated_value_usd, currency, fx)}</strong>
                      {home.currency.toUpperCase() !== currency && (
                        <div className="fp-kpi-sub">
                          ({formatLocalAmount(home.estimated_value_local, home.currency, 0)})
                        </div>
                      )}
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Mortgage Balance</div>
                      <strong>{formatMoney(home.mortgage_balance_usd, currency, fx)}</strong>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Home Equity</div>
                      <strong style={{ color: 'var(--fp-success)' }}>
                        {formatMoney(home.equity_usd, currency, fx)}
                      </strong>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">LTV / Carrying Cost</div>
                      <strong>{fmtPct(home.ltv_pct)}</strong>
                      <div className="fp-kpi-sub">
                        {formatMoney(home.annual_carrying_cost_usd, currency, fx)}/yr
                      </div>
                    </div>
                  </div>

                  {renderInlineMortgageForm(homeId)}

                  {home.mortgages.length > 0 &&
                    renderMortgageTable(
                      homeId,
                      home.mortgages,
                      home.mortgages.some(
                        (m) => (m.monthly_escrow_usd ?? 0) > 0 || (m.monthly_escrow_local ?? 0) > 0,
                      ),
                    )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Rental Properties ({realEstate.rentals.length})</h3>
          <span className="fp-kpi-sub">
            Managed (AppFolio / Propertyware) & Self-Managed Income Properties
          </span>
        </div>

        {realEstate.rentals.length === 0 ? (
          <p className="fp-muted" style={{ margin: 0 }}>
            No rental properties configured yet. Click <strong>Add Property</strong> above or ingest
            AppFolio / Propertyware owner PDFs.
          </p>
        ) : (
          <div className="fp-property-list">
            {realEstate.rentals.map((rental) => {
              const rentalId = String(rental.id);
              const isManaged = rental.property_role === 'managed_rental';
              const isEstimated = rental.cashflow_basis.toLowerCase() === 'estimated_targets';
              const isDeletingRental =
                confirmDelete?.kind === 'property' && String(confirmDelete.id) === rentalId;
              const eb = rental.expense_breakdown;
              const cs = rental.cost_sources;
              const annualHist = rental.annual_history ?? [];
              const ledgerItems = rental.recent_ledger_entries ?? [];
              const recon = rental.bank_reconciliation;

              return (
                <div key={rentalId} className="fp-alert fp-property-card" style={{ gap: 10 }}>
                  <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
                    <div>
                      <strong>{rental.name}</strong>{' '}
                      <span className="fp-kpi-sub">
                        ({rental.country} • {rental.currency})
                      </span>
                    </div>
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', alignItems: 'center' }}>
                      <span className={`fp-badge ${isManaged ? 'fp-badge--readonly' : ''}`}>
                        {isManaged
                          ? `Managed (${rental.property_manager || 'AppFolio / Propertyware'})`
                          : 'Self-Managed'}
                      </span>
                      {rental.pm_portal_name && (
                        <span className="fp-badge">PM: {rental.pm_portal_name}</span>
                      )}
                      <span className={`fp-badge ${isEstimated ? 'fp-badge--warn' : 'fp-badge--ok'}`}>
                        {formatBasisLabel(rental.cashflow_basis)}
                        {rental.months_observed > 0 ? ` (${rental.months_observed}m)` : ''}
                      </span>
                      {rental.hoa_name && <span className="fp-badge">HOA: {rental.hoa_name}</span>}
                    </div>
                  </div>

                  {canEdit && (
                    <div className="fp-controls" style={{ flexWrap: 'wrap' }}>
                      {!isDeletingRental ? (
                        <>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Edit property ${rental.name}`}
                            onClick={() => openEditProperty(rental)}
                          >
                            <Pencil size={10} aria-hidden="true" /> Edit Property
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Add mortgage for ${rental.name}`}
                            onClick={() => {
                              setActionError(null);
                              setStatusMessage(null);
                              setLedgerForm(null);
                              setMortgageForm(makeEmptyMortgageForm(rentalId, rental.currency));
                            }}
                          >
                            <Plus size={10} aria-hidden="true" /> Add Mortgage
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Add HOA or expense for ${rental.name}`}
                            onClick={() => {
                              setActionError(null);
                              setStatusMessage(null);
                              setMortgageForm(null);
                              setLedgerForm(makeEmptyLedgerForm(rentalId, rental.currency));
                            }}
                          >
                            <Receipt size={10} aria-hidden="true" /> Add HOA / Expense
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Mark ${rental.name} as sold`}
                            title="Remove from Net Worth and rental analytics, but keep its history"
                            onClick={() => void handleSetPropertySold(rental, true)}
                          >
                            <Archive size={10} aria-hidden="true" /> Mark as sold
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-label={`Delete property ${rental.name}`}
                            onClick={() =>
                              setConfirmDelete({
                                kind: 'property',
                                id: rentalId,
                                label: `property '${rental.name}'`,
                              })
                            }
                          >
                            <Trash2 size={10} aria-hidden="true" /> Delete
                          </button>
                        </>
                      ) : (
                        <>
                          <span id={confirmDescId} className="fp-kpi-sub">
                            Delete {confirmDelete.label} & cascaded records? This also returns its linked bank
                            transactions to personal spending. If you sold it, use Mark as sold instead.
                          </span>
                          <button
                            type="button"
                            className="fp-btn fp-btn--danger fp-btn--xs"
                            disabled={busyAny}
                            aria-describedby={confirmDescId}
                            onClick={handleConfirmDelete}
                          >
                            Confirm Delete
                          </button>
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={busyAny}
                            aria-describedby={confirmDescId}
                            onClick={() => setConfirmDelete(null)}
                          >
                            Cancel
                          </button>
                        </>
                      )}
                    </div>
                  )}

                  <div className="fp-grid">
                    <div>
                      <div className="fp-kpi-sub">Value / Equity</div>
                      <strong>{formatMoney(rental.estimated_value_usd, currency, fx)}</strong>
                      <div className="fp-kpi-sub">
                        Eq. {formatMoney(rental.equity_usd, currency, fx)} • LTV {fmtPct(rental.ltv_pct)}
                      </div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Annual NOI</div>
                      <strong style={{ color: 'var(--fp-success)' }}>
                        {formatMoney(rental.annual_noi_usd, currency, fx)}
                      </strong>
                      <div className="fp-kpi-sub">Cap Rate {fmtPct(rental.cap_rate_pct, 2)}</div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">Annual Net Cash Flow</div>
                      <strong
                        style={{
                          color:
                            rental.annual_net_cashflow_usd >= 0 ? 'var(--fp-success)' : 'var(--fp-danger)',
                        }}
                      >
                        {formatMoney(rental.annual_net_cashflow_usd, currency, fx)}
                      </strong>
                      <div className="fp-kpi-sub">
                        ROE {fmtPct(rental.cash_on_equity_roe_pct, 2)}
                        {rental.total_return_roe_pct !== null &&
                          rental.total_return_roe_pct !== undefined &&
                          (rental.annual_mortgage_principal_usd ?? 0) > 0 && (
                            <> • Tot {fmtPct(rental.total_return_roe_pct, 2)}</>
                          )}
                      </div>
                    </div>
                    <div>
                      <div className="fp-kpi-sub">DSCR</div>
                      <strong style={{ color: dscrColor(rental.dscr) }}>
                        {rental.dscr !== null ? `${rental.dscr.toFixed(2)}x` : 'Free & Clear'}
                      </strong>
                      <div className="fp-kpi-sub">
                        Debt Svc {formatMoney(rental.annual_debt_service_usd, currency, fx)}/yr
                      </div>
                    </div>
                  </div>

                  <div className="fp-kpi-sub">
                    Gross Rent {formatMoney(rental.annual_gross_rent_usd, currency, fx)} • OpEx{' '}
                    {formatMoney(rental.annual_operating_expenses_usd, currency, fx)} • CapEx{' '}
                    {formatMoney(rental.annual_capex_usd, currency, fx)}
                    {(rental.annual_mortgage_principal_usd ?? 0) > 0 && (
                      <>
                        {' '}
                        • Principal Paydown{' '}
                        {formatMoney(rental.annual_mortgage_principal_usd ?? 0, currency, fx)}/yr
                      </>
                    )}
                  </div>

                  {eb && cs && (
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        gap: 6,
                        fontSize: 11,
                      }}
                    >
                      {eb.vacancy_loss_usd > 0 && (
                        <span className="fp-badge">
                          Vacancy: {formatMoney(eb.vacancy_loss_usd, currency, fx)}
                        </span>
                      )}
                      <span className="fp-badge">
                        PM Mgmt/Rep/Util:{' '}
                        {formatMoney(
                          eb.management_fee_usd + eb.repairs_usd + eb.utilities_other_usd,
                          currency,
                          fx,
                        )}
                      </span>
                      <span className="fp-badge">
                        Tax & Ins: {formatMoney(eb.taxes_insurance_usd, currency, fx)} (
                        {formatBasisLabel(cs.tax_insurance_basis)})
                      </span>
                      <span className="fp-badge">
                        HOA: {formatMoney(eb.hoa_usd, currency, fx)} ({formatBasisLabel(cs.hoa_basis)})
                      </span>
                      <span className="fp-badge">
                        P&I: {formatMoney(eb.debt_service_pi_usd, currency, fx)} (
                        {formatBasisLabel(cs.debt_service_basis)})
                      </span>
                    </div>
                  )}

                  {recon && (
                    <div className="fp-kpi-sub" style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
                      <span className={`fp-badge ${recon.reconciled ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                        {recon.reconciled ? 'Bank Cross-Check OK' : 'Bank Cross-Check Variance'} (
                        {recon.tagged_tx_count} txs)
                      </span>
                      <span>
                        {recon.draw_variance_usd !== null && (
                          <>
                            Bank Draws {formatMoney(recon.bank_rent_inflows_usd, currency, fx)} vs PM{' '}
                            {formatMoney(recon.pm_owner_draws_usd, currency, fx)}
                          </>
                        )}
                        {recon.draw_variance_usd !== null && recon.outflow_variance_usd !== null && ' • '}
                        {recon.outflow_variance_usd !== null && (
                          <>
                            Bank Outflows {formatMoney(recon.bank_expense_outflows_usd, currency, fx)} vs Ledger{' '}
                            {formatMoney(recon.ledger_outflows_usd, currency, fx)}
                          </>
                        )}
                      </span>
                    </div>
                  )}

                  {renderInlineMortgageForm(rentalId)}

                  {canEdit && ledgerForm && ledgerForm.property_id === rentalId && (
                    <form
                      className="fp-card"
                      aria-label="Add HOA or Property Expense Entry"
                      onSubmit={handleSaveLedgerEntry}
                    >
                      <div className="fp-card-header">
                        <strong>Add HOA / Mortgage / Direct Property Entry</strong>
                        <button
                          type="button"
                          className="fp-btn fp-btn--xs"
                          disabled={busyAny}
                          onClick={() => setLedgerForm(null)}
                        >
                          <X size={11} aria-hidden="true" /> Cancel
                        </button>
                      </div>
                      <div className="fp-form-row">
                        <label style={FIELD_LABEL_STYLE}>
                          <span>Entry Date</span>
                          <input
                            aria-label="Entry Date"
                            type="date"
                            required
                            className="fp-input"
                            value={ledgerForm.entry_date}
                            onChange={(e) => setLedgerForm({ ...ledgerForm, entry_date: e.target.value })}
                          />
                        </label>
                        <label style={FIELD_LABEL_STYLE}>
                          <span>Entry Type</span>
                          <select
                            aria-label="Entry Type"
                            className="fp-select"
                            value={ledgerForm.entry_type}
                            onChange={(e) => {
                              const nextType = e.target.value;
                              const autoMtgId =
                                nextType === 'mortgage_payment' && rental.mortgages.length === 1
                                  ? String(rental.mortgages[0].id)
                                  : '';
                              setLedgerForm({
                                ...ledgerForm,
                                entry_type: nextType,
                                ...(nextType === 'mortgage_payment'
                                  ? { mortgage_id: ledgerForm.mortgage_id || autoMtgId }
                                  : {
                                      mortgage_id: '',
                                      principal_amount: '',
                                      interest_amount: '',
                                      escrow_amount: '',
                                      fee_amount: '',
                                    }),
                              });
                            }}
                          >
                            {Object.entries(ENTRY_TYPE_LABELS).map(([k, lbl]) => (
                              <option key={k} value={k}>
                                {lbl}
                              </option>
                            ))}
                          </select>
                        </label>
                        {ledgerForm.entry_type === 'mortgage_payment' && rental.mortgages.length > 0 && (
                          <label style={FIELD_LABEL_STYLE}>
                            <span>Linked Mortgage</span>
                            <select
                              aria-label="Linked Mortgage"
                              className="fp-select"
                              value={ledgerForm.mortgage_id}
                              onChange={(e) =>
                                setLedgerForm({ ...ledgerForm, mortgage_id: e.target.value })
                              }
                            >
                              <option value="">Select Mortgage (opt)</option>
                              {rental.mortgages.map((m) => (
                                <option key={String(m.id)} value={String(m.id)}>
                                  {m.servicer || m.id} {m.loan_suffix || ''}
                                </option>
                              ))}
                            </select>
                          </label>
                        )}
                        <label style={FIELD_LABEL_STYLE}>
                          <span>Currency</span>
                          <input
                            aria-label="Entry Currency"
                            className="fp-input"
                            style={{ width: 72 }}
                            maxLength={3}
                            value={ledgerForm.currency}
                            onChange={(e) =>
                              setLedgerForm({ ...ledgerForm, currency: e.target.value.toUpperCase() })
                            }
                          />
                        </label>
                        <label style={FIELD_LABEL_STYLE}>
                          <span>Total Amount</span>
                          <input
                            aria-label="Total Amount"
                            type="number"
                            step="0.01"
                            min="0.01"
                            required
                            className="fp-input"
                            placeholder="Total Amount"
                            value={ledgerForm.amount_total}
                            onChange={(e) => setLedgerForm({ ...ledgerForm, amount_total: e.target.value })}
                          />
                        </label>
                      </div>
                      {ledgerForm.entry_type === 'mortgage_payment' && (
                        <div className="fp-form-row">
                          <label style={FIELD_LABEL_STYLE}>
                            <span>Principal</span>
                            <input
                              aria-label="Principal Amount"
                              type="number"
                              step="0.01"
                              min="0"
                              className="fp-input"
                              placeholder="Principal"
                              value={ledgerForm.principal_amount}
                              onChange={(e) =>
                                setLedgerForm({ ...ledgerForm, principal_amount: e.target.value })
                              }
                            />
                          </label>
                          <label style={FIELD_LABEL_STYLE}>
                            <span>Interest</span>
                            <input
                              aria-label="Interest Amount"
                              type="number"
                              step="0.01"
                              min="0"
                              className="fp-input"
                              placeholder="Interest"
                              value={ledgerForm.interest_amount}
                              onChange={(e) =>
                                setLedgerForm({ ...ledgerForm, interest_amount: e.target.value })
                              }
                            />
                          </label>
                          <label style={FIELD_LABEL_STYLE}>
                            <span>Escrow</span>
                            <input
                              aria-label="Escrow Amount"
                              type="number"
                              step="0.01"
                              min="0"
                              className="fp-input"
                              placeholder="Escrow"
                              value={ledgerForm.escrow_amount}
                              onChange={(e) =>
                                setLedgerForm({ ...ledgerForm, escrow_amount: e.target.value })
                              }
                            />
                          </label>
                          <label style={FIELD_LABEL_STYLE}>
                            <span>Fees</span>
                            <input
                              aria-label="Fee Amount"
                              type="number"
                              step="0.01"
                              min="0"
                              className="fp-input"
                              placeholder="Fees"
                              value={ledgerForm.fee_amount}
                              onChange={(e) =>
                                setLedgerForm({ ...ledgerForm, fee_amount: e.target.value })
                              }
                            />
                          </label>
                        </div>
                      )}
                      <div className="fp-form-row" style={{ alignItems: 'flex-end' }}>
                        <label style={FIELD_LABEL_STYLE}>
                          <span>Payee</span>
                          <input
                            aria-label="Payee"
                            className="fp-input"
                            placeholder="e.g. Oakridge HOA"
                            value={ledgerForm.payee}
                            onChange={(e) => setLedgerForm({ ...ledgerForm, payee: e.target.value })}
                          />
                        </label>
                        <label style={{ ...FIELD_LABEL_STYLE, flex: 1 }}>
                          <span>Description</span>
                          <input
                            aria-label="Entry Description"
                            className="fp-input"
                            placeholder="e.g. Q1 HOA Dues"
                            value={ledgerForm.description}
                            onChange={(e) => setLedgerForm({ ...ledgerForm, description: e.target.value })}
                          />
                        </label>
                        <button type="submit" className="fp-btn fp-btn--primary" disabled={busyAny}>
                          {busySave ? 'Saving...' : 'Record Entry'}
                        </button>
                      </div>
                    </form>
                  )}

                  {rental.mortgages.length > 0 && renderMortgageTable(rentalId, rental.mortgages, true)}

                  {annualHist.length > 0 && (
                    <div className="fp-table-wrap">
                      <div className="fp-kpi-sub" style={{ marginBottom: 4 }}>
                        <strong>Annual History (Schedule E Summary)</strong>
                      </div>
                      <table className="fp-table">
                        <thead>
                          <tr>
                            <th>Year</th>
                            <th className="num">Mo</th>
                            <th className="num">Rent</th>
                            <th className="num">OpEx</th>
                            <th className="num">NOI</th>
                            <th className="num">Mtg Int</th>
                            <th className="num">Net CF</th>
                          </tr>
                        </thead>
                        <tbody>
                          {annualHist.map((yr) => (
                            <tr key={`${rentalId}-yr-${yr.year}`}>
                              <td><strong>{yr.year}</strong></td>
                              <td className="num">{yr.months_observed}</td>
                              <td className="num">{formatMoney(yr.gross_rent_usd, currency, fx)}</td>
                              <td className="num">{formatMoney(yr.operating_expenses_usd, currency, fx)}</td>
                              <td className="num">{formatMoney(yr.noi_usd, currency, fx)}</td>
                              <td className="num">{formatMoney(yr.mortgage_interest_usd, currency, fx)}</td>
                              <td className="num">{formatMoney(yr.net_cashflow_usd, currency, fx)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {rental.recent_statements.length > 0 && (
                    <div className="fp-table-wrap">
                      <table className="fp-table">
                        <thead>
                          <tr>
                            <th>Month</th>
                            <th className="num">Rent ({currency})</th>
                            <th className="num">NOI ({currency})</th>
                            <th className="num">Net CF ({currency})</th>
                            <th>Checksum / Source</th>
                          </tr>
                        </thead>
                        <tbody>
                          {rental.recent_statements.map((stmt, idx) => (
                            <tr key={`${rental.id}-${stmt.month}-${stmt.source_document_id ?? idx}`}>
                              <td className="fp-muted">{stmt.month}</td>
                              <td className="num">{formatMoney(stmt.gross_rent, currency, fx)}</td>
                              <td className="num">{formatMoney(stmt.noi, currency, fx)}</td>
                              <td className="num">{formatMoney(stmt.net_cashflow, currency, fx)}</td>
                              <td className="fp-cell-wrap">
                                <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                                  {stmt.checksum_verified === true && (
                                    <span className="fp-badge fp-badge--ok">
                                      <CheckCircle2 size={11} aria-hidden="true" /> Checksum OK
                                    </span>
                                  )}
                                  {stmt.checksum_verified === false && (
                                    <span className="fp-badge fp-badge--warn">
                                      <AlertTriangle size={11} aria-hidden="true" /> Checksum Mismatch
                                    </span>
                                  )}
                                  {stmt.source_url && bridge.canOpenLinks ? (
                                    <button
                                      type="button"
                                      className="fp-btn fp-btn--xs"
                                      onClick={() => handleOpenLink(stmt.source_url!)}
                                    >
                                      <ExternalLink size={11} aria-hidden="true" />{' '}
                                      {stmt.filename || 'Source PDF'}
                                    </button>
                                  ) : (
                                    <span className="fp-kpi-sub">{stmt.filename || stmt.source}</span>
                                  )}
                                </div>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}

                  {ledgerItems.length > 0 && (
                    <div className="fp-table-wrap">
                      <div className="fp-kpi-sub" style={{ marginBottom: 4 }}>
                        <strong>
                          Mortgage, HOA & Direct Payment Ledger ({rental.ledger_entries_total_count ?? ledgerItems.length})
                        </strong>
                      </div>
                      <table className="fp-table">
                        <thead>
                          <tr>
                            <th>Date</th>
                            <th>Type</th>
                            <th className="num">Amount ({currency})</th>
                            <th>Details</th>
                            {canEdit && <th>Actions</th>}
                          </tr>
                        </thead>
                        <tbody>
                          {ledgerItems.map((entry) => {
                            const isDeletingEntry =
                              confirmDelete?.kind === 'ledger' && Number(confirmDelete.id) === entry.id;
                            return (
                              <tr key={`led-${entry.id}`}>
                                <td className="fp-muted">{entry.entry_date}</td>
                                <td>
                                  <span className="fp-badge">
                                    {ENTRY_TYPE_LABELS[entry.entry_type] || entry.entry_type}
                                  </span>
                                </td>
                                <td className="num">{formatMoney(entry.amount_usd, currency, fx)}</td>
                                <td className="fp-cell-wrap">
                                  <span className="fp-kpi-sub">
                                    {entry.entry_type === 'mortgage_payment'
                                      ? `P ${formatLocalAmount(entry.principal_amount, entry.currency, 0)} / I ${formatLocalAmount(entry.interest_amount, entry.currency, 0)} / Esc ${formatLocalAmount(entry.escrow_amount, entry.currency, 0)}`
                                      : entry.description || entry.payee || entry.source}
                                  </span>
                                </td>
                                {canEdit && (
                                  <td>
                                    {isDeletingEntry ? (
                                      <div className="fp-controls">
                                        <span id={confirmDescId} className="fp-sr-only">
                                          Confirm deletion of {confirmDelete.label}
                                        </span>
                                        <button
                                          type="button"
                                          className="fp-btn fp-btn--danger fp-btn--xs"
                                          disabled={busyAny}
                                          aria-describedby={confirmDescId}
                                          title={`Confirm delete ${confirmDelete.label}`}
                                          onClick={handleConfirmDelete}
                                        >
                                          Confirm
                                        </button>
                                        <button
                                          type="button"
                                          className="fp-btn fp-btn--xs"
                                          disabled={busyAny}
                                          aria-describedby={confirmDescId}
                                          onClick={() => setConfirmDelete(null)}
                                        >
                                          Cancel
                                        </button>
                                      </div>
                                    ) : (
                                      <button
                                        type="button"
                                        className="fp-btn fp-btn--xs"
                                        disabled={busyAny}
                                        aria-label={`Delete ledger entry ${entry.entry_date} ${entry.entry_type}`}
                                        onClick={() =>
                                          setConfirmDelete({
                                            kind: 'ledger',
                                            id: entry.id,
                                            label: `${entry.entry_type} entry (${entry.entry_date})`,
                                          })
                                        }
                                      >
                                        <Trash2 size={10} aria-hidden="true" />
                                      </button>
                                    )}
                                  </td>
                                )}
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>

      {soldProperties.length > 0 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Sold Properties ({soldProperties.length})</h3>
            <span className="fp-kpi-sub">
              Not counted in Net Worth or rental analytics. Linked rental cash flows stay out of personal spending.
            </span>
          </div>
          {soldProperties.map((p) => {
            const saleVal = soldSaleDates[p.id] ?? (p.disposed_date ?? '');
            return (
              <div key={p.id} className="fp-controls" style={{ flexWrap: 'wrap', gap: 6, marginTop: 4 }}>
                <strong>{p.name}</strong>
                {p.disposed_date && <span className="fp-kpi-sub">Sold {p.disposed_date}</span>}
                {canEdit && (
                  <>
                    <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                      Sale Date
                      <input
                        type="date"
                        className="fp-input fp-input--compact"
                        aria-label={`Sale date for ${p.name}`}
                        value={saleVal}
                        disabled={busyAny}
                        onChange={(e) => setSoldSaleDates((prev) => ({ ...prev, [p.id]: e.target.value }))}
                      />
                    </label>
                    <button
                      type="button"
                      className="fp-btn fp-btn--xs"
                      disabled={busyAny}
                      aria-label={`Save sale date for ${p.name}`}
                      onClick={() => void handleSaveSoldSaleDate(p)}
                    >
                      Save Date
                    </button>
                    <button
                      type="button"
                      className="fp-btn fp-btn--xs"
                      disabled={busyAny}
                      aria-label={`Reactivate ${p.name}`}
                      onClick={() => void handleSetPropertySold(p, false)}
                    >
                      <RefreshCw size={10} aria-hidden="true" /> Reactivate
                    </button>
                  </>
                )}
              </div>
            );
          })}
        </div>
      )}

      <div className="fp-alert" role="note" aria-label="Real Estate Advisory Disclaimer">
        <span className="fp-muted">{realEstate.advisory_disclaimer || DEFAULT_DISCLAIMER}</span>
      </div>
    </>
  );
};
