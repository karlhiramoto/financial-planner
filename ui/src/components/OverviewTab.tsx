import React, { useEffect, useRef, useState } from 'react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { MessageSquare, AlertTriangle, Database, ChevronRight, RefreshCw } from 'lucide-react';
import {
  AccountsGroupFilter,
  CURRENCY_META,
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  InstitutionSummaryItem,
  NetWorthSnapshotCoverage,
  NetWorthSummary,
  formatMoney,
  formatSignedCurrency,
  resolveCurrencyFxRate,
} from '../types';
import { useChatHandoff } from '../hooks/useChatHandoff';
import { errMsg, formatCompactCurrency, formatFxPairLabel, resolveFx, resolveFxRates } from '../lib/format';
import { LoadingCard } from './LoadingCard';

export type OverviewHistoryWindow = '6M' | '1Y' | '3Y' | '5Y' | 'ALL';

const HISTORY_WINDOWS: readonly OverviewHistoryWindow[] = ['6M', '1Y', '3Y', '5Y', 'ALL'];

interface Props {
  netWorth: NetWorthSummary | null;
  currency: CurrencyCode;
  secondaryCurrency?: CurrencyCode;
  bridge: HostBridge;
  dataModeResetSeq?: number;
  onLoadDemo: () => Promise<void>;
  onSelectInstitution?: (institutionId: string, group?: AccountsGroupFilter) => void;
  canRebuildHistory?: boolean;
  onRebuildHistory?: (startDate?: string) => Promise<Record<string, unknown> | void>;
  onAddBalanceCheckpoint?: (payload: {
    account_id: string;
    as_of_date: string;
    total_local: number;
    currency?: string;
  }) => Promise<boolean | void>;
}

const SERIES_COLORS = {
  brokers: '#0d9488',
  retirement: '#ec4899',
  cash: '#3b82f6',
  primaryRe: '#8b5cf6',
  rentalRe: '#f59e0b',
} as const;

export function buildOverviewPieData(totals: NetWorthSummary['totals']) {
  return [
    { name: 'Brokers', value: Math.max(0, totals.brokers_usd), fill: SERIES_COLORS.brokers },
    { name: 'Retirement', value: Math.max(0, totals.retirement_usd ?? 0), fill: SERIES_COLORS.retirement },
    { name: 'Cash & Liquid', value: Math.max(0, totals.cash_usd), fill: SERIES_COLORS.cash },
    {
      name: 'Primary Residence Equity',
      value: Math.max(0, totals.primary_residence_net_usd),
      fill: SERIES_COLORS.primaryRe,
    },
    { name: 'Rental RE Equity', value: Math.max(0, totals.rental_real_estate_net_usd), fill: SERIES_COLORS.rentalRe },
  ].filter((d) => d.value > 0);
}

export interface OverviewChartPoint {
  date: string;
  Brokers: number;
  Retirement: number;
  Cash: number;
  PrimaryRE: number;
  RentalRE: number;
  Total: number;
  source: string;
  coverage?: NetWorthSnapshotCoverage | null;
}

export function buildOverviewChartHistory(
  history: NetWorthSummary['history'],
  currency: CurrencyCode,
  fallbackFxOrRates: number | FxRatesUsd,
  historyCurrency?: CurrencyCode,
): OverviewChartPoint[] {
  const canUseSnapshotDisplayFx = !historyCurrency || historyCurrency === currency;
  return history.map((snap) => {
    let scale = 1;
    if (currency !== 'USD') {
      if (
        canUseSnapshotDisplayFx &&
        typeof snap.fx_usd_per_display === 'number' &&
        Number.isFinite(snap.fx_usd_per_display) &&
        snap.fx_usd_per_display > 0
      ) {
        scale = 1 / snap.fx_usd_per_display;
      } else if (currency === 'EUR') {
        const eurFallback =
          typeof fallbackFxOrRates === 'number' ? fallbackFxOrRates : fallbackFxOrRates?.EUR;
        scale = 1 / resolveFx(snap.fx_usd_per_eur, eurFallback);
      } else {
        scale = 1 / resolveCurrencyFxRate(currency, fallbackFxOrRates);
      }
    }
    return {
      date: snap.as_of_date,
      Brokers: Math.round(snap.brokers_usd * scale),
      Retirement: Math.round((snap.retirement_usd ?? 0) * scale),
      Cash: Math.round(snap.cash_usd * scale),
      PrimaryRE: Math.round(snap.primary_residence_net_usd * scale),
      RentalRE: Math.round(snap.rental_real_estate_net_usd * scale),
      Total: Math.round(snap.total_usd * scale),
      source: snap.source,
      coverage: snap.coverage ?? null,
    };
  });
}

