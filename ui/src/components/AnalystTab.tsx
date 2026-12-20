import React, { useState } from 'react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { keepSeriesOrder } from '../lib/charts';
import { AlertTriangle, MessageSquare, TrendingUp } from 'lucide-react';
import {
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  PortfolioPerformance,
  TimeframeId,
  XRaySlice,
  formatMoney,
  formatSignedCurrency,
} from '../types';
import { errMsg, formatCompactCurrency, formatFxPairLabel, formatPct, resolveFxRates } from '../lib/format';
import { LoadingCard } from './LoadingCard';

interface Props {
  performance: PortfolioPerformance | null;
  currency: CurrencyCode;
  timeframe: TimeframeId;
  selectedBenchmarks: string[];
  bridge: HostBridge;
  onChangeFilters: (timeframe: TimeframeId, benchmarks: string[]) => Promise<void>;
}

const TIMEFRAMES: TimeframeId[] = ['1M', '3M', 'YTD', '1Y', '3Y', '5Y', 'ALL'];

const BENCHMARK_OPTIONS: Array<{ symbol: string; label: string; color: string }> = [
  { symbol: '^GSPC', label: 'S&P 500', color: '#3b82f6' },
  { symbol: '^NDX', label: 'Nasdaq-100', color: '#8b5cf6' },
  { symbol: 'VT', label: 'MSCI World', color: '#f59e0b' },
  { symbol: 'VGK', label: 'MSCI Europe', color: '#ec4899' },
  { symbol: 'AGG', label: 'US Bonds', color: '#64748b' },
  { symbol: '60/40', label: '60/40', color: '#10b981' },
];

const BENCH_COLOR_MAP: Record<string, string> = Object.fromEntries(
  BENCHMARK_OPTIONS.map((b) => [b.symbol, b.color]),
);

function fmtPct(val: number | null | undefined, signed = true): string {
  return formatPct(val, 2, signed);
}

function fmtNum(val: number | null | undefined, decimals = 2): string {
  if (val === null || val === undefined || Number.isNaN(val)) return '—';
  return val.toFixed(decimals);
}

const BreakdownBars: React.FC<{
  title: string;
  slices: XRaySlice[];
  currency: CurrencyCode;
  fx: FxRatesUsd;
}> = ({ title, slices, currency, fx }) => (
  <div className="fp-card">
    <h3 className="fp-card-title">{title}</h3>
    {slices.length === 0 ? (
      <p className="fp-kpi-sub" style={{ margin: 0 }}>
        No holdings classified yet.
      </p>
    ) : (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
        {slices.slice(0, 6).map((s) => (
          <div key={s.name}>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
              <strong>{s.name}</strong>
              <span className="fp-muted">
                {s.weight_pct.toFixed(1)}% ({formatMoney(s.value_usd, currency, fx)})
              </span>
            </div>
            <div className="fp-bar-track" aria-hidden="true">
              <div
                className="fp-bar-fill"
                style={{ width: `${Math.min(100, Math.max(2, s.weight_pct))}%` }}
              />
            </div>
          </div>
        ))}
      </div>
    )}
  </div>
);

