import React, { useMemo, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  Legend,
  Line,
  LineChart,
  ReferenceLine,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
  ZAxis,
} from 'recharts';
import { keepSeriesOrder } from '../../lib/charts';
import { BenchmarkComparison, PortfolioPerformance } from '../../types';
import {
  BENCH_COLOR_MAP,
  MONTH_LABELS,
  benchmarkShortLabel,
  fmtNum,
  fmtPct,
} from './analystConstants';

type RollingMetricKey = 'beta' | 'alpha_ann_pct' | 'r_squared_pct' | 'sharpe_ratio' | 'volatility_pct';

const ROLLING_OPTIONS: ReadonlyArray<{
  key: RollingMetricKey;
  label: string;
  unit: 'pct' | 'num';
  refLine?: number;
  needsBenchmark: boolean;
}> = [
  { key: 'beta', label: 'Beta', unit: 'num', refLine: 1.0, needsBenchmark: true },
  { key: 'alpha_ann_pct', label: 'Alpha (%)', unit: 'pct', refLine: 0.0, needsBenchmark: true },
  { key: 'r_squared_pct', label: 'R² (%)', unit: 'pct', refLine: 50.0, needsBenchmark: true },
  { key: 'sharpe_ratio', label: 'Sharpe', unit: 'num', refLine: 0.0, needsBenchmark: false },
  { key: 'volatility_pct', label: 'Vol (%)', unit: 'pct', needsBenchmark: false },
];

interface ScatterPoint {
  name: string;
  symbol: string;
  vol: number;
  ret: number;
  sharpe: number | null;
  beta: number | null;
  r2: number | null;
  color: string;
}

function corrCellClass(val: number | null | undefined, isDiagonal: boolean): string {
  if (isDiagonal) return 'fp-corr-cell fp-corr-cell--diag';
  if (val === null || val === undefined || !Number.isFinite(val)) return 'fp-corr-cell fp-corr-cell--empty';
  if (val >= 0.75) return 'fp-corr-cell fp-corr-cell--pos-strong';
  if (val >= 0.35) return 'fp-corr-cell fp-corr-cell--pos-mid';
  if (val <= -0.35) return 'fp-corr-cell fp-corr-cell--neg-strong';
  if (val < -0.1) return 'fp-corr-cell fp-corr-cell--neg-mid';
  return 'fp-corr-cell fp-corr-cell--neutral';
}

function returnCellClass(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return 'fp-ret-cell fp-ret-cell--empty';
  if (val >= 4.0) return 'fp-ret-cell fp-ret-cell--pos-strong';
  if (val > 0.0) return 'fp-ret-cell fp-ret-cell--pos';
  if (val <= -4.0) return 'fp-ret-cell fp-ret-cell--neg-strong';
  if (val < 0.0) return 'fp-ret-cell fp-ret-cell--neg';
  return 'fp-ret-cell fp-ret-cell--neutral';
}

interface Props {
  performance: PortfolioPerformance;
  activeBenchmarks: BenchmarkComparison[];
  primaryBenchmarkObj: BenchmarkComparison | null;
}