/**
 * Dates whose `brokers_usd` still includes retirement money. The server splits every row whose per-account values
 * reconcile, and flags `coverage.investments_split_unverified` when a covered row had to fall back unsplit.
 */
function findCombinedSnapshotDates(history: NetWorthSummary['history']): Set<string> {
  if (!history.some((snap) => (snap.retirement_usd ?? 0) > 0)) return new Set();
  return new Set(
    history
      .filter(
        (snap) =>
          (!snap.coverage || snap.coverage.investments_split_unverified) &&
          snap.brokers_usd > 0 &&
          (snap.retirement_usd ?? 0) === 0,
      )
      .map((snap) => snap.as_of_date),
  );
}

/** Pick the Accounts filter that keeps every bank and debt account counted in the clicked row visible. */
function resolveBankClickGroup(item: InstitutionSummaryItem): AccountsGroupFilter {
  const hasDebt = (item.debt_accounts_count ?? 0) > 0 || item.debt_usd > 0;
  if (!hasDebt) return 'banks';
  return item.bank_accounts_count === 0 ? 'debt' : 'all';
}

export function filterOverviewHistoryByWindow(
  points: OverviewChartPoint[],
  windowId: OverviewHistoryWindow,
): OverviewChartPoint[] {
  if (windowId === 'ALL' || points.length <= 1) return points;
  const lastDateStr = points[points.length - 1]?.date;
  if (!lastDateStr) return points;
  const lastDate = new Date(`${lastDateStr}T00:00:00Z`);
  if (Number.isNaN(lastDate.getTime())) return points;
  const cutoff = new Date(lastDate);
  if (windowId === '6M') cutoff.setUTCMonth(cutoff.getUTCMonth() - 6);
  else if (windowId === '1Y') cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 1);
  else if (windowId === '3Y') cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 3);
  else if (windowId === '5Y') cutoff.setUTCFullYear(cutoff.getUTCFullYear() - 5);
  const cutoffStr = cutoff.toISOString().slice(0, 10);
  const filtered = points.filter((p) => p.date >= cutoffStr);
  return filtered.length >= 2 ? filtered : points;
}

interface OverviewTooltipProps {
  active?: boolean;
  payload?: ReadonlyArray<{ payload?: OverviewChartPoint }>;
  currency: CurrencyCode;
}

const OverviewHistoryTooltip: React.FC<OverviewTooltipProps> = ({ active, payload, currency }) => {
  if (!active || !payload || payload.length === 0) return null;
  const pt = payload[0]?.payload;
  if (!pt) return null;
  const cov = pt.coverage;
  return (
    <div className="fp-chart-tooltip">
      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 10, marginBottom: 4 }}>
        <strong>{pt.date}</strong>
        <span className="fp-badge" style={{ fontSize: 10 }}>
          {pt.source}
        </span>
      </div>
      <div>Brokers: {formatSignedCurrency(pt.Brokers, currency)}</div>
      <div>Retirement: {formatSignedCurrency(pt.Retirement, currency)}</div>
      <div>Cash: {formatSignedCurrency(pt.Cash, currency)}</div>
      <div>Primary RE: {formatSignedCurrency(pt.PrimaryRE, currency)}</div>
      <div>Rental RE: {formatSignedCurrency(pt.RentalRE, currency)}</div>
      <div style={{ borderTop: '1px solid var(--fp-border)', marginTop: 4, paddingTop: 4 }}>
        <strong>Total: {formatSignedCurrency(pt.Total, currency)}</strong>
      </div>
      {cov && (
        <div className="fp-kpi-sub" style={{ marginTop: 4 }}>
          Coverage: {cov.coverage_pct.toFixed(0)}% ({cov.covered_accounts}/{cov.total_accounts} accts
          {cov.total_properties > 0 ? `, ${cov.covered_properties}/${cov.total_properties} props` : ''})
        </div>
      )}
    </div>
  );
};

