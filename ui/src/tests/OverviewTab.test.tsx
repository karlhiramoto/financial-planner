import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { OverviewTab } from '../components/OverviewTab';
import type { NetWorthSummary } from '../types';
import { makeBridge } from './fixtures';

function makeNetWorth(fx: number): NetWorthSummary {
  return {
    as_of_date: '2026-01-15',
    display_currency: 'EUR',
    fx_usd_per_eur: fx,
    fx_as_of: '2026-01-15',
    totals: {
      total_usd: 110_000,
      total_eur: 100_000,
      display_total: 100_000,
      brokers_usd: 66_000,
      cash_usd: 44_000,
      primary_residence_net_usd: 0,
      rental_real_estate_net_usd: 0,
      total_debt_usd: 0,
    },
    tax_buckets_usd: { taxable: 110_000 },
    dedup_excluded_accounts: [],
    stale_sources: [],
    history: [],
  };
}

describe('OverviewTab FX fallback', () => {
  it.each([
    ['negative', -2],
    ['zero', 0],
    ['infinite', Number.POSITIVE_INFINITY],
    ['NaN', Number.NaN],
  ])('falls back to 1.1 USD/EUR when the payload rate is %s', (_label, fx) => {
    render(
      <OverviewTab netWorth={makeNetWorth(fx)} currency="EUR" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
    );
    expect(screen.getByText(/EUR\/USD 1\.1000/)).toBeInTheDocument();
  });

  it('uses a valid payload rate as-is', () => {
    render(
      <OverviewTab netWorth={makeNetWorth(1.25)} currency="EUR" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
    );
    expect(screen.getByText(/EUR\/USD 1\.2500/)).toBeInTheDocument();
  });
});
