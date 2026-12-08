import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { OverviewTab, buildOverviewChartHistory } from '../components/OverviewTab';
import type { NetWorthSummary } from '../types';
import { makeBridge } from './fixtures';

function makeNetWorth(
  fx: number,
  history: NetWorthSummary['history'] = [],
): NetWorthSummary {
  return {
    as_of_date: '2026-01-15',
    display_currency: 'EUR',
    fx_usd_per_eur: fx,
    fx_as_of: '2026-01-15',
    totals: {
      total_usd: 110_000,
      // Deliberately distinct from total_usd / 1.1 so EUR KPI checks prove formatMoney conversion.
      total_eur: 99_999,
      display_total: 99_999,
      brokers_usd: 66_000,
      cash_usd: 44_000,
      primary_residence_net_usd: 0,
      rental_real_estate_net_usd: 0,
      total_debt_usd: 0,
    },
    tax_buckets_usd: { taxable: 110_000 },
    dedup_excluded_accounts: [],
    stale_sources: [],
    history,
  };
}

describe('OverviewTab FX fallback', () => {
  it.each([
    ['negative', -2],
    ['zero', 0],
    ['infinite', Number.POSITIVE_INFINITY],
    ['NaN', Number.NaN],
  ])('falls back to 1.1 USD/EUR for subtitle and converted EUR KPIs when the payload rate is %s', (_label, fx) => {
    render(
      <OverviewTab netWorth={makeNetWorth(fx)} currency="EUR" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
    );
    expect(screen.getByText(/EUR\/USD 1\.1000/)).toBeInTheDocument();
    // $110,000 / 1.1 = €100,000; $66,000 / 1.1 = €60,000; $44,000 / 1.1 = €40,000
    expect(screen.getByText('€100,000')).toBeInTheDocument();
    expect(screen.getByText('€60,000')).toBeInTheDocument();
    expect(screen.getByText('€40,000')).toBeInTheDocument();
  });

  it('uses a valid payload rate as-is for subtitle and converted EUR KPIs', () => {
    render(
      <OverviewTab netWorth={makeNetWorth(1.25)} currency="EUR" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
    );
    expect(screen.getByText(/EUR\/USD 1\.2500/)).toBeInTheDocument();
    // $110,000 / 1.25 = €88,000; $66,000 / 1.25 = €52,800; $44,000 / 1.25 = €35,200
    expect(screen.getByText('€88,000')).toBeInTheDocument();
    expect(screen.getByText('€52,800')).toBeInTheDocument();
    expect(screen.getByText('€35,200')).toBeInTheDocument();
  });
});

describe('buildOverviewChartHistory FX fallback', () => {
  const makeSnap = (date: string, snapFx: number): NetWorthSummary['history'][number] => ({
    as_of_date: date,
    total_usd: 110_000,
    total_eur: 100_000,
    fx_usd_per_eur: snapFx,
    brokers_usd: 66_000,
    cash_usd: 44_000,
    primary_residence_net_usd: 22_000,
    rental_real_estate_net_usd: 11_000,
    total_debt_usd: 0,
    source: 'demo',
  });

  it.each([
    ['zero', 0],
    ['negative', -2],
    ['NaN', Number.NaN],
    ['infinite', Number.POSITIVE_INFINITY],
  ])('falls back to resolved payload FX in EUR mode when snapshot FX is %s', (_label, badSnapFx) => {
    const rows = buildOverviewChartHistory([makeSnap('2026-01-01', badSnapFx)], 'EUR', 1.25);
    expect(rows).toEqual([
      {
        date: '2026-01-01',
        Brokers: 52_800,
        Cash: 35_200,
        PrimaryRE: 17_600,
        RentalRE: 8_800,
      },
    ]);
  });

  it('falls back to 1.1 in EUR mode when both snapshot and payload FX are invalid, and preserves valid snapshot FX', () => {
    const rows = buildOverviewChartHistory(
      [makeSnap('2026-01-01', Number.POSITIVE_INFINITY), makeSnap('2026-02-01', 2.0)],
      'EUR',
      -1,
    );
    expect(rows).toEqual([
      {
        date: '2026-01-01',
        Brokers: 60_000,
        Cash: 40_000,
        PrimaryRE: 20_000,
        RentalRE: 10_000,
      },
      {
        date: '2026-02-01',
        Brokers: 33_000,
        Cash: 22_000,
        PrimaryRE: 11_000,
        RentalRE: 5_500,
      },
    ]);
  });

  it('keeps USD snapshot values unscaled in USD mode regardless of snapshot FX', () => {
    const rows = buildOverviewChartHistory(
      [makeSnap('2026-01-01', 1.25), makeSnap('2026-02-01', Number.POSITIVE_INFINITY)],
      'USD',
      1.25,
    );
    expect(rows[0]).toEqual({
      date: '2026-01-01',
      Brokers: 66_000,
      Cash: 44_000,
      PrimaryRE: 22_000,
      RentalRE: 11_000,
    });
    expect(rows[1].Brokers).toBe(66_000);
  });

  it('renders Net Worth History (EUR) chart with fallback-scaled snapshots instead of raw USD or zeros', () => {
    const { container } = render(
      <OverviewTab
        netWorth={makeNetWorth(1.25, [
          makeSnap('2026-01-01', Number.POSITIVE_INFINITY),
          makeSnap('2026-02-01', -2),
        ])}
        currency="EUR"
        bridge={makeBridge()}
        onLoadDemo={vi.fn()}
      />,
    );
    expect(screen.getByText('Net Worth History (EUR)')).toBeInTheDocument();
    // Total stacked USD is 143k; at 1.25 fallback it is ~114.4k EUR, so Y-axis ticks should be > 0k (never collapsed to 0k)
    const tickTexts = Array.from(container.querySelectorAll('.recharts-yAxis .recharts-cartesian-axis-tick-value')).map(
      (el) => el.textContent,
    );
    expect(tickTexts.some((t) => t !== null && t !== '0k')).toBe(true);
  });
});
