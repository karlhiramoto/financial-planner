import React, { useEffect, useState } from 'react';
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { AlertTriangle, MessageSquare, ShieldCheck } from 'lucide-react';
import { CurrencyCode, HostBridge, RebalancingPlan, formatMoney } from '../types';

interface Props {
  rebalancing: RebalancingPlan | null;
  currency: CurrencyCode;
  bridge: HostBridge;
  onRecalculate: (contributionUsd: number, mode: RebalancingPlan['mode']) => Promise<void>;
}

export const AllocationTab: React.FC<Props> = ({ rebalancing, currency, bridge, onRecalculate }) => {
  const [contribution, setContribution] = useState<string>(String(rebalancing?.contribution_usd ?? 0));
  const [mode, setMode] = useState<RebalancingPlan['mode']>(rebalancing?.mode || 'cash_only');
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (rebalancing) {
      setContribution(String(rebalancing.contribution_usd));
      setMode(rebalancing.mode);
    }
  }, [rebalancing]);

  if (!rebalancing) {
    return (
      <div className="fp-card">
        <p className="fp-muted">Loading Allocation & Rebalancing analysis...</p>
      </div>
    );
  }

  const fx = rebalancing.fx_usd_per_eur || 1.1;
  const chartData = rebalancing.categories.map((c) => ({
    name: c.category,
    Current: c.current_pct,
    Target: c.target_pct,
  }));

  const handleRecalc = async () => {
    setBusy(true);
    try {
      const parsed = Number(contribution) || 0;
      await onRecalculate(parsed, mode);
    } finally {
      setBusy(false);
    }
  };

  const handleDiscuss = async () => {
    const context = JSON.stringify({
      mode: rebalancing.mode,
      contribution_usd: rebalancing.contribution_usd,
      drift_alerts: rebalancing.drift_alerts,
      concentration_alerts: rebalancing.concentration_alerts,
      residual_drift_notes: rebalancing.residual_drift_notes,
      actions: rebalancing.categories.filter((c) => c.action !== 'Hold'),
    });
    if (bridge.canUpdateContext) {
      await bridge.updateModelContext(`Rebalancing Plan Snapshot: ${context}`);
    }
    if (bridge.canMessage) {
      await bridge.sendMessage(
        `Walk me through this ${rebalancing.mode} rebalancing plan for ${formatMoney(rebalancing.contribution_usd, currency, fx)} and suggest the cleanest tax-aware execution checklist I can perform manually.`,
      );
    }
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Rebalancing Simulator (Strictly Read-Only Checklist)</h3>
          <span className="fp-badge fp-badge--readonly">
            <ShieldCheck size={12} aria-hidden="true" /> No Orders Placed
          </span>
        </div>
        <div className="fp-form-row">
          <label htmlFor="fp-rebal-contribution">
            Cash Contribution / Withdrawal (USD):{' '}
            <input
              id="fp-rebal-contribution"
              type="number"
              className="fp-input"
              style={{ width: 115 }}
              value={contribution}
              onChange={(e) => setContribution(e.target.value)}
            />
          </label>
          <label htmlFor="fp-rebal-mode">
            Mode:{' '}
            <select
              id="fp-rebal-mode"
              className="fp-select"
              value={mode}
              onChange={(e) => setMode(e.target.value as RebalancingPlan['mode'])}
            >
              <option value="cash_only">Cash-Only (Zero Tax Drag)</option>
              <option value="tax_advantaged_first">Tax-Advantaged First (IRA / Roth / Pension)</option>
              <option value="full_tax_aware">Full Tax-Aware Rebalance</option>
            </select>
          </label>
          <button type="button" className="fp-btn fp-btn--primary" onClick={handleRecalc} disabled={busy}>
            {busy ? 'Calculating...' : 'Recalculate Plan'}
          </button>
          {bridge.canMessage && (
            <button type="button" className="fp-btn" onClick={handleDiscuss}>
              <MessageSquare size={13} aria-hidden="true" /> Discuss Plan in Chat
            </button>
          )}
        </div>
      </div>

      {(rebalancing.drift_alerts.length > 0 ||
        rebalancing.concentration_alerts.length > 0 ||
        rebalancing.residual_drift_notes.length > 0) && (
        <div className="fp-alert fp-alert--warn">
          {rebalancing.drift_alerts.length > 0 && (
            <div>
              <strong>
                <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Allocation Drift Alerts:
              </strong>{' '}
              {rebalancing.drift_alerts.join(' • ')}
            </div>
          )}
          {rebalancing.concentration_alerts.map((ca) => (
            <div key={ca.ticker}>
              <strong>Concentration Alert ({ca.ticker}):</strong> {ca.note}
            </div>
          ))}
          {rebalancing.residual_drift_notes.map((note, idx) => (
            <div key={idx}>
              <strong>Residual Drift Note:</strong> {note}
            </div>
          ))}
        </div>
      )}

      <div className="fp-card">
        <h3 className="fp-card-title">Current vs. Target Allocation (%)</h3>
        <div style={{ width: '100%', height: 220 }}>
          <ResponsiveContainer>
            <BarChart data={chartData}>
              <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
              <XAxis dataKey="name" tick={{ fontSize: 10 }} />
              <YAxis tick={{ fontSize: 10 }} unit="%" />
              <Tooltip formatter={(v: number) => `${v.toFixed(1)}%`} />
              <Legend wrapperStyle={{ fontSize: 11 }} />
              <Bar dataKey="Current" fill="#0d9488" radius={[4, 4, 0, 0]} />
              <Bar dataKey="Target" fill="#94a3b8" radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>

      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">Read-Only Rebalancing Action Checklist</h3>
          <span className="fp-kpi-sub">
            Total Investable: {formatMoney(rebalancing.total_value_usd, currency, fx)} → Post-Trade:{' '}
            {formatMoney(rebalancing.post_trade_total_usd, currency, fx)}
          </span>
        </div>
        <div className="fp-table-wrap">
          <table className="fp-table">
            <thead>
              <tr>
                <th>Category</th>
                <th className="num">Current</th>
                <th className="num">Curr %</th>
                <th className="num">Target %</th>
                <th className="num">Drift</th>
                <th>Action</th>
                <th className="num">Amount</th>
                <th>Ticker</th>
                <th className="num">Est. Shares</th>
                <th>Tax / Execution Note</th>
              </tr>
            </thead>
            <tbody>
              {rebalancing.categories.map((cat) => (
                <tr key={cat.category}>
                  <td>
                    <strong>{cat.category}</strong>
                  </td>
                  <td className="num">{formatMoney(cat.current_value_usd, currency, fx)}</td>
                  <td className="num">{cat.current_pct.toFixed(1)}%</td>
                  <td className="num">{cat.target_pct.toFixed(1)}%</td>
                  <td className="num">
                    <span className={cat.drift_breached ? 'fp-badge fp-badge--warn' : ''}>
                      {cat.drift_abs_pct >= 0 ? '+' : ''}
                      {cat.drift_abs_pct.toFixed(1)}%
                    </span>
                  </td>
                  <td>
                    <span
                      className={`fp-badge ${
                        cat.action === 'Buy'
                          ? 'fp-badge--ok'
                          : cat.action === 'Sell'
                            ? 'fp-badge--danger'
                            : ''
                      }`}
                    >
                      {cat.action}
                    </span>
                  </td>
                  <td className="num">{formatMoney(cat.trade_amount_usd, currency, fx)}</td>
                  <td>{cat.preferred_ticker || '—'}</td>
                  <td className="num">{cat.estimated_shares !== null ? cat.estimated_shares.toFixed(2) : '—'}</td>
                  <td className="fp-muted">{cat.tax_note || 'Within band'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
};
