import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  OverviewTab,
  buildOverviewChartHistory,
  buildOverviewPieData,
  filterOverviewHistoryByWindow,
} from '../components/OverviewTab';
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
        Retirement: 0,
        Cash: 35_200,
        PrimaryRE: 17_600,
        RentalRE: 8_800,
        Total: 88_000,
        source: 'demo',
        coverage: null,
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
        Retirement: 0,
        Cash: 40_000,
        PrimaryRE: 20_000,
        RentalRE: 10_000,
        Total: 100_000,
        source: 'demo',
        coverage: null,
      },
      {
        date: '2026-02-01',
        Brokers: 33_000,
        Retirement: 0,
        Cash: 22_000,
        PrimaryRE: 11_000,
        RentalRE: 5_500,
        Total: 55_000,
        source: 'demo',
        coverage: null,
      },
    ]);
  });

  it('ignores stale snap.fx_usd_per_display when historyCurrency differs from active currency (no 150x flash)', () => {
    const staleUsdSnap = { ...makeSnap('2026-01-01', 1.1), fx_usd_per_display: 1.0 };
    const rates = { USD: 1, EUR: 1.1, GBP: 1.28, CHF: 1.13, JPY: 1 / 150 };
    const rows = buildOverviewChartHistory([staleUsdSnap], 'JPY', rates, 'USD');
    expect(rows[0].Total).toBe(16_500_000);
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
      Retirement: 0,
      Cash: 44_000,
      PrimaryRE: 22_000,
      RentalRE: 11_000,
      Total: 110_000,
      source: 'demo',
      coverage: null,
    });
    expect(rows[1].Brokers).toBe(66_000);
  });

  it('filters chart history by timeframe window and triggers Rebuild History + Balance Checkpoint callbacks', async () => {
    const pts = buildOverviewChartHistory(
      [
        makeSnap('2020-01-31', 1.1),
        makeSnap('2023-06-30', 1.1),
        makeSnap('2025-12-31', 1.1),
        makeSnap('2026-06-30', 1.1),
      ],
      'USD',
      1.1,
    );
    expect(filterOverviewHistoryByWindow(pts, 'ALL')).toHaveLength(4);
    expect(filterOverviewHistoryByWindow(pts, '1Y').map((p) => p.date)).toEqual(['2025-12-31', '2026-06-30']);

    const onRebuild = vi.fn().mockResolvedValue({
      rebuild_report: {
        snapshots_written: 72,
        start_date: '2020-01-31',
        coverage_summary: { gaps: ['Demo Broker: covered from 2022-01-31'] },
      },
    });
    const onAddCp = vi.fn().mockResolvedValue(undefined);
    const nw: NetWorthSummary = {
      ...makeNetWorth(1.1, [makeSnap('2020-01-31', 1.1), makeSnap('2026-06-30', 1.1)]),
      history_coverage: {
        has_reconstructed: true,
        reconstructed_count: 72,
        earliest_date: '2020-01-31',
        latest_date: '2026-06-30',
        earliest_coverage_pct: 64.0,
      },
    };
    render(
      <OverviewTab
        netWorth={nw}
        currency="USD"
        bridge={makeBridge()}
        onLoadDemo={vi.fn()}
        canRebuildHistory
        onRebuildHistory={onRebuild}
        onAddBalanceCheckpoint={onAddCp}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Rebuild History/i }));
    await waitFor(() => expect(onRebuild).toHaveBeenCalledWith('2020-01-01'));
    expect(await screen.findByText(/Rebuilt 72 snapshots starting 2020-01-31/i)).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Checkpoint Account ID'), { target: { value: 'acct_1' } });
    fireEvent.change(screen.getByLabelText('Checkpoint Date'), { target: { value: '2020-12-31' } });
    // Blank Total Balance must be rejected rather than silently persisted as 0
    fireEvent.click(screen.getByRole('button', { name: /Add Checkpoint/i }));
    expect(onAddCp).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/valid account ID, date/i);

    fireEvent.change(screen.getByLabelText('Checkpoint Total Balance'), { target: { value: '50000' } });
    fireEvent.click(screen.getByRole('button', { name: /Add Checkpoint/i }));
    await waitFor(() =>
      expect(onAddCp).toHaveBeenCalledWith({
        account_id: 'acct_1',
        as_of_date: '2020-12-31',
        total_local: 50000,
      }),
    );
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
    // Recharts 3 renders axis tick labels in a ZIndexLayer portal (`.recharts-yAxis-tick-labels`).
    const tickTexts = Array.from(
      container.querySelectorAll('.recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value'),
    ).map((el) => el.textContent);
    expect(tickTexts.length).toBeGreaterThan(0);
    expect(tickTexts.some((t) => t !== null && t !== '0k')).toBe(true);
  });

  it('assigns semantic category fill attributes in buildOverviewPieData', () => {
    const slices = buildOverviewPieData({
      total_usd: 180_000,
      total_eur: 163_636,
      display_total: 180_000,
      brokers_usd: 100_000,
      retirement_usd: 30_000,
      cash_usd: 0,
      primary_residence_net_usd: -5_000,
      rental_real_estate_net_usd: 50_000,
      total_debt_usd: 0,
    });
    expect(slices).toEqual([
      { name: 'Brokers', value: 100_000, fill: '#0d9488' },
      { name: 'Retirement', value: 30_000, fill: '#ec4899' },
      { name: 'Rental RE Equity', value: 50_000, fill: '#f59e0b' },
    ]);
  });

  it('clears busy state and drops late response when dataModeResetSeq bumps mid-flight', async () => {
    let resolveRebuild!: (val: Record<string, unknown>) => void;
    const onRebuildHistory = vi.fn(
      () =>
        new Promise<Record<string, unknown>>((resolve) => {
          resolveRebuild = resolve;
        }),
    );

    const bridge = makeBridge();
    const { rerender } = render(
      <OverviewTab
        netWorth={makeNetWorth(1.1)}
        currency="USD"
        bridge={bridge}
        onLoadDemo={vi.fn()}
        canRebuildHistory
        onRebuildHistory={onRebuildHistory}
        dataModeResetSeq={1}
      />,
    );

    const rebuildBtn = screen.getByRole('button', { name: /Rebuild History/i });
    fireEvent.click(rebuildBtn);
    expect(rebuildBtn).toBeDisabled();
    expect(rebuildBtn).toHaveAttribute('aria-busy', 'true');

    // Simulate in-place Demo reload (dataModeResetSeq increments while request is still in flight)
    rerender(
      <OverviewTab
        netWorth={makeNetWorth(1.1)}
        currency="USD"
        bridge={bridge}
        onLoadDemo={vi.fn()}
        canRebuildHistory
        onRebuildHistory={onRebuildHistory}
        dataModeResetSeq={2}
      />,
    );

    expect(screen.getByRole('button', { name: /Rebuild History/i })).not.toBeDisabled();

    // Late-settling response must be dropped without rendering stale notice
    resolveRebuild({
      status: 'ok',
      rebuild_report: { snapshots_written: 99, start_date: '2020-01-31' },
    });
    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(/Rebuilt 99 snapshots/i)).not.toBeInTheDocument();
  });

  it('splits Brokers and Retirement in KPIs, Asset Mix legend, legacy footnote, and 3-group Accounts by Institution click-through', () => {
    const onSelectInstitution = vi.fn();
    const nw: NetWorthSummary = {
      ...makeNetWorth(1.0, [
        {
          as_of_date: '2026-01-01',
          fx_usd_per_eur: 1.0,
          brokers_usd: 250_000,
          retirement_usd: 0,
          cash_usd: 20_000,
          primary_residence_net_usd: 0,
          rental_real_estate_net_usd: 0,
          total_debt_usd: 0,
          total_usd: 270_000,
          total_eur: 270_000,
          source: 'computed',
        },
        {
          as_of_date: '2026-06-01',
          fx_usd_per_eur: 1.0,
          brokers_usd: 150_000,
          retirement_usd: 100_000,
          cash_usd: 20_000,
          primary_residence_net_usd: 0,
          rental_real_estate_net_usd: 0,
          total_debt_usd: 0,
          total_usd: 270_000,
          total_eur: 270_000,
          source: 'computed',
        },
      ]),
      totals: {
        total_usd: 270_000,
        total_eur: 270_000,
        display_total: 270_000,
        brokers_usd: 150_000,
        retirement_usd: 100_000,
        investable_usd: 250_000,
        cash_usd: 20_000,
        primary_residence_net_usd: 0,
        rental_real_estate_net_usd: 0,
        total_debt_usd: 0,
      },
      institution_summary: [
        {
          institution_id: 'ibkr',
          name: 'Interactive Brokers',
          country_group: 'US',
          kind: 'mixed',
          has_broker: true,
          has_retirement: true,
          has_bank: false,
          brokers_usd: 150_000,
          retirement_usd: 100_000,
          cash_usd: 0,
          debt_usd: 0,
          total_usd: 250_000,
          accounts_count: 2,
          holdings_count: 5,
          broker_accounts_count: 1,
          broker_holdings_count: 3,
          retirement_accounts_count: 1,
          retirement_holdings_count: 2,
          bank_accounts_count: 0,
          debt_accounts_count: 0,
          is_fresh_24h: true,
          last_synced_at: '2026-06-01T00:00:00Z',
        },
        {
          institution_id: 'loan_bank',
          name: 'Auto Loan Co',
          country_group: 'US',
          kind: 'bank',
          has_broker: false,
          has_retirement: false,
          has_bank: true,
          brokers_usd: 0,
          retirement_usd: 0,
          cash_usd: 0,
          debt_usd: 15_000,
          total_usd: -15_000,
          accounts_count: 1,
          holdings_count: 0,
          broker_accounts_count: 0,
          broker_holdings_count: 0,
          retirement_accounts_count: 0,
          retirement_holdings_count: 0,
          bank_accounts_count: 0,
          debt_accounts_count: 1,
          is_fresh_24h: true,
          last_synced_at: '2026-06-01T00:00:00Z',
        },
      ],
    };

    render(
      <OverviewTab
        netWorth={nw}
        currency="USD"
        bridge={makeBridge()}
        onLoadDemo={vi.fn()}
        onSelectInstitution={onSelectInstitution}
      />,
    );

    // Inline Asset Mix legend shows separate Brokers & Retirement shares
    const legend = screen.getByRole('list', { name: 'Asset Mix legend' });
    expect(legend).toHaveTextContent(/Brokers \(55\.6%\)/);
    expect(legend).toHaveTextContent(/Retirement \(37\.0%\)/);

    // Footnote names the last combined snapshot (2026-01-01)
    expect(screen.getByText(/Some snapshots through 2026-01-01 combine Brokers & Retirement\./i)).toBeInTheDocument();

    // Mixed IBKR appears in both Broker institutions and Retirement institutions with group-specific click-through
    const brokerGroup = screen.getByRole('group', { name: 'Broker institutions' });
    const retirementGroup = screen.getByRole('group', { name: 'Retirement institutions' });
    const bankGroup = screen.getByRole('group', { name: 'Bank institutions' });

    fireEvent.click(brokerGroup.querySelector('button') as HTMLButtonElement);
    expect(onSelectInstitution).toHaveBeenLastCalledWith('ibkr', 'brokers');

    fireEvent.click(retirementGroup.querySelector('button') as HTMLButtonElement);
    expect(onSelectInstitution).toHaveBeenLastCalledWith('ibkr', 'retirement');

    fireEvent.click(bankGroup.querySelector('button') as HTMLButtonElement);
    expect(onSelectInstitution).toHaveBeenLastCalledWith('loan_bank', 'debt');
  });

  it('routes a $0 paid-off debt-only institution to debt group and hides legacy split footnote when zoomed past boundary', () => {
    const onSelectInstitution = vi.fn();
    const nw: NetWorthSummary = {
      ...makeNetWorth(1.0, [
        {
          as_of_date: '2024-01-01',
          fx_usd_per_eur: 1.0,
          brokers_usd: 200_000,
          retirement_usd: 0,
          cash_usd: 10_000,
          primary_residence_net_usd: 0,
          rental_real_estate_net_usd: 0,
          total_debt_usd: 0,
          total_usd: 210_000,
          total_eur: 210_000,
          source: 'computed',
        },
        {
          as_of_date: '2026-01-01',
          fx_usd_per_eur: 1.0,
          brokers_usd: 120_000,
          retirement_usd: 80_000,
          cash_usd: 10_000,
          primary_residence_net_usd: 0,
          rental_real_estate_net_usd: 0,
          total_debt_usd: 0,
          total_usd: 210_000,
          total_eur: 210_000,
          source: 'computed',
        },
        {
          as_of_date: '2026-06-01',
          fx_usd_per_eur: 1.0,
          brokers_usd: 130_000,
          retirement_usd: 90_000,
          cash_usd: 10_000,
          primary_residence_net_usd: 0,
          rental_real_estate_net_usd: 0,
          total_debt_usd: 0,
          total_usd: 230_000,
          total_eur: 230_000,
          source: 'computed',
        },
      ]),
      institution_summary: [
        {
          institution_id: 'paid_card',
          name: 'Paid Off Card',
          country_group: 'US',
          kind: 'bank',
          has_broker: false,
          has_retirement: false,
          has_bank: true,
          brokers_usd: 0,
          retirement_usd: 0,
          cash_usd: 0,
          debt_usd: 0,
          total_usd: 0,
          accounts_count: 1,
          holdings_count: 0,
          broker_accounts_count: 0,
          broker_holdings_count: 0,
          retirement_accounts_count: 0,
          retirement_holdings_count: 0,
          bank_accounts_count: 0,
          debt_accounts_count: 1,
          is_fresh_24h: true,
          last_synced_at: '2026-06-01T00:00:00Z',
        },
      ],
    };

    render(
      <OverviewTab
        netWorth={nw}
        currency="USD"
        bridge={makeBridge()}
        onLoadDemo={vi.fn()}
        onSelectInstitution={onSelectInstitution}
      />,
    );

    expect(screen.getByText(/combine Brokers & Retirement\./i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '6M' }));
    expect(screen.queryByText(/combine Brokers & Retirement\./i)).not.toBeInTheDocument();

    const bankGroup = screen.getByRole('group', { name: 'Bank institutions' });
    fireEvent.click(bankGroup.querySelector('button') as HTMLButtonElement);
    expect(onSelectInstitution).toHaveBeenLastCalledWith('paid_card', 'debt');
  });

  it('shows the combined-snapshot footnote only for rows that lack per-account detail, even after a split row', () => {
    const row = (
      date: string,
      brokers: number,
      retirement: number,
      withCoverage: boolean,
      unverifiedSplit = false,
    ): NetWorthSummary['history'][number] => ({
      as_of_date: date,
      fx_usd_per_eur: 1.0,
      brokers_usd: brokers,
      retirement_usd: retirement,
      cash_usd: 0,
      primary_residence_net_usd: 0,
      rental_real_estate_net_usd: 0,
      total_debt_usd: 0,
      total_usd: brokers + retirement,
      total_eur: brokers + retirement,
      source: withCoverage ? 'reconstructed' : 'sheets_bootstrap',
      ...(withCoverage
        ? {
            coverage: {
              covered_accounts: 2,
              total_accounts: 2,
              covered_properties: 0,
              total_properties: 0,
              coverage_pct: 100,
              broker_coverage_pct: 100,
              missing_sources_count: 0,
              ...(unverifiedSplit ? { investments_split_unverified: true } : {}),
            },
          }
        : {}),
    });
    const renderHistory = (history: NetWorthSummary['history']) =>
      render(
        <OverviewTab netWorth={makeNetWorth(1.0, history)} currency="USD" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
      );

    // An imported combined row sits between split reconstructed months
    const { unmount } = renderHistory([
      row('2026-01-31', 50_000, 30_000, true),
      row('2026-02-15', 80_000, 0, false),
      row('2026-02-28', 50_000, 30_000, true),
    ]);
    expect(screen.getByText(/Some snapshots through 2026-02-15 combine Brokers & Retirement\./i)).toBeInTheDocument();
    unmount();

    // Coverage proves the $0 is real: the first retirement account was opened later
    const { unmount: unmountVerified } = renderHistory([
      row('2026-01-31', 50_000, 0, true),
      row('2026-02-28', 50_000, 30_000, true),
    ]);
    expect(screen.queryByText(/combine Brokers & Retirement\./i)).not.toBeInTheDocument();
    unmountVerified();

    // A covered row whose server-side split fell back unverified still triggers the footnote
    renderHistory([row('2026-01-31', 80_000, 0, true, true), row('2026-02-28', 50_000, 30_000, true)]);
    expect(screen.getByText(/Some snapshots through 2026-01-31 combine Brokers & Retirement\./i)).toBeInTheDocument();
  });

  it.each([
    ['bank + debt beside a retirement account', 1, 1, 'all'],
    ['bank only beside a retirement account', 1, 0, 'banks'],
    ['debt only beside a retirement account', 0, 1, 'debt'],
  ])('keeps every counted account visible on bank click-through: %s', (_label, banks, debts, expectedGroup) => {
    const onSelectInstitution = vi.fn();
    const nw: NetWorthSummary = {
      ...makeNetWorth(1.0, []),
      institution_summary: [
        {
          institution_id: 'full_service',
          name: 'Full Service Bank',
          country_group: 'US',
          kind: 'mixed',
          has_broker: false,
          has_retirement: true,
          has_bank: true,
          brokers_usd: 0,
          retirement_usd: 30_000,
          cash_usd: 5_000,
          debt_usd: debts * 1_000,
          total_usd: 35_000,
          accounts_count: 1 + banks + debts,
          holdings_count: 0,
          retirement_accounts_count: 1,
          bank_accounts_count: banks,
          debt_accounts_count: debts,
          is_fresh_24h: true,
          last_synced_at: null,
        },
      ],
    };
    render(
      <OverviewTab
        netWorth={nw}
        currency="USD"
        bridge={makeBridge()}
        onLoadDemo={vi.fn()}
        onSelectInstitution={onSelectInstitution}
      />,
    );
    const bankGroup = screen.getByRole('group', { name: 'Bank institutions' });
    fireEvent.click(bankGroup.querySelector('button') as HTMLButtonElement);
    expect(onSelectInstitution).toHaveBeenLastCalledWith('full_service', expectedGroup);
  });

  it('does not render empty welcome state for a retirement-only ledger', () => {
    const nw: NetWorthSummary = {
      ...makeNetWorth(1.0, []),
      totals: {
        total_usd: 95_000,
        total_eur: 95_000,
        display_total: 95_000,
        brokers_usd: 0,
        retirement_usd: 95_000,
        investable_usd: 95_000,
        cash_usd: 0,
        primary_residence_net_usd: 0,
        rental_real_estate_net_usd: 0,
        total_debt_usd: 0,
      },
    };
    render(<OverviewTab netWorth={nw} currency="USD" bridge={makeBridge()} onLoadDemo={vi.fn()} />);
    expect(screen.queryByText(/Welcome to Financial Planner/i)).not.toBeInTheDocument();
    expect(screen.getByText('Retirement')).toBeInTheDocument();
  });
});
