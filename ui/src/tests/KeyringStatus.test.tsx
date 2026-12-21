/**
 * Tests for the Connections tab locked/unavailable OS Keyring banner, Re-check Keyring action,
 * Keyring Locked badges on institutions and shared keys, CredentialForm inline reminder, and
 * BackupRestoreCard live-checklist notice.
 */
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import { formatInstitutionAuthLabel } from '../components/institutionTableSort';
import type { ConnectionsPayload, CredentialChecklistItem, KeyringStatus } from '../types';
import { deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const LOCKED_LINUX_KEYRING: KeyringStatus = {
  available: false,
  state: 'locked',
  backend: 'Linux Secret Service (GNOME Keyring)',
  reason: 'Default Linux keyring is locked; skipped interactive unlock prompt to prevent hanging.',
  unlock_hint: 'Unlock your desktop keyring via seahorse or gnome-keyring-daemon --unlock, then click Re-check Keyring.',
};

const UNAVAILABLE_KEYRING: KeyringStatus = {
  available: false,
  state: 'unavailable',
  backend: 'No OS Keyring',
  reason: 'No supported OS Keyring backend is available in this session.',
  unlock_hint: 'Start your OS keyring service, then click Re-check Keyring.',
};

const UNLOCKED_KEYRING: KeyringStatus = {
  available: true,
  state: 'unlocked',
  backend: 'macOS Keychain',
  reason: null,
  unlock_hint: null,
};

const SAMPLE_CHECKLIST_ITEM: CredentialChecklistItem = {
  key_id: 'ibkr_us:token',
  scope: 'institution',
  connector_type: 'ibkr_flex',
  secret_id: 'ibkr_us',
  field: 'token',
  required: true,
  status: 'missing',
  kind: 'keyring_key',
  action_type: 'prefill_keyring',
  portability: 'reusable',
  used_by_institutions: ['ibkr_us'],
  institution_enabled: true,
  was_configured_on_source: null,
  included_in_encrypted_bundle: false,
  hint: 'Store IBKR Flex token in OS Keyring.',
};

function renderConnections(
  connections: ConnectionsPayload,
  options: {
    dataMode?: 'demo' | 'live';
    canSync?: boolean;
    onRefresh?: () => Promise<void>;
  } = {},
) {
  const onRefresh = options.onRefresh ?? vi.fn(async () => {});
  render(
    <ConnectionsTab
      connections={connections}
      bridge={makeBridge()}
      dataMode={options.dataMode}
      canSync={options.canSync ?? true}
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={vi.fn(async () => {})}
      onRefresh={onRefresh}
      onLoadDemo={vi.fn(async () => {})}
      onSwitchToLive={vi.fn(async () => {})}
    />,
  );
  return { onRefresh };
}

describe('OS Keyring locked / unavailable UI diagnostics', () => {
  it('renders locked banner, Keyring Locked badges, form/checklist warnings, and working Re-check button in live mode', async () => {
    const refreshDeferred = deferred<void>();
    const onRefresh = vi.fn(() => refreshDeferred.promise);

    const conns = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      shared_enable_banking: { has_private_key: false, has_app_id: false, ready: false },
      shared_plaid: { has_client_id: false, has_secret: false, ready: false },
      institutions: [
        makeInstitution({
          id: 'market_data_global',
          name: 'Yahoo Finance Market Data',
          connector_type: 'market_data',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          has_credentials: true,
        }),
        makeInstitution({
          id: 'ibkr_us',
          name: 'IBKR US',
          connector_type: 'ibkr_flex',
          country_group: 'US',
          has_credentials: false,
        }),
      ],
      credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
      credential_setup_summary: {
        total: 1,
        ready: 0,
        missing: 1,
        invalid: 0,
        config_missing: 0,
        info: 0,
        optional: 0,
        deprecated: 0,
        action_required: 1,
      },
    });

    renderConnections(conns, { onRefresh });

    // Top warning banner
    const banner = screen.getByTestId('keyring-status-banner');
    expect(banner).toHaveAttribute('role', 'alert');
    expect(banner).toHaveTextContent('OS Keyring Locked (Linux Secret Service (GNOME Keyring))');
    expect(banner).toHaveTextContent('seahorse');
    expect(banner).toHaveTextContent('Demo Mode remain available');

    // Shared key badges show Keyring Locked instead of Not Set
    expect(screen.getByText(/Shared Enable Banking Key:\s*Keyring Locked/i)).toBeInTheDocument();
    expect(screen.getByText(/Shared Plaid Key:\s*Keyring Locked/i)).toBeInTheDocument();

    // Table Auth badges: market_data_global stays Ready, ibkr_us shows Keyring Locked
    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    const rows = within(table).getAllByRole('row').slice(1);
    const mdRow = rows.find((r) => r.textContent?.includes('market_data_global'));
    const ibkrRow = rows.find((r) => r.textContent?.includes('ibkr_us'));
    expect(mdRow).toBeTruthy();
    expect(ibkrRow).toBeTruthy();
    expect(within(mdRow!).getByText('Ready')).toBeInTheDocument();
    expect(within(ibkrRow!).getByText('Keyring Locked')).toBeInTheDocument();
    expect(within(ibkrRow!).queryByText('Needs Setup')).not.toBeInTheDocument();

    // CredentialForm inline reminder
    const credWarn = screen.getByTestId('credential-form-keyring-warning');
    expect(credWarn).toHaveTextContent('Linux Secret Service (GNOME Keyring)');
    expect(credWarn).toHaveTextContent('locked');

    // BackupRestoreCard live checklist inline reminder
    fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys/i }));
    const checklistWarn = screen.getByTestId('checklist-keyring-warning');
    expect(checklistWarn).toHaveTextContent('temporarily show as missing until unlocked');

    // Re-check Keyring button calls onRefresh and guards double-clicks while in flight
    const recheckBtn = within(banner).getByRole('button', { name: /Re-check Keyring/i });
    fireEvent.click(recheckBtn);
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(recheckBtn).toBeDisabled();
    expect(recheckBtn).toHaveAttribute('aria-busy', 'true');
    fireEvent.click(recheckBtn);
    expect(onRefresh).toHaveBeenCalledTimes(1);

    await act(async () => {
      refreshDeferred.resolve();
      await refreshDeferred.promise;
    });
    expect(recheckBtn).not.toBeDisabled();
  });

  it('renders unavailable wording, Keyring Unavailable badges, and disables Re-check when canSync is false', () => {
    renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: UNAVAILABLE_KEYRING,
        shared_enable_banking: { has_private_key: false, has_app_id: false, ready: false },
        institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
      }),
      { canSync: false },
    );

    const banner = screen.getByTestId('keyring-status-banner');
    expect(banner).toHaveTextContent('OS Keyring Unavailable (No OS Keyring)');
    expect(within(banner).getByRole('button', { name: /Re-check Keyring/i })).toBeDisabled();
    expect(screen.getByText(/Shared Enable Banking Key:\s*Keyring Unavailable/i)).toBeInTheDocument();
    expect(screen.getByText('Keyring Unavailable')).toBeInTheDocument();
  });

  it('hides banner and restores Needs Setup / Not Set when unlocked or in Demo Mode', () => {
    const inst = makeInstitution({ id: 'ibkr_us', has_credentials: false });
    const { unmount } = renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: UNLOCKED_KEYRING,
        shared_enable_banking: { has_private_key: false, has_app_id: false, ready: false },
        institutions: [inst],
      }),
    );

    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    expect(screen.queryByTestId('credential-form-keyring-warning')).not.toBeInTheDocument();
    expect(screen.getByText(/Shared Enable Banking Key:\s*Not Set/i)).toBeInTheDocument();
    expect(screen.getByText('Needs Setup')).toBeInTheDocument();
    unmount();

    // Demo mode suppresses locked live-keyring banners even if a stale status is passed
    renderConnections(
      makeConnections({
        data_mode: 'demo',
        keyring_status: LOCKED_LINUX_KEYRING,
        institutions: [inst],
      }),
      { dataMode: 'demo' },
    );
    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    expect(screen.queryByTestId('credential-form-keyring-warning')).not.toBeInTheDocument();
    expect(screen.getByText('Needs Setup')).toBeInTheDocument();
  });

  it('keeps formatInstitutionAuthLabel aligned with Ready / Keyring Locked / Keyring Unavailable / Needs Setup states', () => {
    expect(formatInstitutionAuthLabel({ has_credentials: true }, false)).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: true }, 'locked')).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: true }, 'unavailable')).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, 'locked')).toBe('Keyring Locked');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, 'unavailable')).toBe('Keyring Unavailable');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, false)).toBe('Needs Setup');
  });
});
