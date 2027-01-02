import React, { useEffect, useState } from 'react';
import { useMountedRef } from '../hooks/useAsyncLifecycle';
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  FileText,
  Globe,
  MessageSquare,
  Scale,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react';
import { CurrencyCode, FxRatesUsd, HostBridge, formatMoney, formatSignedCurrency } from '../types';
import { errMsg, formatFxPairLabel, resolveFxRates } from '../lib/format';
import { LoadingCard } from './LoadingCard';

export interface TlhConflict {
  tx_id: number | string;
  account_id: string;
  account_name: string;
  account_bucket: string;
  booking_date: string;
  tx_type: string;
  description: string;
  rule: string;
  safe_after_date: string;
}

export interface TlhOpportunity {
  lot_id: number | string;
  account_id: string;
  account_name: string;
  ticker: string;
  acquired_date: string;
  holding_period: 'long_term' | 'short_term' | string;
  holding_days: number;
  quantity: number;
  cost_basis_usd: number;
  market_value_usd: number;
  unrealized_gain_usd: number;
  unrealized_gain_pct: number;
  wash_sale_risk: boolean;
  regla_antiaplicacion_risk: boolean;
  conflicting_transactions: TlhConflict[];
  safe_after_date: string | null;
  status: 'ready' | 'wash_sale_blocked' | 'es_antiaplicacion_blocked' | string;
  swap_candidates: string[];
  estimated_tax_savings_usd: number;
  note: string;
}

export interface TaxLossHarvestingReport {
  as_of_date: string;
  tax_residency_pack: string;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  min_loss_usd: number;
  min_loss_pct: number;
  read_only_notice: string;
  summary: {
    total_taxable_lots: number;
    harvestable_lots_count: number;
    clean_harvestable_count: number;
    wash_sale_blocked_count: number;
    total_harvestable_loss_usd: number;
    clean_harvestable_loss_usd: number;
    estimated_tax_savings_usd: number;
  };
  opportunities: TlhOpportunity[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface IngestedTaxForm {
  document_id: number | string;
  filename: string;
  form_type: string;
  tax_year: number | null;
  source_url: string | null;
  totals: Record<string, unknown>;
}

export interface GainHarvestCandidate {
  lot_id: number | string;
  account_name: string;
  ticker: string;
  acquired_date: string;
  holding_period: 'long_term' | 'short_term' | string;
  quantity: number;
  market_value_usd: number;
  cost_basis_usd: number;
  unrealized_gain_usd: number;
  suggested_sell_usd: number;
  estimated_gain_realized_usd: number;
  estimated_tax_usd: number;
}

export interface RothScheduleYear {
  year: number;
  age: number;
  conversion_usd: number;
  estimated_tax_usd: number;
  remaining_tax_deferred_usd: number;
}

export interface AssetLocationItem {
  ticker: string;
  name: string;
  category: string;
  current_bucket: string;
  recommended_bucket: string;
  value_usd: number;
  status: 'optimal' | 'suboptimal' | 'review' | 'neutral' | string;
  reason: string;
}

export interface CrossBorderWatchpoint {
  code: string;
  jurisdiction: string;
  severity: 'info' | 'warn' | 'warning' | 'danger' | 'high' | 'medium' | 'low' | string;
  triggered: boolean;
  title: string;
  detail: string;
  threshold_usd: number | null;
  observed_usd: number | null;
}

export interface TaxPlanSimulation {
  tax_year: number;
  tax_residency_pack: string;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  ytd_summary: {
    realized_st_gain_usd: number;
    realized_lt_gain_usd: number;
    dividends_usd: number;
    interest_usd: number;
    taxes_withheld_usd: number;
    ingested_tax_forms: IngestedTaxForm[];
  };
  gain_harvest_candidates: GainHarvestCandidate[];
  roth_conversion_plan: {
    requested_conversion_usd: number;
    tax_deferred_balance_usd: number;
    current_age: number;
    rmd_start_age: number;
    years_until_rmd: number;
    estimated_conversion_tax_usd: number;
    projected_annual_schedule: RothScheduleYear[];
  };
  asset_location_audit: AssetLocationItem[];
  cross_border_watchpoints: CrossBorderWatchpoint[];
  advisory_disclaimer: string;
}

export interface TaxTabFilters {
  min_loss_usd: number;
  min_loss_pct: number;
  tax_residency_pack: string;
  roth_conversion_usd: number;
  gain_harvest_target_usd: number;
}

export interface TaxTabProps {
  tlh: TaxLossHarvestingReport | null;
  taxPlan: TaxPlanSimulation | null;
  currency: CurrencyCode;
  filters: TaxTabFilters;
  bridge: HostBridge;
  onRecalculate: (next: TaxTabFilters) => Promise<void>;
}

const RESIDENCY_PACKS: Array<{ value: string; label: string }> = [
  { value: 'US', label: 'US (IRS §1091 + FBAR/PFIC)' },
  { value: 'ES', label: 'ES (Spain ±2m + Modelo 720)' },
  { value: 'US_ES', label: 'US_ES (US + Spain Cross-Border)' },
  { value: 'EU_GENERIC', label: 'EU_GENERIC (EU Baseline)' },
];

const DEFAULT_CPA_DISCLAIMER =
  'Planning estimates only — not formal tax or legal advice. Verify wash-sale windows, cross-border treaty rules (US/Spain), and filing obligations with a qualified CPA or tax advisor before executing trades manually.';

function parseNonNegNumber(raw: string, fallback: number, max?: number): number {
  const trimmed = raw.trim();
  if (trimmed === '') return 0;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed) || parsed < 0) return fallback;
  if (max !== undefined && parsed > max) return fallback;
  return parsed;
}

