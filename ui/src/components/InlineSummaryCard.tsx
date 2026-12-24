import React from 'react';
import { Maximize2, ShieldCheck } from 'lucide-react';
import { formatMoney } from '../lib/format';
import type { CurrencyCode, NetWorthSummary } from '../types';

/** The part of the net worth payload that a lean `open_financial_dashboard` result also carries. */
export type HeadlineTotals = Pick<NetWorthSummary, 'fx_usd_per_eur' | 'fx_rates_usd'> & {
  totals: Pick<NetWorthSummary['totals'], 'total_usd'>;
};

export interface InlineSummaryCardProps {
  netWorth: HeadlineTotals | null;
  currency: CurrencyCode;
  tabLabel: string;
  isDemo: boolean;
  error: string | null;
  onExpand: () => void;
}

/** Shown in the conversation, where the host would clip the full dashboard. */
export const InlineSummaryCard: React.FC<InlineSummaryCardProps> = ({
  netWorth,
  currency,
  tabLabel,
  isDemo,
  error,
  onExpand,
}) => (
  <section className="fp-inline-card" aria-label="Financial Planner summary" data-testid="inline-summary-card">
    <div>
      <div className="fp-brand">
        <span>Financial Planner</span>
        <span className="fp-badge fp-badge--readonly">
          <ShieldCheck size={12} aria-hidden="true" /> Read-Only
        </span>
        {isDemo && <span className="fp-badge fp-badge--warn">Demo Mode</span>}
      </div>
      {netWorth && (
        <div className="fp-kpi-value">
          {formatMoney(netWorth.totals.total_usd, currency, netWorth.fx_rates_usd ?? netWorth.fx_usd_per_eur)}
        </div>
      )}
      <div className="fp-kpi-sub">{netWorth ? 'Net worth' : `${tabLabel} is ready to open.`}</div>
      {error && (
        <div role="alert" className="fp-kpi-sub">
          {error}
        </div>
      )}
    </div>
    <button type="button" className="fp-btn fp-btn--primary" onClick={onExpand}>
      <Maximize2 size={13} aria-hidden="true" /> Open dashboard
    </button>
  </section>
);
