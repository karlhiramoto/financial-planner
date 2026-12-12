/**
 * Characterization tests for App's data-mode reset paths: Load Demo, Switch to Live, and
 * backup import (full vs. connections_only). Each path must drop a non-default Real Estate
 * period back to TTM and clear the Spending category filter while preserving a non-default
 * Spending window (or keep all filters unchanged for connections_only and failed switches).
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { SpendingAnalysisReport } from '../components/SpendingTab';
import type { ConnectionsPayload } from '../types';
import { BACKUP_FILE, INSPECTION, currentServerFields, makeBridge, makeConnections, makeInstitution } from './fixtures';

function makeRealEstate(period: string) {
  return {
    display_currency: 'USD' as const,
    period,
    available_years: [2026, 2025],
    fx_usd_per_eur: 1.1,
    fx_as_of: '2026-10-15',
    summary: {
      total_real_estate_value_usd: 300000,
      total_mortgage_debt_usd: 150000,
      primary_residence_equity_usd: 0,
      rental_equity_usd: 150000,
      rental_annual_noi_usd: 18000,
      rental_annual_debt_service_usd: 12000,
      rental_annual_net_cashflow_usd: 6000,
      portfolio_cap_rate_pct: 6.0,
      portfolio_roe_pct: 4.0,
      rental_count: 1,
      primary_residence_count: 0,
    },
    portals: [],
    primary_residences: [],
    rentals: [
      {
        id: 'synthetic_prop_1',
        name: 'Synthetic Rental',
        property_role: 'managed_rental',
        property_manager: 'appfolio',
        country: 'US',
        currency: 'USD',
        estimated_value_local: 300000,
        estimated_value_usd: 300000,
        mortgage_balance_usd: 150000,
        equity_usd: 150000,
        ltv_pct: 50,
        cashflow_basis: 'estimated_targets',
        months_observed: 0,
        annual_gross_rent_usd: 24000,
        annual_operating_expenses_usd: 6000,
        annual_noi_usd: 18000,
        annual_capex_usd: 0,
        annual_debt_service_usd: 12000,
        annual_net_cashflow_usd: 6000,
        cap_rate_pct: 6.0,
        cash_on_equity_roe_pct: 4.0,
        dscr: 1.5,
        mortgages: [],
        recent_statements: [],
      },
    ],
    warnings: [],
    advisory_disclaimer: 'Disclaimer',
  };
}

function makeSpending(): SpendingAnalysisReport {
  return {
    start_date: '2026-08-29',
    end_date: '2026-11-27',
    months_covered: 3.0,
    display_currency: 'USD',
    fx_usd_per_eur: 1.1,
    fx_as_of: '2026-11-27',
    include_pending: false,
    summary: {
      total_spend_usd: 1800,
      total_spend_eur: 1636,
      total_income_usd: 5000,
      total_income_eur: 4545,
      net_savings_usd: 3200,
      monthly_burn_usd: 600,
      monthly_burn_eur: 545,
      monthly_income_usd: 1667,
      savings_rate_pct: 64.0,
      internal_transfers_excluded_count: 0,
      internal_transfers_excluded_usd: 0,
      recurring_monthly_usd: 0,
    },
    by_category: [
      {
        category: 'Dining',
        total_usd: 1800,
        total_eur: 1636,
        monthly_avg_usd: 600,
        share_pct: 100.0,
        tx_count: 6,
      },
    ],
    by_currency: [{ currency: 'USD', spend_local: 1800, spend_usd: 1800, share_pct: 100.0 }],
    monthly_trend: [
      {
        month: '2026-11',
        spend_usd: 600,
        income_usd: 1667,
        net_usd: 1067,
        spend_eur: 545,
        income_eur: 1515,
      },
    ],
    recurring_charges: [],
    transactions: [],
    transactions_total_count: 0,
    category_rules: [],
    warnings: [],
    advisory_disclaimer: 'Disclaimer',
  };
}

interface SpendingFetch {
  window?: string;
  category?: string;
}

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  realEstatePeriods: Array<string | undefined>;
  spendingFetches: SpendingFetch[];
  failSwitchToLive: { remaining: number };
}

function renderOnRealEstate(dataMode: 'demo' | 'live'): Harness {
  const realEstatePeriods: Array<string | undefined> = [];
  const spendingFetches: SpendingFetch[] = [];
  const failSwitchToLive = { remaining: 0 };
  let connectionsMode: 'demo' | 'live' = dataMode;
  const connections = (): ConnectionsPayload =>
    makeConnections({ data_mode: connectionsMode, backups: [BACKUP_FILE] });

  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => {
    if (name === 'load_demo_data') {
      connectionsMode = 'demo';
      return { status: 'ok', data_mode: 'demo' };
    }
    if (name === 'switch_data_mode') {
      if (failSwitchToLive.remaining > 0) {
        failSwitchToLive.remaining -= 1;
        throw new Error('Ledger locked');
      }
      connectionsMode = 'live';
      return { status: 'ok', data_mode: 'live' };
    }
    if (name === 'app_inspect_backup') return INSPECTION;
    if (name === 'app_import_backup') {
      return {
        ...INSPECTION,
        status: 'imported',
        import_mode: typeof args.import_mode === 'string' ? args.import_mode : 'full',
        pre_import_backup_path: '/tmp/fp/backups/pre-import.zip',
        migrations_applied: [],
        from_schema_version: 6,
        to_schema_version: 6,
        legacy_sessions_scrubbed: 0,
        imported_summary: { institutions: 0, accounts: 0 },
        conflicts: [],
        credentials_imported: 0,
        credentials_skipped_existing: 0,
        encrypted_credentials_skipped: false,
        backups: [BACKUP_FILE],
      };
    }
    if (name === 'app_get_dashboard_state') {
      const filters = args.filters as
        | { period?: string; window?: string; category?: string }
        | undefined;
      if (args.tab === 'real_estate') {
        realEstatePeriods.push(filters?.period);
        return {
          tab: 'real_estate',
          currency: 'USD',
          ...currentServerFields(),
          real_estate: makeRealEstate(filters?.period || 'TTM'),
        };
      }
      if (args.tab === 'connections') {
        return { tab: 'connections', ...currentServerFields(), connections: connections() };
      }
      if (args.tab === 'spending') {
        spendingFetches.push({ window: filters?.window, category: filters?.category });
        return {
          tab: 'spending',
          currency: 'USD',
          ...currentServerFields(),
          spending: makeSpending(),
        };
      }
      return { tab: args.tab, ...currentServerFields() };
    }
    return {};
  });

  render(
    <App
      testBridge={makeBridge({ callServerTool })}
      initialState={{
        active_tab: 'real_estate',
        data_mode: dataMode,
        currency: 'USD',
        real_estate: makeRealEstate('TTM'),
        connections: connections(),
      }}
    />,
  );
  return { callServerTool, realEstatePeriods, spendingFetches, failSwitchToLive };
}

async function selectPeriod2025(): Promise<void> {
  fireEvent.click(screen.getByRole('button', { name: '2025' }));
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '2025' })).toHaveAttribute('aria-pressed', 'true');
  });
}

async function selectSpending12MAndDining(h: Harness): Promise<void> {
  fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
  const btn12M = await screen.findByRole('button', { name: '12M' });
  fireEvent.click(btn12M);
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '12M' })).toHaveAttribute('aria-pressed', 'true');
  });
  const catSelect = screen.getByLabelText('Filter by Category');
  fireEvent.change(catSelect, { target: { value: 'Dining' } });
  await waitFor(() => {
    expect(h.spendingFetches[h.spendingFetches.length - 1]).toEqual({
      window: '12M',
      category: 'Dining',
    });
  });
}

async function openConnections(): Promise<void> {
  fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
  await screen.findByRole('button', { name: /Load Isolated Demo Data/i });
}

async function expectNextRealEstateFetch(h: Harness, period: string): Promise<void> {
  const before = h.realEstatePeriods.length;
  fireEvent.click(screen.getByRole('tab', { name: /Real Estate/i }));
  await waitFor(() => {
    expect(h.realEstatePeriods.length).toBeGreaterThan(before);
  });
  expect(h.realEstatePeriods[h.realEstatePeriods.length - 1]).toBe(period);
  await waitFor(() => {
    expect(screen.getByRole('button', { name: period })).toHaveAttribute('aria-pressed', 'true');
  });
}

async function expectNextSpendingFetch(h: Harness, expected: SpendingFetch): Promise<void> {
  const before = h.spendingFetches.length;
  fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
  await waitFor(() => {
    expect(h.spendingFetches.length).toBeGreaterThan(before);
  });
  expect(h.spendingFetches[h.spendingFetches.length - 1]).toEqual(expected);
}

async function restoreBackup(mode: 'full' | 'connections_only'): Promise<void> {
  fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
  await screen.findByLabelText('Backup Inspection Preview');
  if (mode === 'full') {
    fireEvent.click(screen.getByRole('button', { name: /Restore Full Backup/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm & Restore Database/i }));
  } else {
    fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'connections_only' } });
    fireEvent.click(screen.getByRole('button', { name: /Import Connections & Config/i }));
  }
  await waitFor(() => {
    expect(screen.queryByLabelText('Backup Inspection Preview')).not.toBeInTheDocument();
  });
}

describe('App data-mode reset paths', () => {
  it('Load Demo resets the Real Estate period to TTM, keeps a non-default Spending window, and drops the category filter', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await selectSpending12MAndDining(h);
    await openConnections();

    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(h.callServerTool).toHaveBeenCalledWith('load_demo_data', { reset: true });
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });

    await expectNextRealEstateFetch(h, 'TTM');
    await expectNextSpendingFetch(h, { window: '12M', category: undefined });
  });

  it('Switch to Live resets the Real Estate period to TTM', async () => {
    const h = renderOnRealEstate('demo');
    await selectPeriod2025();
    await openConnections();

    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(h.callServerTool).toHaveBeenCalledWith('switch_data_mode', { mode: 'live' });
      expect(screen.queryByText('Demo Mode (Isolated)')).not.toBeInTheDocument();
    });

    await expectNextRealEstateFetch(h, 'TTM');
  });

  it('a failed Switch to Live keeps the period across navigation, shows the Retry banner, and Retry resets to TTM', async () => {
    const h = renderOnRealEstate('demo');
    h.failSwitchToLive.remaining = 1;
    await selectPeriod2025();
    await openConnections();

    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Could not switch to live ledger: Ledger locked/i,
      );
    });
    expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();

    // Verify failure did not reset the period before Retry runs; action banner stays mounted.
    await expectNextRealEstateFetch(h, '2025');

    const periodsBeforeRetry = h.realEstatePeriods.length;
    fireEvent.click(screen.getByRole('button', { name: /Retry switching to live ledger/i }));
    await waitFor(() => {
      expect(
        h.callServerTool.mock.calls.filter(([name]) => name === 'switch_data_mode'),
      ).toHaveLength(2);
      expect(screen.queryByText('Demo Mode (Isolated)')).not.toBeInTheDocument();
      expect(h.realEstatePeriods.length).toBeGreaterThan(periodsBeforeRetry);
    });
    expect(h.realEstatePeriods[h.realEstatePeriods.length - 1]).toBe('TTM');
    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'TTM' })).toHaveAttribute('aria-pressed', 'true');
    });
  });

  it('a full backup restore resets the Real Estate period to TTM and drops the Spending category while keeping the window', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await selectSpending12MAndDining(h);
    await openConnections();

    await restoreBackup('full');
    expect(h.callServerTool).toHaveBeenCalledWith(
      'app_import_backup',
      expect.objectContaining({ import_mode: 'full' }),
    );

    await expectNextRealEstateFetch(h, 'TTM');
    await expectNextSpendingFetch(h, { window: '12M', category: undefined });
  });

  it('a connections-only backup import keeps both the Real Estate period and Spending filters', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await selectSpending12MAndDining(h);
    await openConnections();

    await restoreBackup('connections_only');
    expect(h.callServerTool).toHaveBeenCalledWith(
      'app_import_backup',
      expect.objectContaining({ import_mode: 'connections_only' }),
    );

    await expectNextRealEstateFetch(h, '2025');
    await expectNextSpendingFetch(h, { window: '12M', category: 'Dining' });
  });

  it('preserves InstitutionForm edits on failed demo-to-demo reload, resets on Retry, and still resets when post-switch refresh fails', async () => {
    let demoCalls = 0;
    let failConnectionsRefresh = false;
    const demoEb = makeInstitution({
      id: 'synthetic_demo_eb',
      name: 'Synthetic Demo EB',
      connector_type: 'enable_banking',
      country_group: 'ES',
    });
    const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => {
      if (name === 'load_demo_data') {
        demoCalls += 1;
        if (demoCalls === 1) throw new Error('Demo seed locked');
        return { status: 'ok', data_mode: 'demo' };
      }
      if (name === 'switch_data_mode') {
        failConnectionsRefresh = true;
        return { status: 'ok', data_mode: 'live' };
      }
      if (name === 'app_get_dashboard_state') {
        if (failConnectionsRefresh) throw new Error('Post-switch refresh timed out');
        return {
          ...currentServerFields(),
          tab: String(args.tab ?? 'connections'),
          currency: String(args.currency ?? 'USD'),
          data_mode: 'demo',
          connections: makeConnections({ data_mode: 'demo', institutions: [demoEb] }),
        };
      }
      return {};
    });

    const initialConnections = makeConnections({ data_mode: 'demo', institutions: [demoEb] });
    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'demo',
          connections: initialConnections,
        }}
      />,
    );

    // Open Edit on demo institution and reveal Enable Banking Session ID
    fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Demo EB' }));
    const instForm = screen.getByRole('form', { name: 'Edit Institution' });
    fireEvent.change(within(instForm).getByLabelText('Enable Banking Session ID'), {
      target: { value: 'synthetic-demo-secret' },
    });
    fireEvent.click(within(instForm).getByRole('button', { name: 'Show session ID' }));
    expect(within(instForm).getByLabelText('Enable Banking Session ID')).toHaveAttribute('type', 'text');

    // Failed demo-to-demo reload: immediately remasks session ID but preserves unsaved edit
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Retry loading demo dataset/i })).toBeInTheDocument();
    });
    expect(within(instForm).getByLabelText('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    expect(within(instForm).getByRole('heading', { level: 3 })).toHaveTextContent('Edit Institution (synthetic_demo_eb)');
    expect((within(instForm).getByLabelText('Enable Banking Session ID') as HTMLInputElement).value).toBe(
      'synthetic-demo-secret',
    );

    // Top-level Retry succeeds and resets the institution form even though dataMode stays 'demo'
    fireEvent.click(screen.getByRole('button', { name: /Retry loading demo dataset/i }));
    await waitFor(() => {
      expect(within(screen.getByRole('form', { name: 'Add Institution' })).getByRole('heading', { level: 3 }))
        .toHaveTextContent('Add Institution');
    });

    // Switch Demo -> Live where switch_data_mode succeeds but follow-up app_get_dashboard_state fails:
    // form MUST still reset immediately so demo values cannot be saved into the live ledger.
    fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Demo EB' }));
    expect(screen.getByRole('form', { name: 'Edit Institution' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(within(screen.getByRole('form', { name: 'Add Institution' })).getByRole('heading', { level: 3 }))
        .toHaveTextContent('Add Institution');
    });
  });
});
