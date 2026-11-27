import React from 'react';
import { MessageSquare } from 'lucide-react';
import { HostBridge, TabId } from '../types';

interface Props {
  tab: TabId;
  bridge: HostBridge;
  metadata: Record<string, unknown>;
}

const TAB_DESCRIPTIONS: Record<string, { title: string; phase: string; summary: string; prompt: string }> = {
  analyst: {
    title: 'Portfolio Analyst & Benchmarks',
    phase: 'Phase 2',
    summary:
      'Time-Weighted Return (TWR) & XIRR vs. S&P 500, Nasdaq-100, MSCI World, MSCI Europe & custom benchmarks, Underwater Drawdown chart, Sharpe/Sortino/Beta/Alpha, MER & Concentration X-Ray.',
    prompt: 'Analyze my current holdings exposure, concentration, and how to compare against S&P 500 and Nasdaq-100.',
  },
  tax: {
    title: 'Tax Planning & Tax-Loss Harvesting',
    phase: 'Phase 3',
    summary:
      'Tax-lot ledger, automated TLH scanner with US 30-day cross-account wash-sale guard (including IRAs) & optional Spain 2-month anti-application rule, ETF swap pairs, Roth ladder & Drive 1099 ingestion.',
    prompt: 'Review my open tax lots and discuss tax-loss harvesting and asset location priorities.',
  },
  spending: {
    title: 'Multi-Currency Spending & Cash Flow',
    phase: 'Phase 4',
    summary:
      'EU PSD2/XS2A (Enable Banking) + US SimpleFIN/Teller checking & credit card sync, internal transfer/FX deduplication, recurring subscription detection, and EUR/USD monthly burn rate.',
    prompt: 'Help me set up EU PSD2 and US bank/credit-card feeds to track my monthly EUR and USD spending.',
  },
  real_estate: {
    title: 'Real Estate (Primary Residence vs. Rentals)',
    phase: 'Phase 5',
    summary:
      'Primary residence equity & mortgage payoff tracking (excluded from rental NOI) alongside AppFolio & Propertyware PDF owner statement parsing and self-managed rental Cap Rate / Cash-on-Cash / ROE.',
    prompt: 'Review my real estate equity, mortgage debt, and how we will ingest AppFolio and Propertyware owner statements from Google Drive.',
  },
  planning: {
    title: 'Working-Years Accumulation & Retirement Drawdown',
    phase: 'Phase 5',
    summary:
      'Savings waterfall, mortgage paydown vs. invest NPV, and Monte Carlo retirement drawdown simulations incorporating rental NOI, mortgage payoff inflection points, RMDs, and dual-currency spending.',
    prompt: 'Walk through my retirement drawdown goals and working-years investment priorities based on my current net worth.',
  },
};

export const RoadmapPreviewTab: React.FC<Props> = ({ tab, bridge, metadata }) => {
  const info = TAB_DESCRIPTIONS[tab];
  if (!info) return null;

  return (
    <div className="fp-card">
      <div className="fp-card-header">
        <h3 className="fp-card-title">{info.title}</h3>
        <span className="fp-badge">{info.phase} Module</span>
      </div>
      <p style={{ margin: 0 }}>{info.summary}</p>
      <div className="fp-kpi-sub">
        SQLite schema and demo fixtures are already initialized for this module (open tax lots:{' '}
        {String(metadata.tax_lots_count ?? 0)}, cached benchmarks:{' '}
        {Array.isArray(metadata.benchmarks_available) ? metadata.benchmarks_available.join(', ') : 'none'}).
      </div>
      {bridge.canMessage && (
        <div className="fp-form-row">
          <button type="button" className="fp-btn fp-btn--primary" onClick={() => bridge.sendMessage(info.prompt)}>
            <MessageSquare size={13} /> Discuss in Antigravity Chat
          </button>
        </div>
      )}
    </div>
  );
};