function formatBucket(bucket: string): string {
  return bucket
    .split('/')
    .map((part) => {
      const trimmed = part.trim();
      switch (trimmed) {
        case 'taxable':
          return 'Taxable';
        case 'tax_deferred':
          return 'Tax-Deferred (IRA / 401k)';
        case 'tax_free':
          return 'Tax-Free (Roth)';
        case 'eu_pension':
          return 'EU Pension';
        default:
          return trimmed
            .replace(/_/g, ' ')
            .replace(/\b\w/g, (ch) => ch.toUpperCase());
      }
    })
    .join(' / ');
}

function isIraPermanentRiskBucket(bucket: string): boolean {
  const lower = bucket.toLowerCase();
  return (
    lower === 'tax_deferred' ||
    lower === 'tax_free' ||
    lower.includes('ira') ||
    lower.includes('roth') ||
    lower.includes('401k')
  );
}

function isUsWashSaleRule(rule: string): boolean {
  const upper = rule.toUpperCase();
  return upper.includes('US_IRS_1091') || upper.includes('US_30D');
}

function formatHoldingPeriod(period: string): string {
  if (period === 'long_term') return 'LT';
  if (period === 'short_term') return 'ST';
  return period.toUpperCase();
}

function formatTotalLabel(key: string): string {
  return key
    .replace(/_usd$/i, '')
    .replace(/_eur$/i, ' (EUR)')
    .replace(/_/g, ' ')
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function formatTaxFormTotals(
  totals: Record<string, unknown>,
  currency: CurrencyCode,
  fx: FxRatesUsd,
): string[] {
  const entries: string[] = [];
  for (const [k, v] of Object.entries(totals)) {
    if (v === null || v === undefined || v === '') continue;
    const label = formatTotalLabel(k);
    if (typeof v === 'number') {
      if (k.toLowerCase().endsWith('_usd')) {
        entries.push(`${label}: ${formatMoney(v, currency, fx)}`);
      } else if (k.toLowerCase().endsWith('_eur')) {
        entries.push(`${label}: ${formatSignedCurrency(v, 'EUR', 0)}`);
      } else {
        entries.push(`${label}: ${v.toLocaleString('en-US', { maximumFractionDigits: 2 })}`);
      }
    } else if (typeof v === 'string') {
      entries.push(`${label}: ${v}`);
    }
  }
  return entries;
}

function watchpointAlertClass(wp: CrossBorderWatchpoint): string {
  if (!wp.triggered) return 'fp-alert';
  const sev = wp.severity.toLowerCase();
  if (sev === 'danger' || sev === 'high') return 'fp-alert fp-alert--danger';
  return 'fp-alert fp-alert--warn';
}

function watchpointBadgeClass(wp: CrossBorderWatchpoint): string {
  if (!wp.triggered) return 'fp-badge fp-badge--ok';
  const sev = wp.severity.toLowerCase();
  if (sev === 'danger' || sev === 'high') return 'fp-badge fp-badge--danger';
  return 'fp-badge fp-badge--warn';
}

export const TaxTab: React.FC<TaxTabProps> = ({
  tlh,
  taxPlan,
  currency,
  filters,
  bridge,
  onRecalculate,
}) => {
  const mountedRef = useMountedRef();
  const bridgeRef = React.useRef(bridge);
  bridgeRef.current = bridge;
  const [minLossUsd, setMinLossUsd] = useState<string>(String(filters.min_loss_usd));
  const [minLossPct, setMinLossPct] = useState<string>(String(filters.min_loss_pct));
  const [residencyPack, setResidencyPack] = useState<string>(filters.tax_residency_pack || 'US_ES');
  const [rothConversionUsd, setRothConversionUsd] = useState<string>(String(filters.roth_conversion_usd));
  const [gainHarvestTargetUsd, setGainHarvestTargetUsd] = useState<string>(
    String(filters.gain_harvest_target_usd),
  );
  const [busy, setBusy] = useState(false);
  const busyRecalcRef = React.useRef(false);
  const [busyChat, setBusyChat] = useState(false);
  const busyChatRef = React.useRef(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [collapsedConflicts, setCollapsedConflicts] = useState<Record<string, boolean>>({});

  useEffect(() => {
    setMinLossUsd(String(filters.min_loss_usd));
    setMinLossPct(String(filters.min_loss_pct));
    setResidencyPack(filters.tax_residency_pack || 'US_ES');
    setRothConversionUsd(String(filters.roth_conversion_usd));
    setGainHarvestTargetUsd(String(filters.gain_harvest_target_usd));
  }, [
    filters.min_loss_usd,
    filters.min_loss_pct,
    filters.tax_residency_pack,
    filters.roth_conversion_usd,
    filters.gain_harvest_target_usd,
  ]);

  if (!tlh && !taxPlan) {
    return <LoadingCard message="Loading Tax Planning & Tax-Loss Harvesting analysis..." />;
  }

  const fx = resolveFxRates(tlh?.fx_rates_usd ?? taxPlan?.fx_rates_usd, tlh?.fx_usd_per_eur, taxPlan?.fx_usd_per_eur);
  const activePack = tlh?.tax_residency_pack || taxPlan?.tax_residency_pack || residencyPack;

  const ytd = taxPlan?.ytd_summary;
  const netRealizedUsd = ytd ? ytd.realized_st_gain_usd + ytd.realized_lt_gain_usd : 0;
  const roth = taxPlan?.roth_conversion_plan;
  const suboptimalLocations = (taxPlan?.asset_location_audit || []).filter(
    (item) => item.status.toLowerCase() === 'suboptimal',
  );
  const reviewLocations = (taxPlan?.asset_location_audit || []).filter(
    (item) => item.status.toLowerCase() === 'review',
  );
  const triggeredWatchpoints = (taxPlan?.cross_border_watchpoints || []).filter((wp) => wp.triggered);

  const toggleConflicts = (lotKey: string) => {
    setCollapsedConflicts((prev) => ({ ...prev, [lotKey]: !prev[lotKey] }));
  };

  const handleRecalculate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busyRecalcRef.current) return;
    busyRecalcRef.current = true;
    setBusy(true);
    setActionError(null);
    try {
      const next: TaxTabFilters = {
        min_loss_usd: parseNonNegNumber(minLossUsd, filters.min_loss_usd),
        min_loss_pct: parseNonNegNumber(minLossPct, filters.min_loss_pct, 100),
        tax_residency_pack: residencyPack,
        roth_conversion_usd: parseNonNegNumber(rothConversionUsd, filters.roth_conversion_usd),
        gain_harvest_target_usd: parseNonNegNumber(gainHarvestTargetUsd, filters.gain_harvest_target_usd),
      };
      setMinLossUsd(String(next.min_loss_usd));
      setMinLossPct(String(next.min_loss_pct));
      setRothConversionUsd(String(next.roth_conversion_usd));
      setGainHarvestTargetUsd(String(next.gain_harvest_target_usd));
      await onRecalculate(next);
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not recalculate tax plan: ${errMsg(err)}`);
      }
    } finally {
      busyRecalcRef.current = false;
      if (mountedRef.current) {
        setBusy(false);
      }
    }
  };

  const handleDiscuss = async () => {
    if (busyChatRef.current) return;
    busyChatRef.current = true;
    setBusyChat(true);
    setActionError(null);
    try {
      const summaryParts: string[] = [
        `Tax & TLH Snapshot (${activePack}, ${currency}, ${formatFxPairLabel(currency, fx)}):`,
      ];
      if (tlh) {
        summaryParts.push(
          `Clean Harvestable Loss ${formatMoney(tlh.summary.clean_harvestable_loss_usd, currency, fx)} (${tlh.summary.clean_harvestable_count} ready, ${tlh.summary.wash_sale_blocked_count} blocked), Est. Tax Savings ${formatMoney(tlh.summary.estimated_tax_savings_usd, currency, fx)}.`,
        );
      }
      if (taxPlan) {
        summaryParts.push(
          `Tax Year ${taxPlan.tax_year}: Realized ST ${formatMoney(taxPlan.ytd_summary.realized_st_gain_usd, currency, fx)}, LT ${formatMoney(taxPlan.ytd_summary.realized_lt_gain_usd, currency, fx)}, Dividends ${formatMoney(taxPlan.ytd_summary.dividends_usd, currency, fx)}; Roth Conversion ${formatMoney(taxPlan.roth_conversion_plan.requested_conversion_usd, currency, fx)} (${taxPlan.roth_conversion_plan.years_until_rmd} yrs to RMD); ${suboptimalLocations.length} suboptimal / ${reviewLocations.length} review asset-location holdings; ${triggeredWatchpoints.length} triggered cross-border watchpoints (${triggeredWatchpoints.map((w) => w.code).join(', ') || 'none'}).`,
        );
      }
      const ctx = summaryParts.join(' ');
      if (bridgeRef.current.canUpdateContext) {
        await bridgeRef.current.updateModelContext(ctx);
      }
      if (mountedRef.current && bridgeRef.current.canMessage) {
        await bridgeRef.current.sendMessage(
          `Review my ${activePack} tax plan and tax-loss harvesting checklist: prioritize clean TLH lots and swap-pair ETFs, check wash-sale / Spain 2-month blocks, evaluate my Roth conversion ladder and asset location findings, and highlight cross-border watchpoints for my CPA.`,
        );
      }
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not send tax plan to chat: ${errMsg(err)}`);
      }
    } finally {
      busyChatRef.current = false;
      if (mountedRef.current) {
        setBusyChat(false);
      }
    }
  };

  const handleOpenSource = async (url: string) => {
    setActionError(null);
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not open tax statement link: ${errMsg(err)}`);
      }
    }
  };

  const disclaimerText =
    tlh?.advisory_disclaimer || taxPlan?.advisory_disclaimer || DEFAULT_CPA_DISCLAIMER;

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Scale size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Tax Planning &
            Tax-Loss Harvesting
          </h3>
          <div className="fp-form-row">
            <span className="fp-badge fp-badge--readonly">
              <ShieldCheck size={12} aria-hidden="true" /> Read-Only Checklist
            </span>
            {bridge.canMessage && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={busyChat}
                aria-busy={busyChat}
                onClick={handleDiscuss}
              >
                <MessageSquare size={13} aria-hidden="true" /> Discuss Tax Plan in Chat
              </button>
            )}
          </div>
        </div>

        <div className="fp-kpi-sub">
          {tlh?.read_only_notice ||
            'Strictly read-only tax analysis. No trades, conversions, or filings are executed automatically.'}
          {tlh?.as_of_date ? ` • As of ${tlh.as_of_date}` : ''}
        </div>

        <form className="fp-form-row" noValidate onSubmit={handleRecalculate} aria-label="Tax Planning Controls">
          <label htmlFor="fp-tax-min-loss" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <span className="fp-kpi-sub">Min Loss ($) (USD):</span>
            <input
              id="fp-tax-min-loss"
              type="number"
              min={0}
              step={50}
              className="fp-input"
              style={{ width: 92 }}
              value={minLossUsd}
              onChange={(e) => setMinLossUsd(e.target.value)}
            />
          </label>

          <label htmlFor="fp-tax-min-loss-pct" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <span className="fp-kpi-sub">Min Loss (%):</span>
            <input
              id="fp-tax-min-loss-pct"
              type="number"
              min={0}
              max={100}
              step={0.5}
              className="fp-input"
              style={{ width: 70 }}
              value={minLossPct}
              onChange={(e) => setMinLossPct(e.target.value)}
            />
          </label>

          <label htmlFor="fp-tax-residency" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <span className="fp-kpi-sub">Tax Residency Pack:</span>
            <select
              id="fp-tax-residency"
              className="fp-select"
              value={residencyPack}
              onChange={(e) => setResidencyPack(e.target.value)}
            >
              {RESIDENCY_PACKS.map((pack) => (
                <option key={pack.value} value={pack.value}>
                  {pack.label}
                </option>
              ))}
            </select>
          </label>

          <label htmlFor="fp-tax-roth" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <span className="fp-kpi-sub">Annual Roth Conversion (USD):</span>
            <input
              id="fp-tax-roth"
              type="number"
              min={0}
              step={1000}
              className="fp-input"
              style={{ width: 105 }}
              value={rothConversionUsd}
              onChange={(e) => setRothConversionUsd(e.target.value)}
            />
          </label>

          <label htmlFor="fp-tax-gain-target" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            <span className="fp-kpi-sub">Gain Harvest Target (USD):</span>
            <input
              id="fp-tax-gain-target"
              type="number"
              min={0}
              step={1000}
              className="fp-input"
              style={{ width: 105 }}
              value={gainHarvestTargetUsd}
              onChange={(e) => setGainHarvestTargetUsd(e.target.value)}
            />
          </label>

          <button type="submit" className="fp-btn fp-btn--primary" disabled={busy}>
            {busy ? 'Recalculating...' : 'Recalculate'}
          </button>
        </form>

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError}
          </div>
        )}
      </div>

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Clean Harvestable Loss</div>
          <div className="fp-kpi-value">
            {tlh ? formatMoney(tlh.summary.clean_harvestable_loss_usd, currency, fx) : '—'}
          </div>
          <div className="fp-kpi-sub">
            {tlh
              ? `${tlh.summary.clean_harvestable_count} of ${tlh.summary.harvestable_lots_count} lots ready (${tlh.summary.total_taxable_lots} scanned)`
              : 'TLH scan unavailable'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Est. Tax Savings</div>
          <div className="fp-kpi-value" style={{ color: 'var(--fp-success)' }}>
            {tlh ? formatMoney(tlh.summary.estimated_tax_savings_usd, currency, fx) : '—'}
          </div>
          <div className="fp-kpi-sub">Clean TLH lots • Pack: {activePack}</div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Wash-Sale Blocked Lots</div>
          <div
            className="fp-kpi-value"
            style={{
              color: tlh && tlh.summary.wash_sale_blocked_count > 0 ? 'var(--fp-danger)' : undefined,
            }}
          >
            {tlh ? tlh.summary.wash_sale_blocked_count : '—'}
          </div>
          <div className="fp-kpi-sub">
            {tlh
              ? `Total loss pool: ${formatMoney(tlh.summary.total_harvestable_loss_usd, currency, fx)}`
              : 'No wash-sale scan'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">YTD Dividends & Realized Gains</div>
          <div className="fp-kpi-value">{ytd ? formatMoney(netRealizedUsd, currency, fx) : '—'}</div>
          <div className="fp-kpi-sub">
            {ytd
              ? `Div ${formatMoney(ytd.dividends_usd, currency, fx)} • ST ${formatMoney(ytd.realized_st_gain_usd, currency, fx)} / LT ${formatMoney(ytd.realized_lt_gain_usd, currency, fx)}`
              : 'Tax plan unavailable'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Tax-Deferred Balance & RMD</div>
          <div className="fp-kpi-value">
            {roth ? formatMoney(roth.tax_deferred_balance_usd, currency, fx) : '—'}
          </div>
          <div className="fp-kpi-sub">
            {roth
              ? `${roth.years_until_rmd} yrs to RMD (age ${roth.current_age} → ${roth.rmd_start_age})`
              : 'Roth ladder unavailable'}
          </div>
        </div>
      </div>

      {tlh && tlh.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> TLH Scan Notes
          </strong>
          {tlh.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      {tlh && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              Tax-Loss Harvesting Opportunities ({tlh.opportunities.length})
            </h3>
            <span className="fp-kpi-sub">
              Thresholds: ≥ {formatMoney(tlh.min_loss_usd, currency, fx)} or ≤ -{tlh.min_loss_pct.toFixed(1)}%
            </span>
          </div>

          {tlh.opportunities.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No open taxable lots currently breach your loss thresholds. Adjust Min Loss above to widen the scan.
            </p>
          ) : (
            <div className="fp-table-wrap">
              <table className="fp-table">
                <thead>
                  <tr>
                    <th>Ticker</th>
                    <th>Account</th>
                    <th>Holding</th>
                    <th className="num">Unrealized Loss</th>
                    <th>Wash Sale Status</th>
                    <th>Safe Clearance Date</th>
                    <th>Swap-Pair ETFs</th>
                    <th className="num">Est. Tax Savings</th>
                  </tr>
                </thead>
                <tbody>
                  {tlh.opportunities.map((opp) => {
                    const lotKey = String(opp.lot_id);
                    const hasConflicts = opp.conflicting_transactions.length > 0;
                    const hasDetails = hasConflicts || Boolean(opp.note);
                    const isExpanded = hasDetails && !collapsedConflicts[lotKey];
                    const showUsBlocked = opp.wash_sale_risk || opp.status === 'wash_sale_blocked';
                    const showEsBlocked =
                      opp.regla_antiaplicacion_risk || opp.status === 'es_antiaplicacion_blocked';
                    const isReady = !showUsBlocked && !showEsBlocked;

                    return (
                      <React.Fragment key={lotKey}>
                        <tr>
                          <td>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                              {hasDetails && (
                                <button
                                  type="button"
                                  className="fp-btn"
                                  style={{ padding: '2px 4px' }}
                                  aria-expanded={isExpanded}
                                  aria-label={`${isExpanded ? 'Hide' : 'Show'} details for ${opp.ticker} lot`}
                                  onClick={() => toggleConflicts(lotKey)}
                                >
                                  {isExpanded ? (
                                    <ChevronDown size={12} aria-hidden="true" />
                                  ) : (
                                    <ChevronRight size={12} aria-hidden="true" />
                                  )}
                                </button>
                              )}
                              <code>{opp.ticker}</code>
                            </div>
                            <div className="fp-kpi-sub">Acq. {opp.acquired_date}</div>
                          </td>
                          <td>{opp.account_name}</td>
                          <td>
                            <span className="fp-badge">{formatHoldingPeriod(opp.holding_period)}</span>{' '}
                            <span className="fp-kpi-sub">{opp.holding_days}d</span>
                          </td>
                          <td className="num" style={{ color: 'var(--fp-danger)', fontWeight: 600 }}>
                            {formatMoney(opp.unrealized_gain_usd, currency, fx)}{' '}
                            <span className="fp-kpi-sub">({opp.unrealized_gain_pct.toFixed(1)}%)</span>
                          </td>
                          <td>
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                              {isReady && <span className="fp-badge fp-badge--ok">Ready</span>}
                              {showUsBlocked && (
                                <span className="fp-badge fp-badge--danger">US 30d Blocked</span>
                              )}
                              {showEsBlocked && (
                                <span className="fp-badge fp-badge--warn">ES 60d Blocked</span>
                              )}
                            </div>
                          </td>
                          <td>
                            {opp.safe_after_date ? (
                              <strong>{opp.safe_after_date}</strong>
                            ) : (
                              <span className="fp-muted">Immediate</span>
                            )}
                          </td>
                          <td>
                            {opp.swap_candidates.length > 0 ? (
                              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                                {opp.swap_candidates.map((sym) => (
                                  <span key={`${lotKey}-${sym}`} className="fp-badge">
                                    {sym}
                                  </span>
                                ))}
                              </div>
                            ) : (
                              <span className="fp-muted">—</span>
                            )}
                          </td>
                          <td className="num" style={{ color: 'var(--fp-success)', fontWeight: 600 }}>
                            {formatMoney(opp.estimated_tax_savings_usd, currency, fx)}
                          </td>
                        </tr>

                        {isExpanded && (
                          <tr>
                            <td colSpan={8} style={{ whiteSpace: 'normal', background: 'var(--fp-bg)' }}>
                              <div style={{ display: 'flex', flexDirection: 'column', gap: 6, padding: '4px 6px' }}>
                                {opp.note && <div className="fp-kpi-sub">{opp.note}</div>}
                                {opp.conflicting_transactions.map((conflict, idx) => {
                                  const permanentIraRisk =
                                    isIraPermanentRiskBucket(conflict.account_bucket) &&
                                    isUsWashSaleRule(conflict.rule);
                                  return (
                                    <div
                                      key={`${lotKey}-${conflict.tx_id}-${idx}`}
                                      className={`fp-alert ${permanentIraRisk ? 'fp-alert--danger' : 'fp-alert--warn'}`}
                                    >
                                      <div
                                        style={{
                                          display: 'flex',
                                          flexWrap: 'wrap',
                                          alignItems: 'center',
                                          gap: 6,
                                        }}
                                      >
                                        <ShieldAlert size={13} aria-hidden="true" />
                                        <strong>
                                          Conflict on {conflict.booking_date} — {conflict.account_name}
                                        </strong>
                                        <span className="fp-badge">{formatBucket(conflict.account_bucket)}</span>
                                        <span className="fp-badge">{conflict.tx_type}</span>
                                        <span className="fp-badge">{conflict.rule}</span>
                                        {permanentIraRisk && (
                                          <span className="fp-badge fp-badge--danger">
                                            IRA / Roth Permanent Disallowance Risk (Rev. Rul. 2008-5)
                                          </span>
                                        )}
                                      </div>
                                      <div className="fp-muted" style={{ color: 'var(--fp-text-muted)' }}>
                                        {conflict.description} • Clear after{' '}
                                        <strong>{conflict.safe_after_date}</strong>
                                      </div>
                                    </div>
                                  );
                                })}
                              </div>
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {taxPlan && ytd && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              <FileText size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> YTD Realized
              Gains & Ingested 1099 / 1098 Statements
            </h3>
            <span className="fp-badge">Tax Year {taxPlan.tax_year}</span>
          </div>

          <div className="fp-grid">
            <div className="fp-alert">
              <span className="fp-kpi-sub">Realized Short-Term</span>
              <strong>{formatMoney(ytd.realized_st_gain_usd, currency, fx)}</strong>
            </div>
            <div className="fp-alert">
              <span className="fp-kpi-sub">Realized Long-Term</span>
              <strong>{formatMoney(ytd.realized_lt_gain_usd, currency, fx)}</strong>
            </div>
            <div className="fp-alert">
              <span className="fp-kpi-sub">YTD Dividends</span>
              <strong>{formatMoney(ytd.dividends_usd, currency, fx)}</strong>
            </div>
            <div className="fp-alert">
              <span className="fp-kpi-sub">YTD Interest</span>
              <strong>{formatMoney(ytd.interest_usd, currency, fx)}</strong>
            </div>
            <div className="fp-alert">
              <span className="fp-kpi-sub">Taxes Withheld</span>
              <strong>{formatMoney(ytd.taxes_withheld_usd, currency, fx)}</strong>
            </div>
          </div>

          {ytd.ingested_tax_forms.length === 0 ? (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              No parsed 1099 or 1098 tax PDFs ingested yet. Link a Google Drive tax folder in Connections or
              import tax PDFs locally.
            </p>
          ) : (
            <div className="fp-table-wrap">
              <table className="fp-table">
                <thead>
                  <tr>
                    <th>Form</th>
                    <th>Year</th>
                    <th>Filename</th>
                    <th>Extracted Totals</th>
                    <th>Source</th>
                  </tr>
                </thead>
                <tbody>
                  {ytd.ingested_tax_forms.map((form) => {
                    const formattedTotals = formatTaxFormTotals(form.totals, currency, fx);
                    return (
                      <tr key={String(form.document_id)}>
                        <td>
                          <span className="fp-badge fp-badge--readonly">{form.form_type}</span>
                        </td>
                        <td>{form.tax_year ?? '—'}</td>
                        <td>{form.filename}</td>
                        <td style={{ whiteSpace: 'normal' }} className="fp-muted">
                          {formattedTotals.length > 0 ? formattedTotals.join(' • ') : '—'}
                        </td>
                        <td>
                          {form.source_url && bridge.canOpenLinks ? (
                            <button
                              type="button"
                              className="fp-btn"
                              onClick={() => handleOpenSource(form.source_url!)}
                            >
                              <ExternalLink size={12} aria-hidden="true" /> Open PDF
                            </button>
                          ) : (
                            <span className="fp-muted">—</span>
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

      {taxPlan && roth && (
        <div className="fp-grid-2">
          <div className="fp-card">
            <div className="fp-card-header">
              <h3 className="fp-card-title">Roth Conversion Ladder</h3>
              <span className="fp-badge">
                {roth.years_until_rmd} yrs to RMD (Age {roth.rmd_start_age})
              </span>
            </div>
            <div className="fp-kpi-sub">
              Requested: <strong>{formatMoney(roth.requested_conversion_usd, currency, fx)}</strong>/yr •
              Year-1 Est. Tax: <strong>{formatMoney(roth.estimated_conversion_tax_usd, currency, fx)}</strong>
            </div>

            {roth.projected_annual_schedule.length === 0 ? (
              <p className="fp-muted" style={{ margin: 0 }}>
                Enter an Annual Roth Conversion amount above and click Recalculate to project a pre-RMD
                conversion schedule.
              </p>
            ) : (
              <div className="fp-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Year</th>
                      <th className="num">Age</th>
                      <th className="num">Conversion</th>
                      <th className="num">Est. Tax</th>
                      <th className="num">Remaining Balance</th>
                    </tr>
                  </thead>
                  <tbody>
                    {roth.projected_annual_schedule.map((row) => (
                      <tr key={row.year}>
                        <td>
                          <strong>{row.year}</strong>
                        </td>
                        <td className="num">{row.age}</td>
                        <td className="num">{formatMoney(row.conversion_usd, currency, fx)}</td>
                        <td className="num">{formatMoney(row.estimated_tax_usd, currency, fx)}</td>
                        <td className="num">{formatMoney(row.remaining_tax_deferred_usd, currency, fx)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="fp-card">
            <div className="fp-card-header">
              <h3 className="fp-card-title">Tax-Gain Harvesting Candidates (LT)</h3>
              <span className="fp-kpi-sub">
                Target: {formatMoney(filters.gain_harvest_target_usd, currency, fx)}
              </span>
            </div>

            {taxPlan.gain_harvest_candidates.length === 0 ? (
              <p className="fp-muted" style={{ margin: 0 }}>
                No appreciated long-term taxable lots currently queued for bracket-filling gain harvesting.
              </p>
            ) : (
              <div className="fp-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Ticker</th>
                      <th>Account</th>
                      <th className="num">Unrealized Gain</th>
                      <th className="num">Suggested Sell</th>
                      <th className="num">Est. Realized</th>
                      <th className="num">Est. Tax</th>
                    </tr>
                  </thead>
                  <tbody>
                    {taxPlan.gain_harvest_candidates.map((cand) => (
                      <tr key={String(cand.lot_id)}>
                        <td>
                          <code>{cand.ticker}</code>
                          <div className="fp-kpi-sub">Acq. {cand.acquired_date}</div>
                        </td>
                        <td>{cand.account_name}</td>
                        <td className="num">{formatMoney(cand.unrealized_gain_usd, currency, fx)}</td>
                        <td className="num">{formatMoney(cand.suggested_sell_usd, currency, fx)}</td>
                        <td className="num" style={{ color: 'var(--fp-success)', fontWeight: 600 }}>
                          {formatMoney(cand.estimated_gain_realized_usd, currency, fx)}
                        </td>
                        <td className="num">{formatMoney(cand.estimated_tax_usd, currency, fx)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      )}

      {taxPlan && (
        <div className="fp-grid-2">
          <div className="fp-card">
            <div className="fp-card-header">
              <h3 className="fp-card-title">Asset Location Audit</h3>
              <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                {suboptimalLocations.length > 0 && (
                  <span className="fp-badge fp-badge--warn">
                    {suboptimalLocations.length} Suboptimal
                  </span>
                )}
                {reviewLocations.length > 0 && (
                  <span className="fp-badge fp-badge--warn">
                    {reviewLocations.length} Review
                  </span>
                )}
                {suboptimalLocations.length === 0 && reviewLocations.length === 0 && (
                  <span className="fp-badge fp-badge--ok">All Optimal</span>
                )}
              </div>
            </div>

            {taxPlan.asset_location_audit.length === 0 ? (
              <p className="fp-muted" style={{ margin: 0 }}>
                No holdings available for asset-location review yet.
              </p>
            ) : (
              <div className="fp-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Holding</th>
                      <th>Current</th>
                      <th>Recommended</th>
                      <th className="num">Value</th>
                      <th>Status</th>
                    </tr>
                  </thead>
                  <tbody>
                    {taxPlan.asset_location_audit.map((item, idx) => {
                      const statusLower = item.status.toLowerCase();
                      const isSuboptimal = statusLower === 'suboptimal';
                      const isReview = statusLower === 'review';
                      const isOptimal = statusLower === 'optimal';
                      const badgeClass =
                        isSuboptimal || isReview
                          ? 'fp-badge--warn'
                          : isOptimal
                            ? 'fp-badge--ok'
                            : '';
                      const badgeLabel = isSuboptimal
                        ? 'Suboptimal'
                        : isReview
                          ? 'Review'
                          : isOptimal
                            ? 'Optimal'
                            : item.status;
                      return (
                        <tr key={`${item.ticker}-${item.current_bucket}-${idx}`}>
                          <td style={{ whiteSpace: 'normal' }}>
                            <div>
                              <code>{item.ticker}</code> <strong>{item.name}</strong>
                            </div>
                            <div className="fp-kpi-sub">
                              {item.category} • {item.reason}
                            </div>
                          </td>
                          <td>{formatBucket(item.current_bucket)}</td>
                          <td>{formatBucket(item.recommended_bucket)}</td>
                          <td className="num">{formatMoney(item.value_usd, currency, fx)}</td>
                          <td>
                            <span className={`fp-badge ${badgeClass}`}>{badgeLabel}</span>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="fp-card">
            <div className="fp-card-header">
              <h3 className="fp-card-title">
                <Globe size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Cross-Border
                Watchpoints
              </h3>
              <span
                className={`fp-badge ${
                  triggeredWatchpoints.length > 0 ? 'fp-badge--warn' : 'fp-badge--ok'
                }`}
              >
                {triggeredWatchpoints.length} Triggered
              </span>
            </div>

            {taxPlan.cross_border_watchpoints.length === 0 ? (
              <p className="fp-muted" style={{ margin: 0 }}>
                No cross-border filing watchpoints configured for residency pack {activePack}.
              </p>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {taxPlan.cross_border_watchpoints.map((wp) => (
                  <div key={`${wp.code}-${wp.jurisdiction}`} className={watchpointAlertClass(wp)}>
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 6,
                      }}
                    >
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                        {wp.triggered ? (
                          <AlertTriangle size={13} aria-hidden="true" />
                        ) : (
                          <CheckCircle2 size={13} aria-hidden="true" />
                        )}
                        <strong>{wp.title}</strong>
                        <span className="fp-badge">{wp.code}</span>
                        <span className="fp-badge">{wp.jurisdiction}</span>
                      </div>
                      <span className={watchpointBadgeClass(wp)}>
                        {wp.triggered ? 'Triggered' : 'Clear'}
                      </span>
                    </div>
                    <div style={{ color: 'var(--fp-text-muted)' }}>{wp.detail}</div>
                    {(wp.observed_usd !== null || wp.threshold_usd !== null) && (
                      <div className="fp-kpi-sub">
                        Observed:{' '}
                        <strong>
                          {wp.observed_usd !== null ? formatMoney(wp.observed_usd, currency, fx) : '—'}
                        </strong>{' '}
                        • Threshold:{' '}
                        <strong>
                          {wp.threshold_usd !== null
                            ? formatMoney(wp.threshold_usd, currency, fx)
                            : 'Any holding'}
                        </strong>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      <div className="fp-alert" role="note" aria-label="CPA and Advisory Disclaimer">
        <strong>CPA & Advisory Disclaimer:</strong>
        <span className="fp-muted">{disclaimerText}</span>
      </div>
    </>
  );
};