export const OverviewTab: React.FC<Props> = ({
  netWorth,
  currency,
  secondaryCurrency = 'EUR',
  bridge,
  dataModeResetSeq = 0,
  onLoadDemo,
  onSelectInstitution,
  canRebuildHistory = false,
  onRebuildHistory,
  onAddBalanceCheckpoint,
}) => {
  const [historyWindow, setHistoryWindow] = useState<OverviewHistoryWindow>('ALL');
  const [rebuilding, setRebuilding] = useState(false);
  const [rebuildNotice, setRebuildNotice] = useState<string | null>(null);
  const [rebuildError, setRebuildError] = useState<string | null>(null);
  const [rebuildGaps, setRebuildGaps] = useState<string[]>([]);
  const [cpAccountId, setCpAccountId] = useState('');
  const [cpDate, setCpDate] = useState('2020-12-31');
  const [cpTotal, setCpTotal] = useState('');
  const [cpCurrency, setCpCurrency] = useState('');
  const [savingCp, setSavingCp] = useState(false);
  const modeSeqRef = useRef<number>(dataModeResetSeq);
  const { busyChat, chatError, clearChatError, handoffToChat } = useChatHandoff(bridge, dataModeResetSeq);

  useEffect(() => {
    modeSeqRef.current = dataModeResetSeq;
    setRebuilding(false);
    setSavingCp(false);
    setRebuildNotice(null);
    setRebuildError(null);
    setRebuildGaps([]);
    setCpAccountId('');
    setCpTotal('');
    setCpCurrency('');
  }, [dataModeResetSeq]);

  if (!netWorth) {
    return <LoadingCard message="Loading Net Worth overview..." />;
  }

  const fx = resolveFxRates(netWorth.fx_rates_usd, netWorth.fx_usd_per_eur);
  const t = netWorth.totals;
  const retirementUsd = t.retirement_usd ?? 0;
  const isEmpty =
    t.total_usd === 0 &&
    t.brokers_usd === 0 &&
    retirementUsd === 0 &&
    t.cash_usd === 0 &&
    t.total_debt_usd === 0 &&
    netWorth.history.length === 0;

  const pieData = buildOverviewPieData(t);
  const pieTotal = pieData.reduce((sum, d) => sum + d.value, 0);

  const allChartHistory = buildOverviewChartHistory(
    netWorth.history,
    currency,
    fx,
    netWorth.display_currency,
  );
  const chartHistory = filterOverviewHistoryByWindow(allChartHistory, historyWindow);
  const combinedDates = findCombinedSnapshotDates(netWorth.history);
  const lastCombinedDate = chartHistory.filter((pt) => combinedDates.has(pt.date)).at(-1)?.date;
  const hc = netWorth.history_coverage;

  const handleRebuildClick = async () => {
    if (!onRebuildHistory || rebuilding) return;
    const startSeq = modeSeqRef.current;
    setRebuilding(true);
    setRebuildError(null);
    setRebuildNotice(null);
    try {
      const res = await onRebuildHistory('2020-01-01');
      if (modeSeqRef.current !== startSeq) return;
      if (res && typeof res === 'object') {
        if ((res as { status?: unknown }).status === 'stale_lease') {
          return;
        }
        const rep = (res as { rebuild_report?: Record<string, unknown> }).rebuild_report;
        const written = typeof rep?.snapshots_written === 'number' ? rep.snapshots_written : null;
        const start = typeof rep?.start_date === 'string' ? rep.start_date : null;
        const covSum = rep?.coverage_summary as { gaps?: string[] } | undefined;
        const repWarnings = Array.isArray(rep?.warnings) ? rep.warnings.map(String) : [];
        const combinedGaps = [
          ...(Array.isArray(covSum?.gaps) ? covSum.gaps.map(String) : []),
          ...repWarnings,
        ];
        setRebuildGaps(combinedGaps);
        setRebuildNotice(
          written !== null && start
            ? `Rebuilt ${written} snapshots starting ${start}.`
            : 'Net worth history rebuilt.',
        );
      }
    } catch (err) {
      if (modeSeqRef.current !== startSeq) return;
      setRebuildError(`Could not rebuild history: ${errMsg(err)}`);
    } finally {
      if (modeSeqRef.current === startSeq) {
        setRebuilding(false);
      }
    }
  };

  const handleSaveCheckpoint = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!onAddBalanceCheckpoint || savingCp) return;
    const acct = cpAccountId.trim();
    const dt = cpDate.trim();
    const rawTotal = cpTotal.trim();
    const num = Number(rawTotal);
    if (!acct || !dt || rawTotal === '' || !Number.isFinite(num)) {
      setRebuildError('Enter a valid account ID, date (YYYY-MM-DD), and balance.');
      return;
    }
    const startSeq = modeSeqRef.current;
    setSavingCp(true);
    setRebuildError(null);
    setRebuildNotice(null);
    try {
      const applied = await onAddBalanceCheckpoint({
        account_id: acct,
        as_of_date: dt,
        total_local: num,
        ...(cpCurrency.trim() ? { currency: cpCurrency.trim().toUpperCase() } : {}),
      });
      if (modeSeqRef.current !== startSeq || applied === false) return;
      setCpTotal('');
      setRebuildNotice(`Saved balance checkpoint for ${acct} on ${dt}.`);
    } catch (err) {
      if (modeSeqRef.current !== startSeq) return;
      setRebuildError(`Could not save balance checkpoint: ${errMsg(err)}`);
    } finally {
      if (modeSeqRef.current === startSeq) {
        setSavingCp(false);
      }
    }
  };

  const handleDiscuss = async () => {
    const summary = `Net Worth (${currency}): ${formatMoney(t.total_usd, currency, fx)} (FX ${formatFxPairLabel(currency, fx)}). Brokers: ${formatMoney(t.brokers_usd, currency, fx)}, Retirement: ${formatMoney(retirementUsd, currency, fx)}, Cash: ${formatMoney(t.cash_usd, currency, fx)}, Primary Residence Equity: ${formatMoney(t.primary_residence_net_usd, currency, fx)}, Rental RE Equity: ${formatMoney(t.rental_real_estate_net_usd, currency, fx)}, Total Debt: ${formatMoney(t.total_debt_usd, currency, fx)}.`;
    await handoffToChat(
      'Review my current net worth breakdown, currency exposure, and liquidity cushion, and highlight any risks or opportunities.',
      summary,
    );
  };

  if (isEmpty) {
    return (
      <div className="fp-card">
        <h3 className="fp-card-title">Welcome to Financial Planner</h3>
        <p>
          Your private local ledger is currently empty. Link your accounts or Google Drive statement folders in the{' '}
          <strong>Connections</strong> tab, or load the isolated anonymized Demo Dataset to explore all charts and tools right away.
        </p>
        <div className="fp-form-row">
          <button type="button" className="fp-btn fp-btn--primary" onClick={onLoadDemo}>
            <Database size={14} aria-hidden="true" /> Load Isolated Demo Dataset
          </button>
        </div>
      </div>
    );
  }

  return (
    <>
      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Total Net Worth</div>
          <div className="fp-kpi-value">{formatMoney(t.total_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {(() => {
              const altCcy: CurrencyCode =
                currency === secondaryCurrency
                  ? currency === 'USD'
                    ? 'EUR'
                    : 'USD'
                  : secondaryCurrency;
              const altVal =
                altCcy === 'EUR' && netWorth.fx_rates_usd === undefined
                  ? formatSignedCurrency(t.total_eur, 'EUR')
                  : formatMoney(t.total_usd, altCcy, fx);
              const pairTarget: CurrencyCode = currency !== 'USD' ? currency : altCcy;
              return `${altVal} • ${formatFxPairLabel(pairTarget, fx)}`;
            })()}
          </div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Brokers</div>
          <div className="fp-kpi-value">{formatMoney(t.brokers_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Taxable brokerage &amp; bond accounts</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Retirement</div>
          <div className="fp-kpi-value">{formatMoney(retirementUsd, currency, fx)}</div>
          <div className="fp-kpi-sub">401(k), IRA &amp; pension plans</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Cash & Banks</div>
          <div className="fp-kpi-value">{formatMoney(t.cash_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Net of credit card balances</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Primary Residence Equity</div>
          <div className="fp-kpi-value">{formatMoney(t.primary_residence_net_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Excluded from rental NOI</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Rental RE Equity</div>
          <div className="fp-kpi-value">{formatMoney(t.rental_real_estate_net_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Managed + self-managed rentals</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Total Debt</div>
          <div className="fp-kpi-value">{formatMoney(t.total_debt_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Mortgages + cards/loans</div>
        </div>
      </div>

      {netWorth.stale_sources.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Sources older than 24h (
            {netWorth.stale_sources.length})
          </strong>
          <span className="fp-muted">
            {netWorth.stale_sources.join(', ')} — open the Connections tab to sync on demand when connected to the appropriate VPN.
          </span>
        </div>
      )}

      {netWorth.fx_warnings && netWorth.fx_warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>FX Rate Notice:</strong> {netWorth.fx_warnings.join(' • ')}
        </div>
      )}

      <div className="fp-grid-2">
        <div className="fp-card">
          <div className="fp-card-header" style={{ flexWrap: 'wrap', gap: 6 }}>
            <h3 className="fp-card-title">Net Worth History ({currency})</h3>
            <div className="fp-controls" style={{ flexWrap: 'wrap', gap: 4 }}>
              <div className="fp-controls" role="group" aria-label="Net Worth History Timeframe">
                {HISTORY_WINDOWS.map((w) => (
                  <button
                    key={w}
                    type="button"
                    aria-pressed={historyWindow === w}
                    className={`fp-btn fp-btn--xs ${historyWindow === w ? 'fp-btn--primary' : ''}`}
                    onClick={() => setHistoryWindow(w)}
                  >
                    {w}
                  </button>
                ))}
              </div>
              {canRebuildHistory && onRebuildHistory && (
                <button
                  type="button"
                  className="fp-btn fp-btn--xs"
                  disabled={rebuilding}
                  aria-busy={rebuilding}
                  onClick={() => void handleRebuildClick()}
                >
                  <RefreshCw size={12} aria-hidden="true" className={rebuilding ? 'fp-spin' : undefined} />{' '}
                  {rebuilding ? 'Rebuilding…' : 'Rebuild History'}
                </button>
              )}
              {bridge.canMessage && (
                <button
                  type="button"
                  className="fp-btn fp-btn--xs"
                  disabled={busyChat}
                  aria-busy={busyChat}
                  onClick={() => void handleDiscuss()}
                >
                  <MessageSquare size={12} aria-hidden="true" /> Discuss in Chat
                </button>
              )}
            </div>
          </div>
          {chatError && (
            <div role="alert" className="fp-alert fp-alert--danger fp-alert--row" style={{ marginBottom: 6 }}>
              <span>{chatError}</span>
              <button type="button" className="fp-btn fp-btn--xs" onClick={clearChatError}>
                Dismiss
              </button>
            </div>
          )}
          {rebuildNotice && (
            <div role="status" aria-live="polite" className="fp-kpi-sub" style={{ marginBottom: 6 }}>
              {rebuildNotice}
            </div>
          )}
          {rebuildError && (
            <div role="alert" className="fp-alert fp-alert--warn" style={{ marginBottom: 6 }}>
              {rebuildError}
            </div>
          )}
          <div style={{ width: '100%', height: 240 }}>
            <ResponsiveContainer>
              <AreaChart data={chartHistory}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => formatCompactCurrency(Number(v) || 0, currency)} />
                <Tooltip content={<OverviewHistoryTooltip currency={currency} />} />
                <Area type="monotone" dataKey="Brokers" stackId="1" stroke={SERIES_COLORS.brokers} fill={SERIES_COLORS.brokers} fillOpacity={0.6} />
                <Area type="monotone" dataKey="Retirement" stackId="1" stroke={SERIES_COLORS.retirement} fill={SERIES_COLORS.retirement} fillOpacity={0.55} />
                <Area type="monotone" dataKey="Cash" stackId="1" stroke={SERIES_COLORS.cash} fill={SERIES_COLORS.cash} fillOpacity={0.55} />
                <Area type="monotone" dataKey="PrimaryRE" stackId="1" stroke={SERIES_COLORS.primaryRe} fill={SERIES_COLORS.primaryRe} fillOpacity={0.5} />
                <Area type="monotone" dataKey="RentalRE" stackId="1" stroke={SERIES_COLORS.rentalRe} fill={SERIES_COLORS.rentalRe} fillOpacity={0.5} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          {lastCombinedDate && (
            <div className="fp-kpi-sub" style={{ marginTop: 4 }}>
              Some snapshots through {lastCombinedDate} combine Brokers &amp; Retirement.
            </div>
          )}
          {(hc || rebuildGaps.length > 0 || onAddBalanceCheckpoint) && (
            <details style={{ marginTop: 8 }}>
              <summary className="fp-kpi-sub" style={{ cursor: 'pointer' }}>
                History Coverage &amp; Gaps
                {hc?.earliest_date
                  ? ` — Earliest: ${hc.earliest_date}${
                      typeof hc.earliest_coverage_pct === 'number'
                        ? ` (${hc.earliest_coverage_pct.toFixed(0)}% coverage)`
                        : ''
                    }`
                  : ''}
              </summary>
              <div style={{ marginTop: 6, display: 'flex', flexDirection: 'column', gap: 6 }}>
                {hc && (
                  <div className="fp-kpi-sub">
                    {hc.has_reconstructed
                      ? `${hc.reconstructed_count} reconstructed monthly snapshots from ${hc.earliest_date ?? 'N/A'} to ${hc.latest_date ?? 'N/A'}. Accounts and properties without data before their earliest known date are recorded as ${CURRENCY_META[currency].symbol}0 (zero fabrication).`
                      : 'Click "Rebuild History" to reconstruct monthly snapshots back to 2020 from local statements, real estate history, and historical market prices.'}
                  </div>
                )}
                {rebuildGaps.length > 0 && (
                  <ul className="fp-kpi-sub" style={{ margin: 0, paddingLeft: 18 }}>
                    {rebuildGaps.map((g) => (
                      <li key={g}>{g}</li>
                    ))}
                  </ul>
                )}
                {onAddBalanceCheckpoint && (
                  <form
                    onSubmit={(e) => void handleSaveCheckpoint(e)}
                    aria-label="Add Historical Balance Checkpoint"
                    className="fp-form-row"
                    style={{ alignItems: 'flex-end', flexWrap: 'wrap', gap: 6, marginTop: 4 }}
                  >
                    <input
                      aria-label="Checkpoint Account ID"
                      className="fp-input"
                      placeholder="Account ID"
                      value={cpAccountId}
                      onChange={(e) => setCpAccountId(e.target.value)}
                      style={{ width: 130 }}
                    />
                    <input
                      aria-label="Checkpoint Date"
                      type="date"
                      className="fp-input"
                      value={cpDate}
                      onChange={(e) => setCpDate(e.target.value)}
                    />
                    <input
                      aria-label="Checkpoint Total Balance"
                      type="number"
                      step="0.01"
                      className="fp-input"
                      placeholder="Total balance"
                      value={cpTotal}
                      onChange={(e) => setCpTotal(e.target.value)}
                      style={{ width: 120 }}
                    />
                    <input
                      aria-label="Checkpoint Currency"
                      className="fp-input"
                      placeholder="CCY (opt)"
                      maxLength={3}
                      value={cpCurrency}
                      onChange={(e) => setCpCurrency(e.target.value.toUpperCase())}
                      style={{ width: 72 }}
                    />
                    <button
                      type="submit"
                      className="fp-btn fp-btn--xs fp-btn--primary"
                      disabled={savingCp}
                      aria-busy={savingCp}
                    >
                      {savingCp ? 'Saving…' : 'Add Checkpoint'}
                    </button>
                  </form>
                )}
              </div>
            </details>
          )}
        </div>

        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Asset Mix & FX Attribution</h3>
          </div>
          <div style={{ width: '100%', height: 190 }}>
            <ResponsiveContainer>
              <PieChart>
                <Pie data={pieData} dataKey="value" nameKey="name" innerRadius={48} outerRadius={78} paddingAngle={2} />
                <Tooltip
                  formatter={(val: unknown) =>
                    typeof val === 'number' && Number.isFinite(val)
                      ? formatMoney(val, currency, fx)
                      : String(val ?? '—')
                  }
                />
              </PieChart>
            </ResponsiveContainer>
          </div>
          {pieData.length > 0 && (
            <div className="fp-pie-legend" role="list" aria-label="Asset Mix legend">
              {pieData.map((entry) => {
                const pct = pieTotal > 0 ? (entry.value / pieTotal) * 100 : 0;
                return (
                  <span key={entry.name} className="fp-pie-legend-item" role="listitem">
                    <span className="fp-pie-swatch" style={{ background: entry.fill }} aria-hidden="true" />
                    <span>
                      {entry.name} ({pct.toFixed(1)}%)
                    </span>
                  </span>
                );
              })}
            </div>
          )}
          {netWorth.fx_attribution_display ? (
            <div className="fp-kpi-sub">
              Latest Period ({netWorth.fx_attribution_display.from_date} →{' '}
              {netWorth.fx_attribution_display.to_date}): Organic{' '}
              {formatSignedCurrency(
                netWorth.fx_attribution_display.delta_organic,
                netWorth.fx_attribution_display.currency,
                2,
              )}{' '}
              | FX Effect{' '}
              {formatSignedCurrency(
                netWorth.fx_attribution_display.delta_fx,
                netWorth.fx_attribution_display.currency,
                2,
              )}
            </div>
          ) : (
            netWorth.fx_attribution_latest_period && (
              <div className="fp-kpi-sub">
                Latest Period ({netWorth.fx_attribution_latest_period.from_date} →{' '}
                {netWorth.fx_attribution_latest_period.to_date}): Organic{' '}
                {formatSignedCurrency(netWorth.fx_attribution_latest_period.delta_organic_eur, 'EUR', 2)} | FX Effect{' '}
                {formatSignedCurrency(netWorth.fx_attribution_latest_period.delta_fx_eur, 'EUR', 2)}
              </div>
            )
          )}
          {netWorth.dedup_excluded_accounts.length > 0 && (
            <div className="fp-kpi-sub">
              Deduplicated shadow accounts excluded: {netWorth.dedup_excluded_accounts.join(', ')}
            </div>
          )}
        </div>
      </div>

      {netWorth.institution_summary && netWorth.institution_summary.length > 0 && (() => {
        const brokerInsts = netWorth.institution_summary.filter(
          (item) => item.has_broker ?? (item.kind === 'broker' || item.kind === 'mixed'),
        );
        const retirementInsts = netWorth.institution_summary.filter(
          (item) => item.has_retirement ?? item.kind === 'retirement',
        );
        const bankInsts = netWorth.institution_summary.filter(
          (item) => item.has_bank ?? (item.kind === 'bank' || item.kind === 'mixed'),
        );
        return (
          <section className="fp-card" aria-label="Accounts by Institution">
            <div className="fp-card-header">
              <h3 className="fp-card-title">Accounts by Institution</h3>
              {onSelectInstitution && (
                <span className="fp-kpi-sub">Click an institution to inspect accounts &amp; holdings</span>
              )}
            </div>
            <div className="fp-grid-3">
              {brokerInsts.length > 0 && (
                <div className="fp-ov-inst-group" role="group" aria-label="Broker institutions">
                  <div className="fp-ov-inst-group-title">Brokers ({brokerInsts.length})</div>
                  <div className="fp-ov-inst-list">
                    {brokerInsts.map((item) => {
                      const acctCnt = item.broker_accounts_count ?? item.accounts_count;
                      const holdCnt = item.broker_holdings_count ?? item.holdings_count;
                      const valUsd = item.kind === 'mixed' ? item.brokers_usd : item.total_usd;
                      return (
                        <button
                          key={`ov-broker-${item.institution_id}`}
                          type="button"
                          className="fp-ov-inst-row"
                          disabled={!onSelectInstitution}
                          onClick={() => onSelectInstitution?.(item.institution_id, 'brokers')}
                        >
                          <span className="fp-ov-inst-main">
                            <span
                              className={`fp-status-dot ${
                                item.is_fresh_24h ? 'fp-status-dot--ok' : 'fp-status-dot--warn'
                              }`}
                              title={item.is_fresh_24h ? 'Synced within 24h' : 'Stale or not synced'}
                              aria-hidden="true"
                            />
                            <span className="fp-sr-only">
                              {item.is_fresh_24h ? 'Fresh, synced within 24 hours. ' : 'Stale or not synced. '}
                            </span>
                            <span className="fp-ov-inst-meta">
                              <strong className="fp-ov-inst-name">{item.name}</strong>
                              <span className="fp-kpi-sub">
                                {item.country_group} • {acctCnt} acct
                                {acctCnt === 1 ? '' : 's'} • {holdCnt} holding
                                {holdCnt === 1 ? '' : 's'}
                              </span>
                            </span>
                          </span>
                          <span className="fp-ov-inst-val">
                            <strong>{formatMoney(valUsd, currency, fx)}</strong>
                            {onSelectInstitution && <ChevronRight size={14} aria-hidden="true" className="fp-muted" />}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {retirementInsts.length > 0 && (
                <div className="fp-ov-inst-group" role="group" aria-label="Retirement institutions">
                  <div className="fp-ov-inst-group-title">Retirement ({retirementInsts.length})</div>
                  <div className="fp-ov-inst-list">
                    {retirementInsts.map((item) => {
                      const acctCnt = item.retirement_accounts_count ?? item.accounts_count;
                      const holdCnt = item.retirement_holdings_count ?? item.holdings_count;
                      const valUsd = item.retirement_usd ?? (item.kind === 'retirement' ? item.total_usd : 0);
                      return (
                        <button
                          key={`ov-retirement-${item.institution_id}`}
                          type="button"
                          className="fp-ov-inst-row"
                          disabled={!onSelectInstitution}
                          onClick={() => onSelectInstitution?.(item.institution_id, 'retirement')}
                        >
                          <span className="fp-ov-inst-main">
                            <span
                              className={`fp-status-dot ${
                                item.is_fresh_24h ? 'fp-status-dot--ok' : 'fp-status-dot--warn'
                              }`}
                              title={item.is_fresh_24h ? 'Synced within 24h' : 'Stale or not synced'}
                              aria-hidden="true"
                            />
                            <span className="fp-sr-only">
                              {item.is_fresh_24h ? 'Fresh, synced within 24 hours. ' : 'Stale or not synced. '}
                            </span>
                            <span className="fp-ov-inst-meta">
                              <strong className="fp-ov-inst-name">{item.name}</strong>
                              <span className="fp-kpi-sub">
                                {item.country_group} • {acctCnt} acct
                                {acctCnt === 1 ? '' : 's'} • {holdCnt} holding
                                {holdCnt === 1 ? '' : 's'}
                              </span>
                            </span>
                          </span>
                          <span className="fp-ov-inst-val">
                            <strong>{formatMoney(valUsd, currency, fx)}</strong>
                            {onSelectInstitution && <ChevronRight size={14} aria-hidden="true" className="fp-muted" />}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}

              {bankInsts.length > 0 && (
                <div className="fp-ov-inst-group" role="group" aria-label="Bank institutions">
                  <div className="fp-ov-inst-group-title">Banks &amp; Cash ({bankInsts.length})</div>
                  <div className="fp-ov-inst-list">
                    {bankInsts.map((item) => {
                      const bankNetUsd = item.total_usd - item.brokers_usd - (item.retirement_usd ?? 0);
                      const acctCnt =
                        item.bank_accounts_count !== undefined || item.debt_accounts_count !== undefined
                          ? (item.bank_accounts_count ?? 0) + (item.debt_accounts_count ?? 0)
                          : item.accounts_count;
                      return (
                        <button
                          key={`ov-bank-${item.institution_id}`}
                          type="button"
                          className="fp-ov-inst-row"
                          disabled={!onSelectInstitution}
                          onClick={() => onSelectInstitution?.(item.institution_id, resolveBankClickGroup(item))}
                        >
                          <span className="fp-ov-inst-main">
                            <span
                              className={`fp-status-dot ${
                                item.is_fresh_24h ? 'fp-status-dot--ok' : 'fp-status-dot--warn'
                              }`}
                              title={item.is_fresh_24h ? 'Synced within 24h' : 'Stale or not synced'}
                              aria-hidden="true"
                            />
                            <span className="fp-sr-only">
                              {item.is_fresh_24h ? 'Fresh, synced within 24 hours. ' : 'Stale or not synced. '}
                            </span>
                            <span className="fp-ov-inst-meta">
                              <strong className="fp-ov-inst-name">{item.name}</strong>
                              <span className="fp-kpi-sub">
                                {item.country_group} • {acctCnt} acct
                                {acctCnt === 1 ? '' : 's'}
                                {item.debt_usd > 0 ? ` • Debt ${formatMoney(item.debt_usd, currency, fx)}` : ''}
                              </span>
                            </span>
                          </span>
                          <span className="fp-ov-inst-val">
                            <strong>{formatMoney(bankNetUsd, currency, fx)}</strong>
                            {onSelectInstitution && (
                              <ChevronRight size={14} aria-hidden="true" className="fp-muted" />
                            )}
                          </span>
                        </button>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </section>
        );
      })()}
    </>
  );
};
