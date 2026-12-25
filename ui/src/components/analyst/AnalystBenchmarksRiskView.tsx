import React from 'react';
import { PortfolioPerformance } from '../../types';
import { fmtNum, fmtPct, fmtSignedNum } from './analystConstants';
import { MetricHelpTip } from './MetricHelpTip';

interface Props {
  performance: PortfolioPerformance;
}

export const AnalystBenchmarksRiskView: React.FC<Props> = ({ performance }) => {
  const m = performance.metrics;
  const dist = m.return_distribution ?? null;
  const fxAttr = performance.fx_attribution ?? null;
  const primarySym = performance.primary_benchmark ?? null;
  const cadenceLabel = performance.stats_frequency || performance.series_frequency;

  return (
    <>
      {performance.benchmarks.length > 0 && (
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 id="fp-analyst-bench-heading" className="fp-card-title" style={{ margin: 0 }}>
              Risk & Benchmark Comparison Table
            </h3>
            <span className="fp-kpi-sub">
              Stats cadence: {cadenceLabel}
              {performance.stats_observations ? ` (${performance.stats_observations} periods)` : ''}
            </span>
          </div>

          <div
            tabIndex={0}
            role="region"
            aria-labelledby="fp-analyst-bench-heading"
            className="fp-analyst-table-wrap"
          >
            <table className="fp-table fp-analyst-table">
              <thead>
                <tr>
                  <th scope="col">Series</th>
                  <th scope="col" className="num">Return</th>
                  <th scope="col" className="num">CAGR</th>
                  <th scope="col" className="num">Vol</th>
                  <th scope="col" className="num">Sharpe</th>
                  <th scope="col" className="num">Max DD</th>
                  <th scope="col" className="num">Port. Beta</th>
                  <th scope="col" className="num">Port. Alpha</th>
                  <th scope="col" className="num">R²</th>
                  <th scope="col" className="num">Track. Err</th>
                  <th scope="col" className="num">Info Ratio</th>
                  <th scope="col" className="num">Treynor</th>
                  <th scope="col" className="num">Up / Down Cap</th>
                  <th scope="col" className="num">Batting</th>
                  <th scope="col" className="num">Port. Excess</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <th scope="row">
                    <strong>Portfolio</strong>
                  </th>
                  <td className="num" data-label="Return">{fmtPct(m.twr_pct)}</td>
                  <td className="num" data-label="CAGR">{fmtPct(m.cagr_pct)}</td>
                  <td className="num" data-label="Vol">{fmtPct(m.volatility_pct, false)}</td>
                  <td className="num" data-label="Sharpe">{fmtNum(m.sharpe_ratio)}</td>
                  <td className="num" data-label="Max DD">{fmtPct(m.max_drawdown_pct, false)}</td>
                  <td className="num" data-label="Port. Beta">—</td>
                  <td className="num" data-label="Port. Alpha">—</td>
                  <td className="num" data-label="R²">—</td>
                  <td className="num" data-label="Track. Err">—</td>
                  <td className="num" data-label="Info Ratio">—</td>
                  <td className="num" data-label="Treynor">—</td>
                  <td className="num" data-label="Up / Down Cap">—</td>
                  <td className="num" data-label="Batting">—</td>
                  <td className="num" data-label="Port. Excess">—</td>
                </tr>
                {performance.benchmarks.map((b) => {
                  const isPrimary = Boolean(primarySym && b.symbol === primarySym);
                  const lowFit = Boolean(b.low_r_squared);
                  return (
                    <tr key={b.symbol}>
                      <th scope="row">
                        <div className="fp-analyst-series-cell">
                          <strong>{b.label}</strong>{' '}
                          <span className="fp-muted">({b.symbol})</span>
                          {isPrimary && (
                            <span className="fp-badge fp-badge--ok" style={{ marginLeft: 5 }}>
                              Primary
                            </span>
                          )}
                          {!b.available && (
                            <span className="fp-badge fp-badge--warn" style={{ marginLeft: 5 }}>
                              No Data
                            </span>
                          )}
                        </div>
                        {b.note && (
                          <div className="fp-kpi-sub fp-analyst-bench-note">
                            {b.note}
                          </div>
                        )}
                      </th>
                      <td className="num" data-label="Return">{fmtPct(b.total_return_pct)}</td>
                      <td className="num" data-label="CAGR">{fmtPct(b.cagr_pct)}</td>
                      <td className="num" data-label="Vol">{fmtPct(b.volatility_pct, false)}</td>
                      <td className="num" data-label="Sharpe">{fmtNum(b.sharpe_ratio)}</td>
                      <td className="num" data-label="Max DD">{fmtPct(b.max_drawdown_pct, false)}</td>
                      <td className={`num${lowFit ? ' fp-muted' : ''}`} data-label="Port. Beta">
                        {fmtNum(b.beta)}
                      </td>
                      <td className={`num${lowFit ? ' fp-muted' : ''}`} data-label="Port. Alpha">
                        <div className="fp-cell-stack">
                          <span>{fmtPct(b.alpha_ann_pct)}</span>
                          {b.alpha_t_stat !== null && b.alpha_t_stat !== undefined && (
                            <span className="fp-kpi-sub" style={{ fontSize: 10 }}>
                              t={fmtSignedNum(b.alpha_t_stat, 1)}
                              {b.observations ? ` (${b.observations}p)` : ''}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="num" data-label="R²">
                        <div className="fp-cell-stack">
                          <span>{fmtPct(b.r_squared_pct, false, 1)}</span>
                          {lowFit && (
                            <span className="fp-badge fp-badge--warn" style={{ fontSize: 9 }}>
                              Low fit
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="num" data-label="Track. Err">{fmtPct(b.tracking_error_pct, false)}</td>
                      <td className="num" data-label="Info Ratio">{fmtNum(b.information_ratio)}</td>
                      <td className={`num${lowFit ? ' fp-muted' : ''}`} data-label="Treynor">
                        {fmtNum(b.treynor_ratio, 3)}
                      </td>
                      <td className="num" data-label="Up / Down Cap">
                        {(b.up_capture_pct !== null && b.up_capture_pct !== undefined) ||
                        (b.down_capture_pct !== null && b.down_capture_pct !== undefined)
                          ? `${fmtPct(b.up_capture_pct, false, 0)} / ${fmtPct(b.down_capture_pct, false, 0)}`
                          : '—'}
                      </td>
                      <td className="num" data-label="Batting">{fmtPct(b.batting_average_pct, false, 1)}</td>
                      <td className="num" data-label="Port. Excess">{fmtPct(b.excess_return_pct)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="fp-grid-2">
        <div className="fp-card">
          <h3 className="fp-card-title">Standalone Risk & Drawdown Pain</h3>
          <dl className="fp-metric-list">
            <div className="fp-metric-row">
              <dt>
                Sharpe Ratio <MetricHelpTip metricKey="sharpe" />
              </dt>
              <dd>{fmtNum(m.sharpe_ratio)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>
                Sortino Ratio <MetricHelpTip metricKey="sortino" />
              </dt>
              <dd>{fmtNum(m.sortino_ratio)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>
                Calmar Ratio <MetricHelpTip metricKey="calmar" />
              </dt>
              <dd>{fmtNum(m.calmar_ratio)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>
                Ulcer Index <MetricHelpTip metricKey="ulcer" />
              </dt>
              <dd>{fmtPct(m.ulcer_index_pct, false)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>
                Ulcer Performance Index (UPI) <MetricHelpTip metricKey="ulcer" label="Ulcer Performance Index" />
              </dt>
              <dd>{fmtNum(m.ulcer_performance_index)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>
                Omega Ratio <MetricHelpTip metricKey="omega" />
              </dt>
              <dd>{fmtNum(m.omega_ratio)}</dd>
            </div>
            <div className="fp-metric-row">
              <dt>Annualized Volatility</dt>
              <dd>{fmtPct(m.volatility_pct, false)}</dd>
            </div>
          </dl>
        </div>

        <div className="fp-card">
          <h3 className="fp-card-title">
            Period Return Distribution & Tail Risk ({cadenceLabel})
          </h3>
          {dist && dist.observations > 0 ? (
            <dl className="fp-metric-list">
              <div className="fp-metric-row">
                <dt>Positive Periods (Win Rate)</dt>
                <dd>
                  {fmtPct(dist.positive_periods_pct, false, 1)} ({dist.observations}p)
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Best Period</dt>
                <dd>
                  {fmtPct(dist.best_period_pct)}
                  {dist.best_period_date ? <span className="fp-muted"> ({dist.best_period_date})</span> : null}
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Worst Period</dt>
                <dd>
                  {fmtPct(dist.worst_period_pct)}
                  {dist.worst_period_date ? <span className="fp-muted"> ({dist.worst_period_date})</span> : null}
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Avg Up / Avg Down Period</dt>
                <dd>
                  {fmtPct(dist.avg_up_period_pct)} / {fmtPct(dist.avg_down_period_pct)}
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Gain / Loss Ratio</dt>
                <dd>{dist.gain_loss_ratio !== null ? `${fmtNum(dist.gain_loss_ratio)}×` : '—'}</dd>
              </div>
              <div className="fp-metric-row">
                <dt>
                  Skewness <MetricHelpTip metricKey="skewness" />
                </dt>
                <dd>{fmtSignedNum(dist.skewness, 2)}</dd>
              </div>
              <div className="fp-metric-row">
                <dt>
                  Historical VaR (95%) / CVaR (95%) <MetricHelpTip metricKey="var_cvar" />
                </dt>
                <dd>
                  {dist.var_eligible ? (
                    `${fmtPct(dist.var_95_pct)} / ${fmtPct(dist.cvar_95_pct)}`
                  ) : (
                    <span className="fp-muted">
                      Requires ≥ {dist.min_var_samples} periods (have {dist.observations})
                    </span>
                  )}
                </dd>
              </div>
            </dl>
          ) : (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              Insufficient return periods to compute distribution statistics.
            </p>
          )}
        </div>
      </div>

      {(fxAttr || (m.timing_gap_pct !== null && m.timing_gap_pct !== undefined)) && (
        <div className="fp-card">
          <h3 className="fp-card-title">Attribution & Cashflow Timing</h3>
          <div className="fp-grid-2">
            {fxAttr && (
              <div>
                <div className="fp-kpi-sub" style={{ marginBottom: 4 }}>
                  <strong>FX Return Attribution ({fxAttr.display_currency})</strong>{' '}
                  <MetricHelpTip metricKey="fx_attribution" />
                </div>
                <dl className="fp-metric-list">
                  <div className="fp-metric-row">
                    <dt>Underlying USD Portfolio TWR</dt>
                    <dd>{fmtPct(fxAttr.local_usd_twr_pct)}</dd>
                  </div>
                  <div className="fp-metric-row">
                    <dt>FX Translation Impact</dt>
                    <dd>{fmtPct(fxAttr.fx_impact_pct)}</dd>
                  </div>
                  <div className="fp-metric-row">
                    <dt>Total {fxAttr.display_currency} TWR</dt>
                    <dd>
                      <strong>{fmtPct(fxAttr.display_twr_pct)}</strong>
                    </dd>
                  </div>
                  <div className="fp-metric-row">
                    <dt>Pure Currency Move (USD vs. {fxAttr.display_currency})</dt>
                    <dd>{fmtPct(fxAttr.fx_return_pct)}</dd>
                  </div>
                </dl>
              </div>
            )}

            {m.timing_gap_pct !== null && m.timing_gap_pct !== undefined && (
              <div>
                <div className="fp-kpi-sub" style={{ marginBottom: 4 }}>
                  <strong>Cashflow Timing Gap</strong> <MetricHelpTip metricKey="timing_gap" />
                </div>
                <dl className="fp-metric-list">
                  <div className="fp-metric-row">
                    <dt>Annualized TWR (CAGR)</dt>
                    <dd>{fmtPct(m.cagr_pct)}</dd>
                  </div>
                  <div className="fp-metric-row">
                    <dt>Investor Return (XIRR)</dt>
                    <dd>{fmtPct(m.xirr_pct)}</dd>
                  </div>
                  <div className="fp-metric-row">
                    <dt>Timing Gap (XIRR − CAGR)</dt>
                    <dd>
                      <strong>{fmtPct(m.timing_gap_pct)}</strong>
                    </dd>
                  </div>
                </dl>
              </div>
            )}
          </div>
        </div>
      )}
    </>
  );
};