export const AnalystTab: React.FC<Props> = ({
  performance,
  currency,
  timeframe,
  selectedBenchmarks,
  bridge,
  onChangeFilters,
}) => {
  const [busyFilters, setBusyFilters] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  if (!performance) {
    return <LoadingCard message="Loading Portfolio Analyst & benchmark comparisons..." />;
  }

  const fx = resolveFxRates(performance.fx_rates_usd, performance.fx_usd_per_eur);
  // Format pre-converted chart series in performance.currency so symbols never desync during an in-flight toggle!
  const seriesCcy: CurrencyCode = performance.currency || currency;
  const m = performance.metrics;
  const xray = performance.xray;
  const activeBenchmarks = performance.benchmarks.filter((b) => b.available);

  const applyFilterChange = async (nextTf: TimeframeId, nextBench: string[]) => {
    setBusyFilters(true);
    setActionError(null);
    try {
      await onChangeFilters(nextTf, nextBench);
    } catch (err) {
      setActionError(errMsg(err));
    } finally {
      setBusyFilters(false);
    }
  };

  const handleToggleBenchmark = async (sym: string) => {
    const exists = selectedBenchmarks.includes(sym);
    let next: string[];
    if (exists) {
      next = selectedBenchmarks.length > 1 ? selectedBenchmarks.filter((s) => s !== sym) : selectedBenchmarks;
    } else {
      next = [...selectedBenchmarks, sym];
    }
    await applyFilterChange(timeframe, next);
  };

  const handleDiscuss = async () => {
    setActionError(null);
    try {
      const benchSummary = activeBenchmarks
        .map(
          (b) =>
            `${b.label}: ${fmtPct(b.total_return_pct)} (Port. Beta ${fmtNum(b.beta)}, Port. Alpha ${fmtPct(b.alpha_ann_pct)}, Port. Excess ${fmtPct(b.excess_return_pct)})`,
        )
        .join('; ');
      const ctx = `Portfolio Analyst (${performance.timeframe}, ${seriesCcy}, ${formatFxPairLabel(seriesCcy, fx)}): TWR ${fmtPct(m.twr_pct)}, XIRR ${fmtPct(m.xirr_pct)}, CAGR ${fmtPct(m.cagr_pct)}, Vol ${fmtPct(m.volatility_pct, false)}, Sharpe ${fmtNum(m.sharpe_ratio)}, Sortino ${fmtNum(m.sortino_ratio)}, MaxDD ${fmtPct(m.max_drawdown_pct, false)}. Weighted MER: ${xray.weighted_expense_ratio_bps.toFixed(1)} bps (${formatMoney(xray.estimated_annual_fee_usd, currency, fx)}/yr), Yield: ${xray.weighted_dividend_yield_pct.toFixed(2)}%. Benchmarks: ${benchSummary || 'none'}.`;
      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          `Analyze my ${performance.timeframe} portfolio performance vs. ${selectedBenchmarks.join(', ')}, risk-adjusted returns (Sharpe, Sortino, drawdown, Beta/Alpha), fee drag, and concentration risks.`,
        );
      }
    } catch (err) {
      setActionError(`Could not send analysis to chat: ${errMsg(err)}`);
    }
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <TrendingUp size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Portfolio Analyst & Benchmarks
          </h3>
          {bridge.canMessage && (
            <button type="button" className="fp-btn fp-btn--primary" onClick={handleDiscuss}>
              <MessageSquare size={13} aria-hidden="true" /> Discuss Analysis in Chat
            </button>
          )}
        </div>

        <div className="fp-form-row" role="group" aria-label="Timeframe Selector">
          <span className="fp-kpi-sub">Window:</span>
          {TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              type="button"
              disabled={busyFilters}
              aria-pressed={timeframe === tf}
              className={`fp-btn ${timeframe === tf ? 'fp-btn--primary' : ''}`}
              onClick={() => applyFilterChange(tf, selectedBenchmarks)}
            >
              {tf}
            </button>
          ))}
        </div>

        <div className="fp-form-row" role="group" aria-label="Benchmark Toggles">
          <span className="fp-kpi-sub">Benchmarks:</span>
          {BENCHMARK_OPTIONS.map((b) => {
            const active = selectedBenchmarks.includes(b.symbol);
            return (
              <button
                key={b.symbol}
                type="button"
                disabled={busyFilters}
                aria-pressed={active}
                className={`fp-btn ${active ? 'fp-btn--primary' : ''}`}
                onClick={() => handleToggleBenchmark(b.symbol)}
              >
                {b.label}
              </button>
            );
          })}
        </div>

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError}
          </div>
        )}

        <div className="fp-kpi-sub">
          {performance.start_date && performance.end_date
            ? `Period: ${performance.start_date} → ${performance.end_date} (${performance.data_points} ${performance.series_frequency} points • Display ${seriesCcy} • Risk-free ${performance.risk_free_rate_pct.toFixed(1)}%)`
            : 'Load demo data or sync brokers + GLOBAL market benchmarks to populate historical performance.'}
        </div>
      </div>

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Time-Weighted Return (TWR)</div>
          <div className="fp-kpi-value">{fmtPct(m.twr_pct)}</div>
          <div className="fp-kpi-sub">Cashflow-independent return</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Money-Weighted (XIRR)</div>
          <div className="fp-kpi-value">{fmtPct(m.xirr_pct)}</div>
          <div className="fp-kpi-sub">Annualized investor IRR</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">CAGR (Annualized)</div>
          <div className="fp-kpi-value">{fmtPct(m.cagr_pct)}</div>
          <div className="fp-kpi-sub">{m.cagr_pct === null ? 'Requires ≥ 30 days' : `${performance.timeframe} annualized`}</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Sharpe / Sortino</div>
          <div className="fp-kpi-value">
            {fmtNum(m.sharpe_ratio)} / {fmtNum(m.sortino_ratio)}
          </div>
          <div className="fp-kpi-sub">Volatility: {fmtPct(m.volatility_pct, false)}</div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Max Drawdown</div>
          <div className="fp-kpi-value">{fmtPct(m.max_drawdown_pct, false)}</div>
          <div className="fp-kpi-sub">
            {m.drawdown_detail
              ? `${m.drawdown_detail.peak_date} → ${m.drawdown_detail.trough_date}${
                  m.drawdown_detail.recovery_days !== null ? ` (${m.drawdown_detail.recovery_days}d recovery)` : ' (unrecovered)'
                }`
              : 'No drawdown in window'}
          </div>
        </div>
        <div className="fp-card">
          <div className="fp-card-title">Weighted MER / Yield</div>
          <div className="fp-kpi-value">
            {xray.weighted_expense_ratio_bps.toFixed(1)} bps / {xray.weighted_dividend_yield_pct.toFixed(2)}%
          </div>
          <div className="fp-kpi-sub">
            Fees ~{formatMoney(xray.estimated_annual_fee_usd, currency, fx)}/yr • Div ~
            {formatMoney(xray.estimated_annual_dividends_usd, currency, fx)}/yr
          </div>
        </div>
      </div>

      {performance.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Data & Alignment Notes
          </strong>
          {performance.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      {xray.concentration_alerts.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>Single-Stock Concentration Alert ({xray.concentration_alerts.length})</strong>
          {xray.concentration_alerts.map((a) => (
            <span key={a.ticker}>
              • <strong>{a.ticker}</strong> ({a.name}): {a.weight_pct.toFixed(1)}% ({formatMoney(a.value_usd, currency, fx)}) — {a.note}
            </span>
          ))}
        </div>
      )}

      {performance.growth_series.length >= 2 && (
        <div className="fp-grid-2">
          <div className="fp-card">
            <h3 className="fp-card-title">Growth of 10,000 ({seriesCcy})</h3>
            <div style={{ width: '100%', height: 240 }}>
              <ResponsiveContainer>
                <LineChart data={performance.growth_series}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                  <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => formatCompactCurrency(v, seriesCcy)} />
                  <Tooltip
                    itemSorter={keepSeriesOrder}
                    formatter={(val: unknown) =>
                      typeof val === 'number' ? formatSignedCurrency(val, seriesCcy, 0) : String(val ?? '—')
                    }
                  />
                  <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                  <Line
                    type="monotone"
                    dataKey="portfolio"
                    name="Portfolio"
                    stroke="#0d9488"
                    strokeWidth={2.4}
                    dot={false}
                  />
                  {activeBenchmarks.map((b) => (
                    <Line
                      key={b.symbol}
                      type="monotone"
                      dataKey={b.symbol}
                      name={b.label}
                      stroke={BENCH_COLOR_MAP[b.symbol] || '#64748b'}
                      strokeWidth={1.7}
                      strokeDasharray="4 2"
                      dot={false}
                      connectNulls={false}
                    />
                  ))}
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>

          <div className="fp-card">
            <h3 className="fp-card-title">Underwater Drawdown (%)</h3>
            <div style={{ width: '100%', height: 240 }}>
              <ResponsiveContainer>
                <AreaChart data={performance.underwater_series}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                  <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => `${v}%`} domain={['auto', 0]} />
                  <Tooltip
                    formatter={(val: unknown) => (typeof val === 'number' ? `${val.toFixed(2)}%` : String(val ?? '—'))}
                  />
                  <Area
                    type="monotone"
                    dataKey="drawdown_pct"
                    name="Drawdown"
                    stroke="#dc2626"
                    fill="#dc2626"
                    fillOpacity={0.25}
                  />
                </AreaChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>
      )}

      {performance.benchmarks.length > 0 && (
        <div className="fp-card">
          <h3 className="fp-card-title">Risk & Benchmark Comparison Table</h3>
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th>Series</th>
                  <th className="num">Return</th>
                  <th className="num">CAGR</th>
                  <th className="num">Vol</th>
                  <th className="num">Sharpe</th>
                  <th className="num">Max DD</th>
                  <th className="num">Port. Beta</th>
                  <th className="num">Port. Alpha</th>
                  <th className="num">Corr</th>
                  <th className="num">Port. Excess</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>
                    <strong>Portfolio</strong>
                  </td>
                  <td className="num">{fmtPct(m.twr_pct)}</td>
                  <td className="num">{fmtPct(m.cagr_pct)}</td>
                  <td className="num">{fmtPct(m.volatility_pct, false)}</td>
                  <td className="num">{fmtNum(m.sharpe_ratio)}</td>
                  <td className="num">{fmtPct(m.max_drawdown_pct, false)}</td>
                  <td className="num">—</td>
                  <td className="num">—</td>
                  <td className="num">—</td>
                  <td className="num">—</td>
                </tr>
                {performance.benchmarks.map((b) => (
                  <tr key={b.symbol}>
                    <td>
                      <strong>{b.label}</strong>{' '}
                      <span className="fp-muted">({b.symbol})</span>
                      {!b.available && <span className="fp-badge fp-badge--warn" style={{ marginLeft: 6 }}>No Data</span>}
                    </td>
                    <td className="num">{fmtPct(b.total_return_pct)}</td>
                    <td className="num">{fmtPct(b.cagr_pct)}</td>
                    <td className="num">{fmtPct(b.volatility_pct, false)}</td>
                    <td className="num">{fmtNum(b.sharpe_ratio)}</td>
                    <td className="num">{fmtPct(b.max_drawdown_pct, false)}</td>
                    <td className="num">{fmtNum(b.beta)}</td>
                    <td className="num">{fmtPct(b.alpha_ann_pct)}</td>
                    <td className="num">{fmtNum(b.correlation)}</td>
                    <td className="num">{fmtPct(b.excess_return_pct)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="fp-grid">
        <BreakdownBars title="Currency Exposure" slices={xray.currency_breakdown} currency={currency} fx={fx} />
        <BreakdownBars title="Geography X-Ray" slices={xray.geography_breakdown} currency={currency} fx={fx} />
        <BreakdownBars title="Sector X-Ray" slices={xray.sector_breakdown} currency={currency} fx={fx} />
      </div>

      {xray.top_holdings.length > 0 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Top Holdings X-Ray ({xray.holdings_count} unique tickers)</h3>
            <span className="fp-kpi-sub">
              Investable Total: {formatMoney(xray.total_investable_usd, currency, fx)}
            </span>
          </div>
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th>Ticker</th>
                  <th>Name</th>
                  <th>Category</th>
                  <th className="num">Weight</th>
                  <th className="num">Value ({currency})</th>
                  <th className="num">Unrealized</th>
                  <th className="num">MER</th>
                  <th className="num">Yield</th>
                </tr>
              </thead>
              <tbody>
                {xray.top_holdings.map((h) => (
                  <tr key={h.ticker}>
                    <td>
                      <code>{h.ticker}</code>
                    </td>
                    <td>{h.name}</td>
                    <td className="fp-muted">{h.category}</td>
                    <td className="num">{h.weight_pct.toFixed(1)}%</td>
                    <td className="num">{formatMoney(h.value_usd, currency, fx)}</td>
                    <td className="num">
                      {h.unrealized_gain_usd !== null
                        ? `${formatMoney(h.unrealized_gain_usd, currency, fx)} (${fmtPct(h.unrealized_gain_pct)})`
                        : '—'}
                    </td>
                    <td className="num">{h.expense_ratio_bps !== null ? `${h.expense_ratio_bps} bps` : '—'}</td>
                    <td className="num">{h.dividend_yield_pct !== null ? `${h.dividend_yield_pct.toFixed(1)}%` : '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="fp-kpi-sub">{performance.advisory_disclaimer}</div>
    </>
  );
};
