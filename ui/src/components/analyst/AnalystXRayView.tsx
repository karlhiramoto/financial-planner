import React from 'react';
import {
  CurrencyCode,
  FxRatesUsd,
  PortfolioPerformance,
  XRaySlice,
  formatMoney,
} from '../../types';
import { fmtNum, fmtPct } from './analystConstants';
import { MetricHelpTip } from './MetricHelpTip';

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

interface Props {
  performance: PortfolioPerformance;
  currency: CurrencyCode;
  fx: FxRatesUsd;
}

export const AnalystXRayView: React.FC<Props> = ({ performance, currency, fx }) => {
  const xray = performance.xray;
  const conc = xray.concentration;
  const hRisk = xray.holdings_risk;

  const hhiBadgeClass =
    conc?.tier === 'Diversified'
      ? 'fp-badge--ok'
      : conc?.tier === 'Moderate'
        ? 'fp-badge--warn'
        : conc?.tier === 'Concentrated'
          ? 'fp-badge--danger'
          : '';

  return (
    <>
      <div className="fp-grid-2">
        <div className="fp-card">
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h3 className="fp-card-title fp-card-title--with-help" style={{ margin: 0 }}>
              <span>Concentration & Diversification</span>
              <MetricHelpTip metricKey="concentration" />
            </h3>
            {conc && conc.tier !== 'Empty' && (
              <span className={`fp-badge ${hhiBadgeClass}`}>{conc.tier}</span>
            )}
          </div>
          {conc ? (
            <dl className="fp-metric-list">
              <div className="fp-metric-row">
                <dt>Effective Holdings (N_eff)</dt>
                <dd>
                  <strong>{conc.effective_holdings_count.toFixed(1)}</strong>{' '}
                  <span className="fp-muted">of {xray.holdings_count} unique</span>
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Herfindahl Index (HHI)</dt>
                <dd>{conc.hhi_score.toLocaleString('en-US', { maximumFractionDigits: 0 })} / 10,000</dd>
              </div>
              <div className="fp-metric-row">
                <dt>Top 5 / Top 10 Weight</dt>
                <dd>
                  {conc.top_5_weight_pct.toFixed(1)}% / {conc.top_10_weight_pct.toFixed(1)}%
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Single-Stock Alerts (&ge; 10%)</dt>
                <dd>{xray.concentration_alerts.length}</dd>
              </div>
            </dl>
          ) : (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              No holdings concentration data available yet.
            </p>
          )}
        </div>

        <div className="fp-card">
          <div className="fp-card-header" style={{ marginBottom: 6 }}>
            <h3 className="fp-card-title fp-card-title--with-help" style={{ margin: 0 }}>
              <span>Current-Mix Holdings Risk</span>
              <MetricHelpTip metricKey="holdings_risk" />
            </h3>
            {hRisk && (
              <span className={`fp-badge ${hRisk.available ? 'fp-badge--ok' : 'fp-badge--warn'}`}>
                {hRisk.coverage_pct.toFixed(0)}% covered
              </span>
            )}
          </div>
          {hRisk && hRisk.available ? (
            <dl className="fp-metric-list">
              <div className="fp-metric-row">
                <dt>Current-Mix Beta (vs. {hRisk.benchmark_label})</dt>
                <dd>
                  <strong>{fmtNum(hRisk.beta)}</strong>{' '}
                  <span className="fp-muted">(R² {fmtPct(hRisk.r_squared_pct, false, 1)})</span>
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Current-Mix Volatility (ann.)</dt>
                <dd>{fmtPct(hRisk.volatility_pct, false)}</dd>
              </div>
              <div className="fp-metric-row">
                <dt>Weighted Avg Holding Volatility</dt>
                <dd>{fmtPct(hRisk.weighted_avg_holding_vol_pct, false)}</dd>
              </div>
              <div className="fp-metric-row">
                <dt>Diversification Benefit</dt>
                <dd>
                  {hRisk.diversification_benefit_pct !== null
                    ? hRisk.diversification_benefit_pct <= 0.005
                      ? '0.00% vol reduction'
                      : `−${hRisk.diversification_benefit_pct.toFixed(2)}% vol reduction`
                    : '—'}
                </dd>
              </div>
              <div className="fp-metric-row">
                <dt>Price-History Window</dt>
                <dd className="fp-muted">
                  {hRisk.lookback_start} → {hRisk.lookback_end} ({hRisk.observations}m)
                </dd>
              </div>
            </dl>
          ) : (
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              {hRisk?.note ||
                'Run Rebuild History on the Overview tab to cache trailing security prices for current-mix risk.'}
            </p>
          )}
          {hRisk && hRisk.available && hRisk.note && (
            <p className="fp-kpi-sub" style={{ margin: '6px 0 0' }}>
              {hRisk.note}
            </p>
          )}
        </div>
      </div>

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
                  <th scope="col">Ticker</th>
                  <th scope="col">Name</th>
                  <th scope="col">Category</th>
                  <th scope="col" className="num">Weight</th>
                  <th scope="col" className="num">Value ({currency})</th>
                  <th scope="col" className="num">Unrealized</th>
                  <th scope="col" className="num">Beta</th>
                  <th scope="col" className="num">Vol (ann.)</th>
                  <th scope="col" className="num">MER</th>
                  <th scope="col" className="num">Yield</th>
                </tr>
              </thead>
              <tbody>
                {xray.top_holdings.map((h) => (
                  <tr key={h.ticker}>
                    <th scope="row">
                      <code>{h.ticker}</code>
                    </th>
                    <td>{h.name}</td>
                    <td className="fp-muted">{h.category}</td>
                    <td className="num">{h.weight_pct.toFixed(1)}%</td>
                    <td className="num">{formatMoney(h.value_usd, currency, fx)}</td>
                    <td className="num">
                      {h.unrealized_gain_usd !== null
                        ? `${formatMoney(h.unrealized_gain_usd, currency, fx)} (${fmtPct(h.unrealized_gain_pct)})`
                        : '—'}
                    </td>
                    <td className="num">{fmtNum(h.trailing_beta)}</td>
                    <td className="num">{fmtPct(h.trailing_volatility_pct, false)}</td>
                    <td className="num">{h.expense_ratio_bps !== null ? `${h.expense_ratio_bps} bps` : '—'}</td>
                    <td className="num">{h.dividend_yield_pct !== null ? `${h.dividend_yield_pct.toFixed(1)}%` : '—'}</td>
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
