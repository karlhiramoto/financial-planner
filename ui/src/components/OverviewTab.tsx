import React from 'react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  Cell,
  Pie,
  PieChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { MessageSquare, AlertTriangle, Database, ChevronRight } from 'lucide-react';
import { CurrencyCode, HostBridge, NetWorthSummary, formatMoney, formatSignedCurrency } from '../types';
import { resolveFx } from '../lib/format';

interface Props {
  netWorth: NetWorthSummary | null;
  currency: CurrencyCode;
  bridge: HostBridge;
  onLoadDemo: () => Promise<void>;
  onSelectInstitution?: (institutionId: string) => void;
}

const PIE_COLORS = ['#0d9488', '#3b82f6', '#8b5cf6', '#f59e0b'];

export function buildOverviewChartHistory(
  history: NetWorthSummary['history'],
  currency: CurrencyCode,
  fallbackFx: number,
) {
  return history.map((snap) => {
    const scale = currency === 'EUR' ? 1 / resolveFx(snap.fx_usd_per_eur, fallbackFx) : 1;
    return {
      date: snap.as_of_date,
      Brokers: Math.round(snap.brokers_usd * scale),
      Cash: Math.round(snap.cash_usd * scale),
      PrimaryRE: Math.round(snap.primary_residence_net_usd * scale),
      RentalRE: Math.round(snap.rental_real_estate_net_usd * scale),
    };
  });
}

