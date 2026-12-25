import React, { useState } from 'react';
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { keepSeriesOrder } from '../../lib/charts';
import {
  BenchmarkComparison,
  CurrencyCode,
  FxRatesUsd,
  PortfolioPerformance,
  formatMoney,
  formatSignedCurrency,
} from '../../types';
import { formatCompactCurrency } from '../../lib/format';
import { BENCH_COLOR_MAP, fmtNum, fmtPct } from './analystConstants';
import { MetricHelpTip } from './MetricHelpTip';

interface Props {
  performance: PortfolioPerformance;
  currency: CurrencyCode;
  seriesCcy: CurrencyCode;
  fx: FxRatesUsd;
  activeBenchmarks: BenchmarkComparison[];
  primaryBenchmarkObj: BenchmarkComparison | null;
}

export const AnalystOverviewView: React.FC<Props> = ({
  performance,
  currency,
  seriesCcy,
  fx,
  activeBenchmarks,
  primaryBenchmarkObj,
}) => {
  const [overlayDrawdownBenchmarks, setOverlayDrawdownBenchmarks] = useState(false);

  const m = performance.metrics;
  const xray = performance.xray;
  const fxAttr = performance.fx_attribution ?? null;
  const conc = xray.concentration;

  const hasBenchmarkDrawdowns =
    activeBenchmarks.length > 0 &&
    performance.underwater_series.some((row) =>
      activeBenchmarks.some((b) => typeof row[b.symbol] === 'number'),
    );

  return (
    <>
      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Time-Weighted Return (TWR)</span>
            <MetricHelpTip metricKey="twr" />
          </div>
          <div className="fp-kpi-value">{fmtPct(m.twr_pct)}</div>
          <div className="fp-kpi-sub">
            {fxAttr
              ? `USD ${fmtPct(fxAttr.local_usd_twr_pct)} • FX ${fmtPct(fxAttr.fx_impact_pct)}`
              : 'Cashflow-independent return'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Money-Weighted (XIRR)</span>
            <MetricHelpTip metricKey="xirr" />
          </div>
          <div className="fp-kpi-value">{fmtPct(m.xirr_pct)}</div>
          <div className="fp-kpi-sub">
            {m.timing_gap_pct !== null && m.timing_gap_pct !== undefined
              ? `Timing gap vs. CAGR: ${fmtPct(m.timing_gap_pct)}`
              : 'Annualized investor IRR'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>CAGR (Annualized)</span>
            <MetricHelpTip metricKey="cagr" />
          </div>
          <div className="fp-kpi-value">{fmtPct(m.cagr_pct)}</div>
          <div className="fp-kpi-sub">
            {m.cagr_pct === null
              ? 'Requires ≥ 30 days'
              : `${performance.timeframe} annualized${
                  m.calmar_ratio !== null && m.calmar_ratio !== undefined
                    ? ` • Calmar ${fmtNum(m.calmar_ratio)}`
                    : ''
                }`}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Sharpe / Sortino</span>
            <MetricHelpTip metricKey="sharpe" />
          </div>
          <div className="fp-kpi-value">
            {fmtNum(m.sharpe_ratio)} / {fmtNum(m.sortino_ratio)}
          </div>
          <div className="fp-kpi-sub">
            Vol: {fmtPct(m.volatility_pct, false)}
            {m.omega_ratio !== null && m.omega_ratio !== undefined ? ` • Omega ${fmtNum(m.omega_ratio)}` : ''}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Alpha / Beta / R²</span>
            <MetricHelpTip metricKey="capm" />
          </div>
          <div className="fp-kpi-value fp-kpi-value--compact">
            {primaryBenchmarkObj
              ? `${fmtPct(primaryBenchmarkObj.alpha_ann_pct, true, 1)} / ${fmtNum(primaryBenchmarkObj.beta)} / ${fmtPct(primaryBenchmarkObj.r_squared_pct, false, 0)}`
              : '—'}
          </div>
          <div className="fp-kpi-sub">
            {primaryBenchmarkObj ? (
              <>
                vs. {primaryBenchmarkObj.label}
                {primaryBenchmarkObj.observations ? ` (${primaryBenchmarkObj.observations}p)` : ''}
                {primaryBenchmarkObj.low_r_squared && (
                  <span className="fp-badge fp-badge--warn" style={{ marginLeft: 5 }}>
                    Low fit
                  </span>
                )}
              </>
            ) : (
              'Select an available benchmark'
            )}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Up / Down Capture</span>
            <MetricHelpTip metricKey="capture" />
          </div>
          <div className="fp-kpi-value fp-kpi-value--compact">
            {primaryBenchmarkObj
              ? `${fmtPct(primaryBenchmarkObj.up_capture_pct, false, 0)} / ${fmtPct(primaryBenchmarkObj.down_capture_pct, false, 0)}`
              : '—'}
          </div>
          <div className="fp-kpi-sub">
            {primaryBenchmarkObj ? (
              primaryBenchmarkObj.capture_ratio !== null && primaryBenchmarkObj.capture_ratio !== undefined ? (
                `Ratio ${fmtNum(primaryBenchmarkObj.capture_ratio)}× • Batting ${fmtPct(primaryBenchmarkObj.batting_average_pct, false, 0)}`
              ) : primaryBenchmarkObj.down_capture_pct !== null &&
                primaryBenchmarkObj.down_capture_pct !== undefined &&
                primaryBenchmarkObj.down_capture_pct < 0 ? (
                `Gained in down periods • Batting ${fmtPct(primaryBenchmarkObj.batting_average_pct, false, 0)}`
              ) : (
                `Batting ${fmtPct(primaryBenchmarkObj.batting_average_pct, false, 0)} vs. ${primaryBenchmarkObj.label}`
              )
            ) : (
              'Requires benchmark overlap'
            )}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Max Drawdown</span>
            <MetricHelpTip metricKey="max_drawdown" />
          </div>
          <div className="fp-kpi-value">{fmtPct(m.max_drawdown_pct, false)}</div>
          <div className="fp-kpi-sub">
            {m.drawdown_detail
              ? `${m.drawdown_detail.peak_date} → ${m.drawdown_detail.trough_date}${
                  m.drawdown_detail.recovery_days !== null
                    ? ` (${m.drawdown_detail.recovery_days}d)`
                    : ' (unrecovered)'
                }`
              : 'No drawdown in window'}
            {m.ulcer_index_pct !== null && m.ulcer_index_pct !== undefined
              ? ` • Ulcer ${fmtPct(m.ulcer_index_pct, false)}`
              : ''}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title fp-card-title--with-help">
            <span>Weighted MER / Yield</span>
            <MetricHelpTip metricKey="mer_yield" />
          </div>
          <div className="fp-kpi-value fp-kpi-value--compact">
            {xray.weighted_expense_ratio_bps.toFixed(1)} bps / {xray.weighted_dividend_yield_pct.toFixed(2)}%
          </div>
          <div className="fp-kpi-sub">
            Fees ~{formatMoney(xray.estimated_annual_fee_usd, currency, fx)}/yr • Div ~
            {formatMoney(xray.estimated_annual_dividends_usd, currency, fx)}/yr
            {conc && conc.effective_holdings_count > 0 ? ` • N_eff ${conc.effective_holdings_count.toFixed(1)}` : ''}
          </div>
        </div>
      </div>

      {performance.growth_series.length >= 2 && (
        <div className="fp-grid-2">
          <div className="fp-card">
            <h3 className="fp-card-title">Growth of 10,000 ({seriesCcy})</h3>
            <div style={{ width: '100%', height: 245 }}>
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
            <div className="fp-card-header" style={{ marginBottom: 4 }}>
              <h3 className="fp-card-title" style={{ margin: 0 }}>
                Underwater Drawdown (%)
              </h3>
              {hasBenchmarkDrawdowns && (
                <label className="fp-checkbox-label" style={{ fontSize: 11 }}>
                  <input
                    type="checkbox"
                    checked={overlayDrawdownBenchmarks}
                    onChange={(e) => setOverlayDrawdownBenchmarks(e.target.checked)}
                  />
                  <span>Overlay benchmarks</span>
                </label>
              )}
            </div>
            <div style={{ width: '100%', height: 245 }}>
              <ResponsiveContainer>
                <ComposedChart data={performance.underwater_series}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                  <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => `${v}%`} domain={['auto', 0]} />
                  <Tooltip
                    itemSorter={keepSeriesOrder}
                    formatter={(val: unknown) => (typeof val === 'number' ? `${val.toFixed(2)}%` : String(val ?? '—'))}
                  />
                  {overlayDrawdownBenchmarks && <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />}
                  <Area
                    type="monotone"
                    dataKey="drawdown_pct"
                    name="Portfolio"
                    stroke="#dc2626"
                    fill="#dc2626"
                    fillOpacity={0.22}
                  />
                  {overlayDrawdownBenchmarks &&
                    activeBenchmarks.map((b) => (
                      <Line
                        key={b.symbol}
                        type="monotone"
                        dataKey={b.symbol}
                        name={b.label}
                        stroke={BENCH_COLOR_MAP[b.symbol] || '#64748b'}
                        strokeWidth={1.5}
                        strokeDasharray="4 2"
                        dot={false}
                        connectNulls={false}
                      />
                    ))}
                </ComposedChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
