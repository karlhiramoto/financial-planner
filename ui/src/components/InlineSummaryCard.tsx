import React from 'react';
import { Maximize2, ShieldCheck } from 'lucide-react';
import { formatMoney, resolveFxRates } from '../lib/format';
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
  expanding?: boolean;
  error: string | null;
  onRetry?: () => void;
  retryLabel?: string;
  onExpand: () => void;
}

/** Shown in the conversation, where the host would clip the full dashboard. */
export const InlineSummaryCard: React.FC<InlineSummaryCardProps> = ({
  netWorth,
  currency,
  tabLabel,
  isDemo,
  expanding = false,
  error,
  onRetry,
  retryLabel,
  onExpand,
}) => {
  const totalUsd = netWorth?.totals?.total_usd;
  const validTotalUsd = typeof totalUsd === 'number' && Number.isFinite(totalUsd) ? totalUsd : null;
  return (
    <section className="fp-inline-card" aria-label="Financial Planner summary" data-testid="inline-summary-card">
      <div className="fp-inline-card__body">
        <div className="fp-brand">
          <span>Financial Planner</span>
          <span className="fp-badge fp-badge--readonly">
            <ShieldCheck size={12} aria-hidden="true" /> Read-Only
          </span>
          {isDemo && <span className="fp-badge fp-badge--warn">Demo Mode</span>}
        </div>
        {validTotalUsd !== null && netWorth !== null && (
          <div className="fp-kpi-value">
            {formatMoney(
              validTotalUsd,
              currency,
              resolveFxRates(netWorth.fx_rates_usd, netWorth.fx_usd_per_eur),
            )}
          </div>
        )}
        <div className="fp-kpi-sub">{validTotalUsd !== null ? 'Net worth' : `${tabLabel} is ready to open.`}</div>
        {error && (
          <div role="alert" className="fp-inline-card__error">
            <span>{error}</span>
            {onRetry && (
              <button type="button" className="fp-btn" onClick={onRetry} style={{ marginTop: 4 }}>
                {retryLabel || 'Retry'}
              </button>
            )}
          </div>
        )}
      </div>
      <button
        type="button"
        className="fp-btn fp-btn--primary"
        disabled={expanding}
        aria-busy={expanding || undefined}
        onClick={onExpand}
      >
        <Maximize2 size={13} aria-hidden="true" /> {expanding ? 'Opening…' : 'Open dashboard'}
      </button>
    </section>
  );
};