export const AnalystTearSheetView: React.FC<Props> = ({
  performance,
  activeBenchmarks,
  primaryBenchmarkObj,
}) => {
  const rollingSeries = performance.rolling_series ?? [];
  const hasBenchmarkRolling = Boolean(
    performance.rolling_benchmark &&
      rollingSeries.some(
        (pt) => pt.beta !== null || pt.alpha_ann_pct !== null || pt.r_squared_pct !== null,
      ),
  );
  const [rollingMetric, setRollingMetric] = useState<RollingMetricKey>(
    hasBenchmarkRolling ? 'beta' : 'sharpe_ratio',
  );

  const effectiveRollingKey: RollingMetricKey =
    !hasBenchmarkRolling &&
    (rollingMetric === 'beta' || rollingMetric === 'alpha_ann_pct' || rollingMetric === 'r_squared_pct')
      ? 'sharpe_ratio'
      : rollingMetric;
  const activeRollingMeta = ROLLING_OPTIONS.find((o) => o.key === effectiveRollingKey) || ROLLING_OPTIONS[3];

  const m = performance.metrics;
  const useCagrAxis = m.cagr_pct !== null;

  const scatterPoints: ScatterPoint[] = useMemo(() => {
    const pts: ScatterPoint[] = [];
    const pRet = useCagrAxis ? m.cagr_pct : m.twr_pct;
    if (m.volatility_pct !== null && pRet !== null) {
      pts.push({
        name: 'Portfolio',
        symbol: 'Portfolio',
        vol: m.volatility_pct,
        ret: pRet,
        sharpe: m.sharpe_ratio,
        beta: null,
        r2: null,
        color: '#0d9488',
      });
    }
    for (const b of activeBenchmarks) {
      const bRet = useCagrAxis ? b.cagr_pct : b.total_return_pct;
      if (b.volatility_pct !== null && bRet !== null) {
        pts.push({
          name: b.label,
          symbol: b.symbol,
          vol: b.volatility_pct,
          ret: bRet,
          sharpe: b.sharpe_ratio,
          beta: b.beta,
          r2: b.r_squared_pct ?? null,
          color: BENCH_COLOR_MAP[b.symbol] || '#64748b',
        });
      }
    }
    return pts;
  }, [activeBenchmarks, m.cagr_pct, m.sharpe_ratio, m.twr_pct, m.volatility_pct, useCagrAxis]);

  const calendarRows = performance.calendar_returns ?? [];
  const monthlyRows = performance.monthly_returns ?? [];
  const corrMatrix = performance.correlation_matrix || {};
  const corrKeys = Object.keys(corrMatrix);
  const corrLabels = performance.correlation_labels || {};

  const calendarChartData = useMemo(
    () =>
      calendarRows.map((row) => ({
        year: `${row.year}${row.is_ytd ? ' YTD' : row.is_partial ? '*' : ''}`,
        Portfolio: row.portfolio_pct,
        ...(primaryBenchmarkObj
          ? { [primaryBenchmarkObj.symbol]: row.benchmarks[primaryBenchmarkObj.symbol] ?? null }
          : {}),
      })),
    [calendarRows, primaryBenchmarkObj],
  );

  const monthlyByYear = useMemo(() => {
    const map = new Map<number, Map<number, number>>();
    for (const cell of monthlyRows) {
      let row = map.get(cell.year);
      if (!row) {
        row = new Map<number, number>();
        map.set(cell.year, row);
      }
      row.set(cell.month, cell.return_pct);
    }
    return Array.from(map.entries()).sort((a, b) => b[0] - a[0]);
  }, [monthlyRows]);

  const calendarByYear = useMemo(
    () => new Map(calendarRows.map((r) => [r.year, r])),
    [calendarRows],
  );

  return (
    <>
      <div className="fp-grid-2">
        <div className="fp-card">
          <div className="fp-card-header" style={{ marginBottom: 4 }}>
            <h3 className="fp-card-title" style={{ margin: 0 }}>
              Risk vs. Return ({useCagrAxis ? 'CAGR' : 'Total Return'} vs. Volatility)
            </h3>
          </div>
          {scatterPoints.length > 0 ? (
            <>
              <div style={{ width: '100%', height: 235 }}>
                <ResponsiveContainer>
                  <ScatterChart margin={{ top: 10, right: 16, bottom: 14, left: 4 }}>
                    <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                    <XAxis
                      type="number"
                      dataKey="vol"
                      name="Volatility"
                      unit="%"
                      tick={{ fontSize: 10 }}
                      label={{ value: 'Ann. Volatility (%)', position: 'insideBottom', offset: -6, fontSize: 10 }}
                    />
                    <YAxis
                      type="number"
                      dataKey="ret"
                      name={useCagrAxis ? 'CAGR' : 'Return'}
                      unit="%"
                      tick={{ fontSize: 10 }}
                    />
                    <ZAxis range={[90, 90]} />
                    <ReferenceLine y={0} stroke="var(--fp-border)" strokeDasharray="3 3" />
                    <Tooltip
                      cursor={{ strokeDasharray: '3 3' }}
                      content={({ active, payload }) => {
                        if (!active || !payload || payload.length === 0) return null;
                        const pt = payload[0]?.payload as ScatterPoint | undefined;
                        if (!pt) return null;
                        return (
                          <div className="fp-chart-tooltip">
                            <div style={{ fontWeight: 700, marginBottom: 4 }}>{pt.name}</div>
                            <div>
                              {useCagrAxis ? 'CAGR' : 'Return'}: {fmtPct(pt.ret)}
                            </div>
                            <div>Volatility: {fmtPct(pt.vol, false)}</div>
                            <div>Sharpe: {fmtNum(pt.sharpe)}</div>
                            {pt.beta !== null && (
                              <div>
                                Port. Beta: {fmtNum(pt.beta)} • R²: {fmtPct(pt.r2, false, 1)}
                              </div>
                            )}
                          </div>
                        );
                      }}
                    />
                    <Scatter name="Series" data={scatterPoints}>
                      {scatterPoints.map((pt) => (
                        <Cell key={pt.symbol} fill={pt.color} />
                      ))}
                    </Scatter>
                  </ScatterChart>
                </ResponsiveContainer>
              </div>
              <div className="fp-legend-pills" aria-label="Risk vs Return series legend">
                {scatterPoints.map((pt) => (
                  <span key={pt.symbol} className="fp-legend-pill">
                    <span className="fp-legend-dot" style={{ background: pt.color }} aria-hidden="true" />
                    {pt.name}
                  </span>
                ))}
              </div>
            </>
          ) : (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              Requires volatility and return history to plot Risk vs. Return.
            </p>
          )}
        </div>

        <div className="fp-card">
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h3 className="fp-card-title" style={{ margin: 0 }}>
              Rolling Analytics
              {performance.rolling_window_label ? ` (${performance.rolling_window_label})` : ''}
            </h3>
            <div className="fp-form-row" style={{ margin: 0, gap: 4 }} role="group" aria-label="Rolling Metric Selector">
              {ROLLING_OPTIONS.map((opt) => {
                const disabled = opt.needsBenchmark && !hasBenchmarkRolling;
                return (
                  <button
                    key={opt.key}
                    type="button"
                    disabled={disabled}
                    aria-pressed={effectiveRollingKey === opt.key}
                    className={`fp-btn fp-btn--xs ${effectiveRollingKey === opt.key ? 'fp-btn--primary' : ''}`}
                    onClick={() => setRollingMetric(opt.key)}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          </div>

          {rollingSeries.length >= 2 ? (
            <>
              <div style={{ width: '100%', height: 225 }}>
                <ResponsiveContainer>
                  <LineChart data={rollingSeries}>
                    <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                    <XAxis dataKey="date" tick={{ fontSize: 10 }} />
                    <YAxis
                      tick={{ fontSize: 10 }}
                      tickFormatter={(v) => (activeRollingMeta.unit === 'pct' ? `${v}%` : String(v))}
                    />
                    {activeRollingMeta.refLine !== undefined && (
                      <ReferenceLine
                        y={activeRollingMeta.refLine}
                        stroke="var(--fp-text-muted)"
                        strokeDasharray="3 3"
                        opacity={0.5}
                      />
                    )}
                    <Tooltip
                      formatter={(val: unknown) =>
                        typeof val === 'number'
                          ? activeRollingMeta.unit === 'pct'
                            ? `${val.toFixed(2)}%`
                            : val.toFixed(2)
                          : String(val ?? '—')
                      }
                    />
                    <Line
                      type="monotone"
                      dataKey={effectiveRollingKey}
                      name={`Rolling ${activeRollingMeta.label}`}
                      stroke="#0d9488"
                      strokeWidth={2.2}
                      dot={false}
                      connectNulls={false}
                    />
                  </LineChart>
                </ResponsiveContainer>
              </div>
              {primaryBenchmarkObj && activeRollingMeta.needsBenchmark && (
                <div className="fp-kpi-sub">
                  Measured vs. {primaryBenchmarkObj.label} ({performance.rolling_window_label || 'rolling window'})
                </div>
              )}
            </>
          ) : (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              Rolling charts require a longer timeframe (at least 14 monthly or 6 quarterly periods). Try switching to{' '}
              <strong>3Y</strong>, <strong>5Y</strong>, or <strong>ALL</strong>.
            </p>
          )}
        </div>
      </div>

      {calendarRows.length > 0 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title" style={{ margin: 0 }}>
              Calendar-Year Returns (%)
            </h3>
            <span className="fp-kpi-sub">*, (partial) = partial year (incomplete start/end coverage) • YTD = current year to date</span>
          </div>

          {calendarChartData.length >= 2 && (
            <div style={{ width: '100%', height: 210, marginBottom: 10 }}>
              <ResponsiveContainer>
                <BarChart data={calendarChartData}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="year" tick={{ fontSize: 10 }} />
                  <YAxis tick={{ fontSize: 10 }} tickFormatter={(v) => `${v}%`} />
                  <ReferenceLine y={0} stroke="var(--fp-border)" />
                  <Tooltip
                    itemSorter={keepSeriesOrder}
                    formatter={(val: unknown) => (typeof val === 'number' ? fmtPct(val) : String(val ?? '—'))}
                  />
                  <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                  <Bar dataKey="Portfolio" name="Portfolio" fill="#0d9488" radius={[3, 3, 0, 0]} />
                  {primaryBenchmarkObj && (
                    <Bar
                      dataKey={primaryBenchmarkObj.symbol}
                      name={primaryBenchmarkObj.label}
                      fill={BENCH_COLOR_MAP[primaryBenchmarkObj.symbol] || '#3b82f6'}
                      radius={[3, 3, 0, 0]}
                    />
                  )}
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}

          <div className="fp-table-wrap">
            <table className="fp-table fp-table--compact">
              <thead>
                <tr>
                  <th scope="col">Year</th>
                  <th scope="col" className="num">Portfolio</th>
                  {activeBenchmarks.map((b) => (
                    <th scope="col" key={b.symbol} className="num">
                      {benchmarkShortLabel(b.symbol, b.label)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {[...calendarRows].reverse().map((row) => (
                  <tr key={row.year}>
                    <th scope="row">
                      <strong>{row.year}</strong>
                      {row.is_ytd && (
                        <span className="fp-badge fp-badge--info" style={{ marginLeft: 5 }}>
                          YTD
                        </span>
                      )}
                      {row.is_partial && !row.is_ytd && (
                        <span className="fp-muted" style={{ marginLeft: 4 }}>
                          (partial)
                        </span>
                      )}
                    </th>
                    <td className={`num ${returnCellClass(row.portfolio_pct)}`}>{fmtPct(row.portfolio_pct)}</td>
                    {activeBenchmarks.map((b) => (
                      <td key={b.symbol} className="num">
                        {fmtPct(row.benchmarks[b.symbol])}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {monthlyByYear.length > 0 ? (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title" style={{ margin: 0 }}>
              Monthly Returns Heatmap (%)
            </h3>
            <span className="fp-kpi-sub">* Partial year • YTD = current year to date</span>
          </div>
          <div className="fp-table-wrap">
            <table className="fp-table fp-heatmap-table">
              <thead>
                <tr>
                  <th scope="col">Year</th>
                  {MONTH_LABELS.map((mo) => (
                    <th scope="col" key={mo} className="num">
                      {mo}
                    </th>
                  ))}
                  <th scope="col" className="num">Annual</th>
                </tr>
              </thead>
              <tbody>
                {monthlyByYear.map(([yr, monthMap]) => {
                  const calRow = calendarByYear.get(yr);
                  return (
                    <tr key={yr}>
                      <th scope="row">
                        <strong>{yr}</strong>
                      </th>
                      {MONTH_LABELS.map((mo, idx) => {
                        const val = monthMap.get(idx + 1);
                        return (
                          <td key={mo} className={`num ${returnCellClass(val)}`}>
                            {val !== undefined ? fmtPct(val, true, 1) : '—'}
                          </td>
                        );
                      })}
                      <td className={`num ${returnCellClass(calRow?.portfolio_pct)}`}>
                        <strong>{calRow ? fmtPct(calRow.portfolio_pct, true, 1) : '—'}</strong>
                        {calRow?.is_ytd ? (
                          <span style={{ color: 'inherit', marginLeft: 3, fontSize: 10 }}>
                            YTD
                          </span>
                        ) : calRow?.is_partial ? (
                          <span style={{ color: 'inherit', marginLeft: 2 }} title="Partial year">
                            *<span className="fp-sr-only"> (partial year)</span>
                          </span>
                        ) : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ) : (
        <div className="fp-card">
          <h3 className="fp-card-title">Monthly Returns Heatmap</h3>
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            Monthly heatmap cells appear automatically when snapshots have monthly or daily resolution (current cadence:{' '}
            <strong>{performance.stats_frequency || performance.series_frequency}</strong>). Run{' '}
            <strong>Rebuild History</strong> on the Overview tab to construct monthly snapshots.
          </p>
        </div>
      )}

      {corrKeys.length >= 2 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title" style={{ margin: 0 }}>
              Pairwise Correlation Matrix
            </h3>
            <span className="fp-kpi-sub">−1.00 (inverse) → 0.00 (uncorrelated) → +1.00 (moves together)</span>
          </div>
          <div className="fp-table-wrap">
            <table className="fp-table fp-heatmap-table">
              <thead>
                <tr>
                  <th scope="col">Series</th>
                  {corrKeys.map((k) => (
                    <th scope="col" key={k} className="num">
                      {benchmarkShortLabel(k, corrLabels[k])}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {corrKeys.map((rowKey) => (
                  <tr key={rowKey}>
                    <th scope="row">
                      <strong>{benchmarkShortLabel(rowKey, corrLabels[rowKey])}</strong>
                    </th>
                    {corrKeys.map((colKey) => {
                      const val = corrMatrix[rowKey]?.[colKey] ?? null;
                      return (
                        <td key={colKey} className={`num ${corrCellClass(val, rowKey === colKey)}`}>
                          {fmtNum(val, 2)}
                        </td>
                      );
                    })}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </>
  );
};