export const OverviewTab: React.FC<Props> = ({
  netWorth,
  currency,
  bridge,
  onLoadDemo,
  onSelectInstitution,
}) => {
  if (!netWorth) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading Net Worth overview...</p>
      </div>
    );
  }

  const fx = resolveFx(netWorth.fx_usd_per_eur);
  const t = netWorth.totals;
  const isEmpty =
    t.total_usd === 0 &&
    t.brokers_usd === 0 &&
    t.cash_usd === 0 &&
    t.total_debt_usd === 0 &&
    netWorth.history.length === 0;

  const pieData = [
    { name: 'Brokers & Retirement', value: Math.max(0, t.brokers_usd) },
    { name: 'Cash & Liquid', value: Math.max(0, t.cash_usd) },
    { name: 'Primary Residence Equity', value: Math.max(0, t.primary_residence_net_usd) },
    { name: 'Rental RE Equity', value: Math.max(0, t.rental_real_estate_net_usd) },
  ].filter((d) => d.value > 0);

  const chartHistory = buildOverviewChartHistory(netWorth.history, currency, fx);

  const handleDiscuss = async () => {
    const summary = `Net Worth (${currency}): ${formatMoney(t.total_usd, currency, fx)} (FX EUR/USD ${fx.toFixed(4)}). Brokers: ${formatMoney(t.brokers_usd, currency, fx)}, Cash: ${formatMoney(t.cash_usd, currency, fx)}, Primary Residence Equity: ${formatMoney(t.primary_residence_net_usd, currency, fx)}, Rental RE Equity: ${formatMoney(t.rental_real_estate_net_usd, currency, fx)}, Total Debt: ${formatMoney(t.total_debt_usd, currency, fx)}.`;
    if (bridge.canUpdateContext) {
      await bridge.updateModelContext(summary);
    }
    if (bridge.canMessage) {
      await bridge.sendMessage('Review my current net worth breakdown, currency exposure, and liquidity cushion, and highlight any risks or opportunities.');
    }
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
            {currency === 'USD'
              ? formatSignedCurrency(t.total_eur, 'EUR')
              : formatSignedCurrency(t.total_usd, 'USD')}{' '}
            • EUR/USD {fx.toFixed(4)}
          </div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Brokers & Pensions</div>
          <div className="fp-kpi-value">{formatMoney(t.brokers_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">Investable securities + brokerage cash</div>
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
          <div className="fp-card-header">
            <h3 className="fp-card-title">Net Worth History ({currency})</h3>
            {bridge.canMessage && (
              <button type="button" className="fp-btn" onClick={handleDiscuss}>
                <MessageSquare size={13} aria-hidden="true" /> Discuss in Chat
              </button>
            )}
          </div>
          <div style={{ width: '100%', height: 240 }}>
            <ResponsiveContainer>
              <AreaChart data={chartHistory}>
                <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => `${Math.round(v / 1000)}k`} />
                <Tooltip formatter={(val: number) => formatSignedCurrency(val, currency)} />
                <Area type="monotone" dataKey="Brokers" stackId="1" stroke="#0d9488" fill="#0d9488" fillOpacity={0.6} />
                <Area type="monotone" dataKey="Cash" stackId="1" stroke="#3b82f6" fill="#3b82f6" fillOpacity={0.55} />
                <Area type="monotone" dataKey="PrimaryRE" stackId="1" stroke="#8b5cf6" fill="#8b5cf6" fillOpacity={0.5} />
                <Area type="monotone" dataKey="RentalRE" stackId="1" stroke="#f59e0b" fill="#f59e0b" fillOpacity={0.5} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Asset Mix & FX Attribution</h3>
          </div>
          <div style={{ width: '100%', height: 190 }}>
            <ResponsiveContainer>
              <PieChart>
                <Pie data={pieData} dataKey="value" nameKey="name" innerRadius={48} outerRadius={78} paddingAngle={2}>
                  {pieData.map((entry, idx) => (
                    <Cell key={entry.name} fill={PIE_COLORS[idx % PIE_COLORS.length]} />
                  ))}
                </Pie>
                <Tooltip formatter={(val: number) => formatMoney(val, currency, fx)} />
              </PieChart>
            </ResponsiveContainer>
          </div>
          {netWorth.fx_attribution_latest_period && (
            <div className="fp-kpi-sub">
              Latest Period ({netWorth.fx_attribution_latest_period.from_date} →{' '}
              {netWorth.fx_attribution_latest_period.to_date}): Organic{' '}
              {formatSignedCurrency(netWorth.fx_attribution_latest_period.delta_organic_eur, 'EUR', 2)} | FX Effect{' '}
              {formatSignedCurrency(netWorth.fx_attribution_latest_period.delta_fx_eur, 'EUR', 2)}
            </div>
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
          (item) => item.kind === 'broker' || item.kind === 'mixed',
        );
        const bankInsts = netWorth.institution_summary.filter(
          (item) => item.kind === 'bank' || item.kind === 'mixed',
        );
        return (
          <section className="fp-card" aria-label="Accounts by Institution">
            <div className="fp-card-header">
              <h3 className="fp-card-title">Accounts by Institution</h3>
              {onSelectInstitution && (
                <span className="fp-kpi-sub">Click an institution to inspect accounts &amp; holdings</span>
              )}
            </div>
            <div className="fp-grid-2">
              {brokerInsts.length > 0 && (
                <div className="fp-ov-inst-group" role="group" aria-label="Broker institutions">
                  <div className="fp-ov-inst-group-title">Brokers &amp; Pensions ({brokerInsts.length})</div>
                  <div className="fp-ov-inst-list">
                    {brokerInsts.map((item) => (
                      <button
                        key={`ov-broker-${item.institution_id}`}
                        type="button"
                        className="fp-ov-inst-row"
                        disabled={!onSelectInstitution}
                        onClick={() => onSelectInstitution?.(item.institution_id)}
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
                              {item.country_group} • {item.accounts_count} acct
                              {item.accounts_count === 1 ? '' : 's'} • {item.holdings_count} holding
                              {item.holdings_count === 1 ? '' : 's'}
                            </span>
                          </span>
                        </span>
                        <span className="fp-ov-inst-val">
                          <strong>
                            {formatMoney(
                              item.kind === 'mixed' ? item.brokers_usd : item.total_usd,
                              currency,
                              fx,
                            )}
                          </strong>
                          {onSelectInstitution && <ChevronRight size={14} aria-hidden="true" className="fp-muted" />}
                        </span>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {bankInsts.length > 0 && (
                <div className="fp-ov-inst-group" role="group" aria-label="Bank institutions">
                  <div className="fp-ov-inst-group-title">Banks &amp; Cash ({bankInsts.length})</div>
                  <div className="fp-ov-inst-list">
                    {bankInsts.map((item) => {
                      const bankNetUsd = item.total_usd - item.brokers_usd;
                      return (
                        <button
                          key={`ov-bank-${item.institution_id}`}
                          type="button"
                          className="fp-ov-inst-row"
                          disabled={!onSelectInstitution}
                          onClick={() => onSelectInstitution?.(item.institution_id)}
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
                                {item.country_group} • {item.accounts_count} acct
                                {item.accounts_count === 1 ? '' : 's'}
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
