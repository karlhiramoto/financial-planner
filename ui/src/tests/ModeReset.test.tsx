/**
 * Characterization tests for App's data-mode reset paths: Load Demo, Switch to Live, and
 * backup import (full vs. connections_only). Each path must drop a non-default Real Estate
 * period back to TTM (or keep it, for connections_only) before the next Real Estate fetch.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { BackupFileSummary, ConnectionsPayload } from '../types';
import { currentServerFields, makeBridge, makeConnections } from './fixtures';

const BACKUP_FILE: BackupFileSummary = {
  filename: 'synthetic_backup.zip',
  location: 'backups',
  path: '/tmp/fp/backups/synthetic_backup.zip',
  size_bytes: 4096,
  modified_at: '2026-12-07T09:00:00Z',
  kind: 'zip_backup',
  export_scope: 'full',
  schema_version: 6,
  source_data_mode: 'live',
  has_encrypted_credentials: false,
  is_pre_import_backup: false,
};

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

const INSPECTION = {
  status: 'ok',
  source_kind: 'zip_backup',
  filename: BACKUP_FILE.filename,
  size_bytes: 4096,
  export_scope: 'full',
  exported_at: null,
  app_version: null,
  source_data_mode: 'live',
  active_data_mode: 'live',
  compatible: true,
  needs_app_upgrade: false,
  detected_schema_version: 6,
  current_schema_version: 6,
  migration_required: false,
  pending_migrations: [],
  can_full_restore: true,
  can_connections_only: true,
  has_encrypted_credentials: false,
  encrypted_credentials_count: 0,
  encrypted_credential_keys: [],
  summary: { institutions: 0, accounts: 0 },
  connections_preview: { institutions: [], gdrive_folders: [], country_groups: [] },
  credential_setup_checklist: [],
  credential_setup_summary: {
    total: 0,
    ready: 0,
    missing: 0,
    invalid: 0,
    config_missing: 0,
    info: 0,
    optional: 0,
    deprecated: 0,
    action_required: 0,
  },
  warnings: [],
};

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  realEstatePeriods: string[];
  spendingWindows: Array<string | undefined>;
  failSwitchToLive: { remaining: number };
}

function renderOnRealEstate(dataMode: 'demo' | 'live'): Harness {
  const realEstatePeriods: string[] = [];
  const spendingWindows: Array<string | undefined> = [];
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
      const filters = args.filters as { period?: string; window?: string } | undefined;
      if (args.tab === 'real_estate') {
        const period = filters?.period || 'TTM';
        realEstatePeriods.push(period);
        return {
          tab: 'real_estate',
          currency: 'USD',
          ...currentServerFields(),
          real_estate: makeRealEstate(period),
        };
      }
      if (args.tab === 'connections') {
        return { tab: 'connections', ...currentServerFields(), connections: connections() };
      }
      if (args.tab === 'spending') spendingWindows.push(filters?.window);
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
  return { callServerTool, realEstatePeriods, spendingWindows, failSwitchToLive };
}

async function selectPeriod2025(): Promise<void> {
  fireEvent.click(screen.getByRole('button', { name: '2025' }));
  await waitFor(() => {
    expect(screen.getByRole('button', { name: '2025' })).toHaveAttribute('aria-pressed', 'true');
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
  it('Load Demo resets the Real Estate period to TTM and keeps the Spending window', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await openConnections();

    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(h.callServerTool).toHaveBeenCalledWith('load_demo_data', { reset: true });
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });

    await expectNextRealEstateFetch(h, 'TTM');
    fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
    await waitFor(() => {
      expect(h.spendingWindows.length).toBeGreaterThan(0);
    });
    expect(h.spendingWindows[h.spendingWindows.length - 1]).toBe('90D');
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

  it('a failed Switch to Live keeps the period, shows the error, and Retry switches again', async () => {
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

    fireEvent.click(screen.getByRole('button', { name: /Retry switching to live ledger/i }));
    await waitFor(() => {
      expect(
        h.callServerTool.mock.calls.filter(([name]) => name === 'switch_data_mode'),
      ).toHaveLength(2);
      expect(screen.queryByText('Demo Mode (Isolated)')).not.toBeInTheDocument();
    });

    await expectNextRealEstateFetch(h, 'TTM');
  });

  it('a full backup restore resets the Real Estate period to TTM', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await openConnections();

    await restoreBackup('full');
    expect(h.callServerTool).toHaveBeenCalledWith(
      'app_import_backup',
      expect.objectContaining({ import_mode: 'full' }),
    );

    await expectNextRealEstateFetch(h, 'TTM');
  });

  it('a connections-only backup import keeps the selected Real Estate period', async () => {
    const h = renderOnRealEstate('live');
    await selectPeriod2025();
    await openConnections();

    await restoreBackup('connections_only');
    expect(h.callServerTool).toHaveBeenCalledWith(
      'app_import_backup',
      expect.objectContaining({ import_mode: 'connections_only' }),
    );

    await expectNextRealEstateFetch(h, '2025');
  });
});
