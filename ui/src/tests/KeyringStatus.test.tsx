/**
 * Tests for the Connections tab locked/unavailable OS Keyring banner, Re-check Keyring action,
 * Keyring Locked/Unavailable badges on institutions and shared keys, InstitutionForm guide gating,
 * CredentialForm inline reminder, and BackupRestoreCard live-checklist notice.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App, EXPECTED_SERVER_API_VERSION } from '../App';
import { ConnectionsTab } from '../components/ConnectionsTab';
import { formatInstitutionAuthLabel, getInstitutionAuthSortRank } from '../components/institutionTableSort';
import { getInstitutionLinkingGuide } from '../components/institutionGuides';
import type { BackupImportResult, BackupInspectionReport, ConnectionsPayload, CredentialChecklistItem, KeyringStatus } from '../types';
import { deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const LOCKED_LINUX_KEYRING: KeyringStatus = {
  available: false,
  state: 'locked',
  backend: 'Linux Secret Service (GNOME Keyring)',
  reason: 'Default Linux keyring is locked; skipped interactive unlock prompt to prevent hanging.',
  unlock_hint: 'Unlock your desktop keyring via seahorse or gnome-keyring-daemon --unlock, then retry.',
};

const UNAVAILABLE_KEYRING: KeyringStatus = {
  available: false,
  state: 'unavailable',
  backend: 'No OS Keyring',
  reason: 'No supported OS Keyring backend is available in this session.',
  unlock_hint: 'Start your OS keyring service, then retry.',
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

const SAMPLE_SUMMARY = {
  total: 1,
  ready: 0,
  missing: 1,
  invalid: 0,
  config_missing: 0,
  info: 0,
  optional: 0,
  deprecated: 0,
  action_required: 1,
};

function renderConnections(
  connections: ConnectionsPayload,
  options: {
    dataMode?: 'demo' | 'live';
    dataModeResetSeq?: number;
    modeSwitching?: boolean;
    canSync?: boolean;
    onRefresh?: () => Promise<boolean | void>;
    bridge?: ReturnType<typeof makeBridge>;
  } = {},
) {
  const onRefresh = options.onRefresh ?? vi.fn(async () => {});
  const bridge = options.bridge ?? makeBridge();
  const buildElement = (
    conns: ConnectionsPayload,
    opts: typeof options,
  ) => (
    <ConnectionsTab
      connections={conns}
      bridge={bridge}
      dataMode={opts.dataMode}
      dataModeResetSeq={opts.dataModeResetSeq}
      modeSwitching={opts.modeSwitching}
      canSync={opts.canSync ?? true}
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={vi.fn(async () => {})}
      onRefresh={onRefresh}
      onLoadDemo={vi.fn(async () => {})}
      onSwitchToLive={vi.fn(async () => {})}
    />
  );
  const view = render(buildElement(connections, options));
  return {
    ...view,
    onRefresh,
    rerenderConnections: (nextConns: ConnectionsPayload, nextOpts: typeof options = options) =>
      view.rerender(buildElement(nextConns, nextOpts)),
  };
}

describe('OS Keyring locked / unavailable UI diagnostics', () => {
  it('renders locked banner (alert scoped to text), badges, form/guide/checklist warnings, and guards sync double-clicks', async () => {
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
        makeInstitution({
          id: 'gdrive_statements',
          name: 'Google Drive Statements',
          connector_type: 'gdrive_folder',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          has_credentials: false,
        }),
      ],
      credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
      credential_setup_summary: SAMPLE_SUMMARY,
    });

    renderConnections(conns, { onRefresh });

    // Top warning banner: role="alert" is scoped to text body (does not wrap the interactive button)
    const banner = screen.getByTestId('keyring-status-banner');
    const alertRegion = within(banner).getByRole('alert');
    expect(alertRegion).toHaveTextContent('OS Keyring Locked (Linux Secret Service (GNOME Keyring))');
    expect(alertRegion).toHaveTextContent('seahorse');
    expect(alertRegion).toHaveTextContent('Demo Mode remain available');
    expect(within(alertRegion).queryByRole('button', { name: /Re-check Keyring/i })).not.toBeInTheDocument();

    // Shared key badges show Keyring Locked instead of Not Set
    expect(screen.getByText(/Shared Enable Banking Key:\s*Keyring Locked/i)).toBeInTheDocument();
    expect(screen.getByText(/Shared Plaid Key:\s*Keyring Locked/i)).toBeInTheDocument();

    // Table Auth badges: market_data_global stays Ready, ibkr_us shows Keyring Locked, gdrive_folder shows Optional OAuth (Locked)
    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    const rows = within(table).getAllByRole('row').slice(1);
    const mdRow = rows.find((r) => r.textContent?.includes('market_data_global'));
    const ibkrRow = rows.find((r) => r.textContent?.includes('ibkr_us'));
    const driveRow = rows.find((r) => r.textContent?.includes('gdrive_statements'));
    expect(within(mdRow!).getByText('Ready')).toBeInTheDocument();
    expect(within(ibkrRow!).getByText('Keyring Locked')).toBeInTheDocument();
    expect(within(ibkrRow!).queryByText('Needs Setup')).not.toBeInTheDocument();
    expect(within(driveRow!).getByText('Optional OAuth (Locked)')).toBeInTheDocument();

    // Clicking Auth sort header orders all 3 tiers cleanly: Keyring Locked -> Optional OAuth (Locked) -> Ready
    fireEvent.click(within(table).getByRole('button', { name: /Auth/i }));
    const sortedRows = within(table).getAllByRole('row').slice(1);
    expect(sortedRows.map((r) => r.textContent)).toEqual([
      expect.stringContaining('ibkr_us'),
      expect.stringContaining('gdrive_statements'),
      expect.stringContaining('market_data_global'),
    ]);

    // InstitutionForm linking guide suppresses misleading first-time sign-up copy for Enable Banking & Plaid
    const connectorSelect = screen.getByLabelText('Connector Type');
    fireEvent.change(connectorSelect, { target: { value: 'enable_banking' } });
    expect(screen.getByText(/cannot be verified right now/i)).toBeInTheDocument();
    expect(screen.queryByText(/Create a free Restricted Production app/i)).not.toBeInTheDocument();
    fireEvent.change(connectorSelect, { target: { value: 'plaid' } });
    expect(screen.getByText(/cannot be verified right now/i)).toBeInTheDocument();
    expect(screen.queryByText(/Sign up for a free/i)).not.toBeInTheDocument();

    // CredentialForm inline reminder
    const credWarn = screen.getByTestId('credential-form-keyring-warning');
    expect(credWarn).toHaveTextContent('Linux Secret Service (GNOME Keyring)');
    expect(credWarn).toHaveTextContent('Unlock it before clicking Save to Keyring.');

    // BackupRestoreCard collapsed toggle & live checklist inline reminder + qualified warning badge + Unverified row badge
    const toggleBtn = screen.getByRole('button', { name: /Show Current Machine Keys \(1 unverified\)/i });
    fireEvent.click(toggleBtn);
    const checklistWarn = screen.getByTestId('checklist-keyring-warning');
    expect(checklistWarn).toHaveTextContent('keyring-backed entries cannot be verified until unlocked');
    expect(screen.getByText(/1 unverified \(keyring locked\)/i)).toBeInTheDocument();
    const liveChecklistRegion = screen.getByRole('region', {
      name: 'Current Machine Credential Readiness',
    });
    expect(within(liveChecklistRegion).getByText('Unverified')).toBeInTheDocument();
    expect(within(liveChecklistRegion).queryByText('Missing')).not.toBeInTheDocument();

    // Synchronous double-click inside a SINGLE act() exercises recheckingKeyringRef.current
    const recheckBtn = within(banner).getByRole('button', { name: /Re-check Keyring/i });
    recheckBtn.focus();
    act(() => {
      fireEvent.click(recheckBtn);
      fireEvent.click(recheckBtn);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
    // Focus-preserving aria-disabled (not native disabled) while in flight
    expect(recheckBtn).not.toBeDisabled();
    expect(recheckBtn).toHaveAttribute('aria-disabled', 'true');
    expect(recheckBtn).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      refreshDeferred.resolve();
      await refreshDeferred.promise;
    });
    expect(recheckBtn).not.toHaveAttribute('aria-disabled');
    expect(recheckBtn).not.toHaveAttribute('aria-busy');
    expect(screen.getByText('Re-checked OS Keyring status.')).toBeInTheDocument();
    // Focus stays on Re-check Keyring button while warning banner remains visible
    expect(document.activeElement).toBe(recheckBtn);
  });

  it('does not show false success when non-throwing onRefresh returns false (App fetchTabState failure)', async () => {
    const onRefresh = vi.fn(async () => false);
    renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: LOCKED_LINUX_KEYRING,
        institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
      }),
      { onRefresh },
    );
    const recheckBtn = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    await act(async () => {
      fireEvent.click(recheckBtn);
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Re-checked OS Keyring status.')).not.toBeInTheDocument();
  });

  it('moves focus to the status banner after commit when Re-check Keyring unlocks and unmounts the warning banner', async () => {
    const lockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });
    const unlockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: UNLOCKED_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: true })],
    });
    const unlockDeferred = deferred<boolean>();
    const onRefresh = vi.fn(() => unlockDeferred.promise);
    const { rerenderConnections } = renderConnections(lockedConns, { onRefresh });

    const recheckBtn = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    recheckBtn.focus();
    fireEvent.click(recheckBtn);
    await act(async () => {
      unlockDeferred.resolve(true);
      await unlockDeferred.promise;
    });
    rerenderConnections(unlockedConns, { onRefresh });

    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    const statusBanner = screen.getByText('Re-checked OS Keyring status.');
    expect(document.activeElement).toBe(statusBanner);
  });

  it('disarms Re-check focus intent once a still-locked refresh commits so a later unrelated unlock never steals focus', async () => {
    const locked1 = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });
    const locked2 = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });
    const unlocked = makeConnections({
      data_mode: 'live',
      keyring_status: UNLOCKED_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: true })],
    });
    const onRefresh = vi.fn(async () => true);
    const { rerenderConnections } = renderConnections(locked1, { onRefresh });

    const recheckBtn = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    recheckBtn.focus();
    await act(async () => {
      fireEvent.click(recheckBtn);
    });
    // Still-locked refresh commits -> focus remains on button and intent disarms
    rerenderConnections(locked2, { onRefresh });
    expect(document.activeElement).toBe(recheckBtn);

    // User moves focus to another form input, then an unrelated refresh unlocks the keyring
    const slugInput = screen.getByLabelText('Institution Slug');
    slugInput.focus();
    expect(document.activeElement).toBe(slugInput);
    rerenderConnections(unlocked, { onRefresh });
    expect(document.activeElement).toBe(slugInput);
  });

  it('does not steal focus if user moved focus to another input while Re-check Keyring was in flight', async () => {
    const lockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });
    const unlockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: UNLOCKED_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: true })],
    });
    const slowUnlock = deferred<boolean>();
    const onRefresh = vi.fn(() => slowUnlock.promise);
    const { rerenderConnections } = renderConnections(lockedConns, { onRefresh });

    const recheckBtn = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    recheckBtn.focus();
    fireEvent.click(recheckBtn);

    // User tabs into Institution Slug while D-Bus check is still running
    const slugInput = screen.getByLabelText('Institution Slug');
    slugInput.focus();
    expect(document.activeElement).toBe(slugInput);

    await act(async () => {
      slowUnlock.resolve(true);
      await slowUnlock.promise;
    });
    rerenderConnections(unlockedConns, { onRefresh });
    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(slugInput);
  });

  it('App consumer integration: Re-check Keyring suppresses false success when App fetchTabState fails and unlocks cleanly on retry', async () => {
    let callCount = 0;
    const lockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });
    const unlockedConns = makeConnections({
      data_mode: 'live',
      keyring_status: UNLOCKED_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: true })],
    });
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name: string) => {
        if (name === 'app_get_dashboard_state') {
          callCount += 1;
          if (callCount === 1) {
            throw new Error('MCP server busy');
          }
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            data_mode: 'live',
            connections: unlockedConns,
          };
        }
        return {};
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          data_mode: 'live',
          connections: lockedConns,
        }}
      />,
    );
    const banner = await screen.findByTestId('keyring-status-banner');
    const recheckBtn = within(banner).getByRole('button', { name: /Re-check Keyring/i });

    // First Re-check fails in App.fetchTabState (returns false) -> MUST NOT show false success banner
    fireEvent.click(recheckBtn);
    await waitFor(() => {
      expect(screen.getByText(/MCP server busy/i)).toBeInTheDocument();
    });
    expect(screen.queryByText('Re-checked OS Keyring status.')).not.toBeInTheDocument();

    // Second Re-check succeeds and unlocks -> removes warning banner and shows confirmation
    fireEvent.click(recheckBtn);
    await waitFor(() => {
      expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    });
    expect(screen.getByText('Re-checked OS Keyring status.')).toBeInTheDocument();
  });

  it('recovers cleanly on onRefresh rejection + retry, modeSwitching, live->demo->live ABA reset, and unmount', async () => {
    const failingRefresh = deferred<void>();
    const onRefresh = vi.fn(() => failingRefresh.promise);
    const conns = makeConnections({
      data_mode: 'live',
      keyring_status: LOCKED_LINUX_KEYRING,
      institutions: [makeInstitution({ id: 'ibkr_us', has_credentials: false })],
    });

    const { rerenderConnections, unmount } = renderConnections(conns, {
      dataMode: 'live',
      dataModeResetSeq: 1,
      onRefresh,
    });

    // Rejection surfaces error feedback without stealing focus from Re-check button, clears busy lock; retry clears stale error
    const recheckBtn = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    recheckBtn.focus();
    fireEvent.click(recheckBtn);
    await act(async () => {
      failingRefresh.reject(new Error('MCP timeout'));
      await failingRefresh.promise.catch(() => {});
    });
    expect(screen.getByText(/Could not re-check OS Keyring: MCP timeout/i)).toBeInTheDocument();
    expect(recheckBtn).not.toHaveAttribute('aria-busy');
    expect(document.activeElement).toBe(recheckBtn);

    const retryDeferred = deferred<void>();
    onRefresh.mockImplementationOnce(() => retryDeferred.promise);
    fireEvent.click(recheckBtn);
    expect(screen.queryByText(/Could not re-check OS Keyring: MCP timeout/i)).not.toBeInTheDocument();
    await act(async () => {
      retryDeferred.resolve();
      await retryDeferred.promise;
    });
    expect(screen.getByText('Re-checked OS Keyring status.')).toBeInTheDocument();

    // modeSwitching={true} disables Re-check Keyring with explanatory title
    rerenderConnections(conns, { dataMode: 'live', dataModeResetSeq: 1, modeSwitching: true, onRefresh });
    expect(recheckBtn).toBeDisabled();
    expect(recheckBtn).toHaveAttribute('title', expect.stringMatching(/Switching data mode/i));

    // live -> demo -> live ABA round-trip cancels stale in-flight recheck without unlocking a newer one
    const abaDeferred = deferred<void>();
    onRefresh.mockImplementationOnce(() => abaDeferred.promise);
    rerenderConnections(conns, { dataMode: 'live', dataModeResetSeq: 1, modeSwitching: false, onRefresh });
    fireEvent.click(recheckBtn);
    expect(recheckBtn).toHaveAttribute('aria-busy', 'true');

    // Switch to demo then back to live (seq bumps) while first promise is still pending
    rerenderConnections(conns, { dataMode: 'demo', dataModeResetSeq: 2, onRefresh });
    rerenderConnections(conns, { dataMode: 'live', dataModeResetSeq: 3, onRefresh });
    const recheckAfterAba = within(screen.getByTestId('keyring-status-banner')).getByRole('button', {
      name: /Re-check Keyring/i,
    });
    expect(recheckAfterAba).not.toHaveAttribute('aria-busy');

    // Start a brand-new re-check, then resolve the stale ABA promise — new re-check MUST remain busy!
    const newerDeferred = deferred<void>();
    onRefresh.mockImplementationOnce(() => newerDeferred.promise);
    fireEvent.click(recheckAfterAba);
    expect(recheckAfterAba).toHaveAttribute('aria-busy', 'true');
    await act(async () => {
      abaDeferred.resolve();
      await abaDeferred.promise;
    });
    expect(recheckAfterAba).toHaveAttribute('aria-busy', 'true');
    await act(async () => {
      newerDeferred.resolve();
      await newerDeferred.promise;
    });
    expect(recheckAfterAba).not.toHaveAttribute('aria-busy');

    // Unmount during in-flight recheck settles safely without throwing
    const unmountDeferred = deferred<void>();
    onRefresh.mockImplementationOnce(() => unmountDeferred.promise);
    fireEvent.click(recheckAfterAba);
    unmount();
    await act(async () => {
      unmountDeferred.resolve();
      await unmountDeferred.promise;
    });
  });

  it('uses fresh keyring_status in BackupRestoreCard preview and post_import checklists and splits config_missing counts', async () => {
    const configMissingItem: CredentialChecklistItem = {
      ...SAMPLE_CHECKLIST_ITEM,
      key_id: 'ibkr_us:query_id',
      field: 'query_id',
      status: 'config_missing',
      kind: 'institution_config',
      action_type: 'edit_institution',
    };
    const oauthItem: CredentialChecklistItem = {
      ...SAMPLE_CHECKLIST_ITEM,
      key_id: 'chase_us:access_token',
      connector_type: 'plaid',
      secret_id: 'chase_us',
      field: 'access_token',
      status: 'missing',
      kind: 'oauth_or_sca_flow',
      action_type: 'plaid_link',
    };
    const inspectionReport: BackupInspectionReport = {
      status: 'ok',
      source_kind: 'zip_backup',
      filename: 'backup.zip',
      size_bytes: 1024,
      export_scope: 'connections_config',
      exported_at: '2026-12-20T00:00:00Z',
      app_version: '1.1.0',
      source_data_mode: 'live',
      active_data_mode: 'live',
      compatible: true,
      needs_app_upgrade: false,
      detected_schema_version: 8,
      current_schema_version: 8,
      migration_required: false,
      pending_migrations: [],
      can_full_restore: false,
      can_connections_only: true,
      has_encrypted_credentials: false,
      encrypted_credentials_count: 0,
      encrypted_credential_keys: [],
      keyring_status: UNLOCKED_KEYRING,
      summary: { institutions: 1 },
      connections_preview: { institutions: [], gdrive_folders: [], country_groups: [] },
      credential_setup_checklist: [{ ...SAMPLE_CHECKLIST_ITEM, status: 'ready' }],
      credential_setup_summary: { ...SAMPLE_SUMMARY, ready: 1, missing: 0, action_required: 0 },
      warnings: [],
    };
    const importResult: BackupImportResult = {
      status: 'imported',
      import_mode: 'connections_only',
      filename: 'backup.zip',
      pre_import_backup_path: null,
      migrations_applied: [],
      from_schema_version: 8,
      to_schema_version: 8,
      legacy_sessions_scrubbed: 0,
      imported_summary: { institutions_added: 1 },
      conflicts: [],
      credentials_imported: 0,
      credentials_skipped_existing: 0,
      encrypted_credentials_skipped: false,
      keyring_status: LOCKED_LINUX_KEYRING,
      credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
      credential_setup_summary: SAMPLE_SUMMARY,
      warnings: [],
    };
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name: string) => {
        if (name === 'app_inspect_backup') return inspectionReport;
        if (name === 'app_import_backup') return importResult;
        return {};
      }),
    });

    // Live payload has locked keyring + 1 keyring missing + 1 oauth_or_sca_flow missing + 1 config_missing
    // (with credential_setup_summary intentionally omitted to verify collapsed toggle fallback!)
    const { rerenderConnections } = renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: LOCKED_LINUX_KEYRING,
        backups: [
          {
            filename: 'backup.zip',
            location: 'backups',
            path: '/backups/backup.zip',
            size_bytes: 1024,
            modified_at: '2026-12-20T00:00:00Z',
            kind: 'zip_backup',
            export_scope: 'connections_config',
            schema_version: 8,
            source_data_mode: 'live',
            has_encrypted_credentials: false,
            is_pre_import_backup: false,
          },
        ],
        credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM, oauthItem, configMissingItem],
        credential_setup_summary: undefined,
      }),
      { bridge },
    );

    const liveToggle = screen.getByRole('button', { name: /Show Current Machine Keys \(2 unverified, 1 needed\)/i });
    fireEvent.click(liveToggle);
    expect(screen.getByText(/2 unverified \(keyring locked\)/i)).toBeInTheDocument();
    expect(screen.getByText(/1 setup needed/i)).toBeInTheDocument();

    // Preview response carries fresh UNLOCKED keyring_status -> preview checklist suppresses stale locked warning
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Inspect$/i }));
    });
    const previewRegion = screen.getByRole('region', { name: 'Keys Required on This Computer (Preview)' });
    expect(within(previewRegion).queryByTestId('checklist-keyring-warning')).not.toBeInTheDocument();

    // Post-import response carries fresh LOCKED keyring_status -> post_import checklist shows locked warning
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Import Connections & Config/i }));
    });
    const postImportRegion = screen.getByRole('region', {
      name: 'Next Steps: Keys & Authorizations to Set Up on This Computer',
    });
    expect(within(postImportRegion).getByTestId('checklist-keyring-warning')).toBeInTheDocument();

    // Once refreshed live checklist arrives with UNLOCKED keyring, post_import transitions to unlocked live state
    rerenderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: UNLOCKED_KEYRING,
        credential_setup_checklist: [{ ...SAMPLE_CHECKLIST_ITEM, status: 'ready' }],
        credential_setup_summary: { ...SAMPLE_SUMMARY, ready: 1, missing: 0, action_required: 0 },
      }),
      { bridge },
    );
    expect(within(postImportRegion).queryByTestId('checklist-keyring-warning')).not.toBeInTheDocument();
  });

  it('renders unavailable wording, preserves shared badge precedence, handles null reason/hint and gdrive/unavailable guides', () => {
    renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: { ...UNAVAILABLE_KEYRING, reason: null, unlock_hint: null },
        shared_enable_banking: { has_private_key: true, has_app_id: true, ready: true },
        shared_plaid: {
          has_client_id: true,
          has_secret: true,
          client_id_valid: false,
          secret_valid: true,
          sandbox_ready: false,
          ready: false,
        },
        institutions: [
          makeInstitution({ id: 'ibkr_us', has_credentials: false }),
          makeInstitution({
            id: 'gdrive_statements',
            name: 'Google Drive Statements',
            connector_type: 'gdrive_folder',
            country_group: 'GLOBAL',
            require_vpn_match: false,
            has_credentials: false,
          }),
        ],
        credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
        credential_setup_summary: SAMPLE_SUMMARY,
      }),
      { canSync: false },
    );

    const banner = screen.getByTestId('keyring-status-banner');
    expect(banner).toHaveTextContent('OS Keyring Unavailable (No OS Keyring)');
    expect(banner).toHaveTextContent('while your OS Keyring service is unavailable');
    const recheckBtn = within(banner).getByRole('button', { name: /Re-check Keyring/i });
    expect(recheckBtn).toBeDisabled();
    expect(recheckBtn).toHaveAttribute('title', expect.stringMatching(/Server tools are unavailable/i));
    expect(screen.getByText(/Shared Enable Banking Key:\s*Ready/i)).toBeInTheDocument();
    const plaidBadge = screen.getByText(/Shared Plaid Key:\s*Invalid Format/i);
    expect(plaidBadge).toBeInTheDocument();
    expect(plaidBadge.getAttribute('title')).not.toMatch(/keyring is unavailable/i);
    expect(screen.getByText('Keyring Unavailable')).toBeInTheDocument();
    expect(screen.getByText('Optional OAuth (Unavailable)')).toBeInTheDocument();

    // Unavailable wording does NOT tell users to "unlock" in CredentialForm or BackupRestoreCard
    const credWarn = screen.getByTestId('credential-form-keyring-warning');
    expect(credWarn).toHaveTextContent('Start or configure your OS keyring service');
    expect(credWarn).not.toHaveTextContent(/Unlock it/i);

    fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys \(1 unverified\)/i }));
    const checklistWarn = screen.getByTestId('checklist-keyring-warning');
    expect(checklistWarn).toHaveTextContent('keyring-backed entries cannot be verified while the OS keyring service is unavailable');
    expect(screen.getByText(/1 unverified \(keyring unavailable\)/i)).toBeInTheDocument();

    // Verify guide unavailable & gdriveFolder locked/unavailable wording directly
    const ebGuideUnavail = getInstitutionLinkingGuide('enable_banking', {
      slug: 'openbank_es',
      countryGroup: 'ES',
      isEditing: false,
      keyringUnavailableState: 'unavailable',
    });
    expect(JSON.stringify(ebGuideUnavail.steps)).toContain('Start or configure your OS keyring service');
    const plaidGuideUnavail = getInstitutionLinkingGuide('plaid', {
      slug: 'chase_us',
      countryGroup: 'US',
      isEditing: false,
      keyringUnavailableState: 'unavailable',
    });
    expect(JSON.stringify(plaidGuideUnavail.steps)).toContain('plaid:sandbox_secret');
    const gdriveGuideLocked = getInstitutionLinkingGuide('gdrive_folder', {
      slug: 'gdrive_statements',
      countryGroup: 'GLOBAL',
      isEditing: true,
      gdriveStandaloneOauthConfigured: false,
      keyringUnavailableState: 'locked',
    });
    expect(JSON.stringify(gdriveGuideLocked.steps)).toContain('Google Drive integration above remains available');
  });

  it('hides banner and checklist warning when unlocked or in Demo Mode (even with stale connections.data_mode=live)', () => {
    const inst = makeInstitution({ id: 'ibkr_us', has_credentials: false });
    const { unmount } = renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: UNLOCKED_KEYRING,
        shared_enable_banking: { has_private_key: false, has_app_id: false, ready: false },
        institutions: [inst],
        credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
        credential_setup_summary: SAMPLE_SUMMARY,
      }),
    );

    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    expect(screen.queryByTestId('credential-form-keyring-warning')).not.toBeInTheDocument();
    expect(screen.getByText(/Shared Enable Banking Key:\s*Not Set/i)).toBeInTheDocument();
    expect(screen.getByText('Needs Setup')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys/i }));
    expect(screen.queryByTestId('checklist-keyring-warning')).not.toBeInTheDocument();
    expect(screen.getByText(/1 setup needed/i)).toBeInTheDocument();
    unmount();

    // Authoritative dataMode="demo" suppresses locked live-keyring warnings even while stale connections.data_mode="live"
    renderConnections(
      makeConnections({
        data_mode: 'live',
        keyring_status: LOCKED_LINUX_KEYRING,
        institutions: [inst],
        credential_setup_checklist: [SAMPLE_CHECKLIST_ITEM],
        credential_setup_summary: SAMPLE_SUMMARY,
      }),
      { dataMode: 'demo' },
    );
    expect(screen.queryByTestId('keyring-status-banner')).not.toBeInTheDocument();
    expect(screen.queryByTestId('credential-form-keyring-warning')).not.toBeInTheDocument();
    expect(screen.getByText('Needs Setup')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys/i }));
    expect(screen.queryByTestId('checklist-keyring-warning')).not.toBeInTheDocument();
  });

  it('keeps formatInstitutionAuthLabel aligned with Ready / Keyring Locked / Keyring Unavailable / Optional OAuth / Needs Setup', () => {
    expect(formatInstitutionAuthLabel({ has_credentials: true }, false)).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: true }, 'locked')).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: true }, 'unavailable')).toBe('Ready');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, 'locked')).toBe('Keyring Locked');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, 'unavailable')).toBe('Keyring Unavailable');
    expect(formatInstitutionAuthLabel({ has_credentials: false }, false)).toBe('Needs Setup');
    expect(
      formatInstitutionAuthLabel({ has_credentials: false, connector_type: 'gdrive_folder' }, 'locked'),
    ).toBe('Optional OAuth (Locked)');
    expect(
      formatInstitutionAuthLabel({ has_credentials: false, connector_type: 'gdrive_folder' }, 'unavailable'),
    ).toBe('Optional OAuth (Unavailable)');
    expect(
      formatInstitutionAuthLabel({ has_credentials: false, connector_type: 'gdrive_folder' }, false),
    ).toBe('Needs Setup');
    expect(getInstitutionAuthSortRank({ has_credentials: false, connector_type: 'ibkr_flex' }, 'locked')).toBe(0);
    expect(getInstitutionAuthSortRank({ has_credentials: false, connector_type: 'gdrive_folder' }, 'locked')).toBe(1);
    expect(getInstitutionAuthSortRank({ has_credentials: true, connector_type: 'market_data' }, 'locked')).toBe(2);
  });
});
