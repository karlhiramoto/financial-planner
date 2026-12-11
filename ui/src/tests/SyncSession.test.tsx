/**
 * Characterization tests for App's sync session paths that SyncStatusDrawer.test.tsx does not
 * reach: a backup restore clearing (or keeping) the sync drawer, a full restore dropping a
 * still-running sync's late completion, and Dismiss falling back to the header Refresh button
 * once the Sync trigger has left the page.
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import {
  BACKUP_FILE,
  INSPECTION,
  currentServerFields,
  deferred,
  makeBridge,
  makeConnections,
  makeInstitution,
} from './fixtures';

const SYNC_RESULT = {
  scope_type: 'country',
  scope_value: 'US',
  detected_ip_country: 'US',
  overall_status: 'ok',
  results: [
    {
      institution_id: 'synthetic_broker_us',
      status: 'ok',
      accounts_updated: 1,
      holdings_updated: 3,
      transactions_added: 0,
      documents_ingested: 0,
      warnings: [],
      error: null,
      synced_at: '2026-12-01T20:00:00Z',
    },
  ],
};

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  fetchedTabs: string[];
  pendingSyncs: Array<ReturnType<typeof deferred<Record<string, unknown>>>>;
}

function renderOnConnections({ holdSync = false } = {}): Harness {
  const fetchedTabs: string[] = [];
  const pendingSyncs: Harness['pendingSyncs'] = [];
  const connections = () =>
    makeConnections({ institutions: [makeInstitution({ has_credentials: true })], backups: [BACKUP_FILE] });
  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => {
    if (name === 'sync_sources') {
      if (!holdSync) return SYNC_RESULT;
      const d = deferred<Record<string, unknown>>();
      pendingSyncs.push(d);
      return d.promise;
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
        imported_summary: { institutions: 1, accounts: 0 },
        conflicts: [],
        credentials_imported: 0,
        credentials_skipped_existing: 0,
        encrypted_credentials_skipped: false,
        backups: [BACKUP_FILE],
      };
    }
    if (name === 'app_get_dashboard_state') {
      fetchedTabs.push(String(args.tab));
      if (args.tab === 'connections') {
        return { tab: 'connections', ...currentServerFields(), connections: connections() };
      }
      return { tab: args.tab, ...currentServerFields() };
    }
    return {};
  });

  render(
    <App
      testBridge={makeBridge({ callServerTool })}
      initialState={{ active_tab: 'connections', data_mode: 'live', currency: 'USD', connections: connections() }}
    />,
  );
  return { callServerTool, fetchedTabs, pendingSyncs };
}

function syncUsButton(): HTMLElement {
  return screen.getByRole('button', { name: /Sync US \(United States\)/i });
}

async function runCompletedSync(): Promise<void> {
  fireEvent.click(syncUsButton());
  await waitFor(() => {
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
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

describe('App sync session', () => {
  it('a full backup restore clears a completed sync drawer', async () => {
    const h = renderOnConnections();
    await runCompletedSync();

    await restoreBackup('full');
    await waitFor(() => {
      expect(h.callServerTool).toHaveBeenCalledWith('app_import_backup', expect.objectContaining({ import_mode: 'full' }));
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    });
  });

  it('a connections-only backup import keeps a completed sync drawer', async () => {
    const h = renderOnConnections();
    await runCompletedSync();

    await restoreBackup('connections_only');
    await waitFor(() => {
      expect(h.callServerTool).toHaveBeenCalledWith(
        'app_import_backup',
        expect.objectContaining({ import_mode: 'connections_only' }),
      );
    });
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
  });

  it('a full restore during a running sync drops its late completion and skips the post-sync refresh', async () => {
    const h = renderOnConnections({ holdSync: true });
    fireEvent.click(syncUsButton());
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');
      expect(h.pendingSyncs.length).toBe(1);
    });

    await restoreBackup('full');
    await waitFor(() => expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument());
    await waitFor(() => expect(h.fetchedTabs).toContain('connections'));
    const fetchesBefore = h.fetchedTabs.length;

    await act(async () => {
      h.pendingSyncs[0].resolve(SYNC_RESULT);
      await new Promise((r) => setTimeout(r, 0));
    });
    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    expect(h.fetchedTabs.length).toBe(fetchesBefore);
    // The pending-request gate still clears once the dropped request settles.
    await waitFor(() => expect(syncUsButton()).not.toBeDisabled());
  });

  it('Dismiss moves focus to the header Refresh button once the Sync trigger has left the page', async () => {
    renderOnConnections();
    await runCompletedSync();

    fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: /Sync US \(United States\)/i })).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Dismiss sync status' }));
    await waitFor(() => expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument());
    await waitFor(() => {
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Refresh Overview data' }));
    });
  });
});
