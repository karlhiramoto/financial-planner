import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { BackupRestoreCard } from '../components/BackupRestoreCard';
import { ConnectionsTab } from '../components/ConnectionsTab';
import { ConnectionsPayload, CredentialChecklistItem, HostBridge } from '../types';

function makeConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  return {
    data_mode: 'live',
    imports_dir: '/tmp/fp/imports',
    backups_dir: '/tmp/fp/backups',
    current_schema_version: 6,
    ip_preflight_enabled: true,
    country_groups: {
      US: { label: 'United States', expected_ip_countries: ['US'] },
      GLOBAL: { label: 'Global', expected_ip_countries: [] },
    },
    institutions: [
      {
        id: 'ibkr_us',
        name: 'IBKR US',
        connector_type: 'ibkr_flex',
        country_group: 'US',
        require_vpn_match: true,
        enabled: true,
        sync_cadence_hours: 24,
        last_synced_at: null,
        last_sync_status: null,
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: null,
        is_fresh_24h: false,
        has_credentials: false,
      },
    ],
    institutions_by_country: {},
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    credential_setup_checklist: [
      {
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
        hint: 'Read-only IBKR Flex Web Service Token.',
      },
    ],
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
    ...overrides,
  };
}

function makeBridge(callServerToolImpl: HostBridge['callServerTool']): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: callServerToolImpl,
    sendMessage: vi.fn(async () => undefined),
    updateModelContext: vi.fn(async () => undefined),
    openLink: vi.fn(async () => undefined),
  };
}

describe('BackupRestoreCard', () => {
  it('exports secret-free and passphrase-encrypted backups, validates passphrase, and clears inputs after export', async () => {
    const callTool = vi.fn(async (name: string) => {
      if (name === 'app_list_backups') {
        return { backups_dir: '/tmp/fp/backups', backups: [] };
      }
      if (name === 'app_export_backup') {
        return {
          status: 'exported',
          filename: 'financial-planner-backup-20261207-100000Z.zip',
          backup_path: '/tmp/fp/backups/financial-planner-backup-20261207-100000Z.zip',
          size_bytes: 2048,
          scope: 'full',
          schema_version: 6,
          has_encrypted_credentials: true,
          encrypted_credentials_count: 2,
          summary: { institutions: 1, accounts: 2 },
          backups: [],
        };
      }
      return {};
    });

    const bridge = makeBridge(callTool);
    render(
      <BackupRestoreCard
        connections={makeConnections()}
        bridge={bridge}
        onRefresh={vi.fn(async () => undefined)}
        onChecklistAction={vi.fn()}
      />,
    );

    // Enable encrypted export and test mismatch validation
    fireEvent.click(screen.getByRole('checkbox', { name: /passphrase-encrypted OS Keyring/i }));
    const passInput = screen.getByLabelText('Export Encryption Passphrase') as HTMLInputElement;
    const confirmInput = screen.getByLabelText('Confirm Export Passphrase') as HTMLInputElement;
    fireEvent.change(passInput, { target: { value: 'strong-passphrase-123' } });
    fireEvent.change(confirmInput, { target: { value: 'different-passphrase' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Export Backup/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent(/confirmation does not match/i);
    expect(callTool).not.toHaveBeenCalledWith('app_export_backup', expect.anything());

    // Fix confirmation and submit
    fireEvent.change(confirmInput, { target: { value: 'strong-passphrase-123' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Export Backup/i }));

    await waitFor(() => {
      expect(callTool).toHaveBeenCalledWith(
        'app_export_backup',
        expect.objectContaining({
          scope: 'full',
          include_encrypted_credentials: true,
          passphrase: 'strong-passphrase-123',
        }),
      );
    });
    expect(await screen.findByText(/financial-planner-backup-20261207-100000Z\.zip/)).toBeInTheDocument();
    // Passphrase inputs must be cleared immediately after export
    expect(passInput.value).toBe('');
    expect(confirmInput.value).toBe('');
  });

  it('inspects a legacy v1 backup, runs inline 2-step full restore, and triggers checklist Pre-fill action', async () => {
    const checklistItem: CredentialChecklistItem = {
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
      was_configured_on_source: true,
      included_in_encrypted_bundle: false,
      hint: 'Read-only IBKR Flex Token.',
    };

    const callTool = vi.fn(async (name: string) => {
      if (name === 'app_list_backups') {
        return {
          backups_dir: '/tmp/fp/backups',
          backups: [
            {
              filename: 'legacy_v1.db',
              location: 'backups',
              path: '/tmp/fp/backups/legacy_v1.db',
              size_bytes: 4096,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'raw_sqlite',
              export_scope: null,
              schema_version: 1,
              source_data_mode: null,
              has_encrypted_credentials: false,
              is_pre_import_backup: false,
            },
          ],
        };
      }
      if (name === 'app_inspect_backup') {
        return {
          status: 'ok',
          source_kind: 'raw_sqlite',
          filename: 'legacy_v1.db',
          size_bytes: 4096,
          export_scope: 'full',
          exported_at: null,
          app_version: null,
          source_data_mode: 'unknown',
          active_data_mode: 'live',
          compatible: true,
          needs_app_upgrade: false,
          detected_schema_version: 1,
          current_schema_version: 6,
          migration_required: true,
          pending_migrations: ['v1 -> v2: Add transactions.category_locked column'],
          can_full_restore: true,
          can_connections_only: true,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          encrypted_credential_keys: [],
          summary: { institutions: 1, accounts: 2 },
          connections_preview: { institutions: [], gdrive_folders: [], country_groups: [] },
          credential_setup_checklist: [checklistItem],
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
          warnings: [],
        };
      }
      if (name === 'app_import_backup') {
        return {
          status: 'imported',
          import_mode: 'full',
          filename: 'legacy_v1.db',
          pre_import_backup_path: '/tmp/fp/backups/pre-import-20261207-100000Z.zip',
          migrations_applied: ['v1 -> v2: Added transactions.category_locked column'],
          from_schema_version: 1,
          to_schema_version: 6,
          legacy_sessions_scrubbed: 0,
          imported_summary: { institutions: 1, accounts: 2 },
          conflicts: [],
          credentials_imported: 0,
          credentials_skipped_existing: 0,
          encrypted_credentials_skipped: false,
          credential_setup_checklist: [checklistItem],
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
          warnings: [],
          backups: [],
        };
      }
      return {};
    });

    const onRefresh = vi.fn(async () => undefined);
    const onChecklistAction = vi.fn();
    render(
      <BackupRestoreCard
        connections={makeConnections({
          backups: [
            {
              filename: 'legacy_v1.db',
              location: 'backups',
              path: '/tmp/fp/backups/legacy_v1.db',
              size_bytes: 4096,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'raw_sqlite',
              export_scope: null,
              schema_version: 1,
              source_data_mode: null,
              has_encrypted_credentials: false,
              is_pre_import_backup: false,
            },
          ],
        })}
        bridge={makeBridge(callTool)}
        onRefresh={onRefresh}
        onChecklistAction={onChecklistAction}
      />,
    );

    const inspectBtn = await screen.findByRole('button', { name: 'Inspect' });
    fireEvent.click(inspectBtn);

    expect(await screen.findByText(/Auto-Upgrade Ready/i)).toBeInTheDocument();
    expect(screen.getByText(/v1 -> v2: Add transactions\.category_locked column/)).toBeInTheDocument();

    // 2-step inline confirmation for full restore
    fireEvent.click(screen.getByRole('button', { name: /Restore Full Backup/i }));
    expect(screen.getByText(/Confirm Full Restore:/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Confirm & Restore Database/i }));

    await waitFor(() => {
      expect(callTool).toHaveBeenCalledWith(
        'app_import_backup',
        expect.objectContaining({ backup_path: '/tmp/fp/backups/legacy_v1.db', import_mode: 'full' }),
      );
    });
    expect(onRefresh).toHaveBeenCalled();

    // Click Pre-fill Keyring in post-import checklist
    const prefillBtn = await screen.findByRole('button', { name: 'Pre-fill Keyring' });
    fireEvent.click(prefillBtn);
    expect(onChecklistAction).toHaveBeenCalledWith(
      expect.objectContaining({
        key_id: checklistItem.key_id,
        secret_id: checklistItem.secret_id,
        field: checklistItem.field,
        action_type: 'prefill_keyring',
      }),
    );
  });

  it('blocks incompatible newer schema v7 imports and rejects >5MB file uploads cleanly', async () => {
    const callTool = vi.fn(async (name: string) => {
      if (name === 'app_list_backups') {
        return {
          backups_dir: '/tmp/fp/backups',
          backups: [
            {
              filename: 'future_v7.db',
              location: 'backups',
              path: '/tmp/fp/backups/future_v7.db',
              size_bytes: 2048,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'raw_sqlite',
              export_scope: null,
              schema_version: 7,
              source_data_mode: null,
              has_encrypted_credentials: false,
              is_pre_import_backup: false,
            },
          ],
        };
      }
      if (name === 'app_inspect_backup') {
        return {
          status: 'ok',
          source_kind: 'raw_sqlite',
          filename: 'future_v7.db',
          size_bytes: 2048,
          export_scope: 'full',
          exported_at: null,
          app_version: null,
          source_data_mode: 'unknown',
          active_data_mode: 'live',
          compatible: false,
          needs_app_upgrade: true,
          detected_schema_version: 7,
          current_schema_version: 6,
          migration_required: false,
          pending_migrations: [],
          can_full_restore: false,
          can_connections_only: false,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          encrypted_credential_keys: [],
          summary: {},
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
      }
      return {};
    });

    const { container } = render(
      <BackupRestoreCard
        connections={makeConnections({
          backups: [
            {
              filename: 'future_v7.db',
              location: 'backups',
              path: '/tmp/fp/backups/future_v7.db',
              size_bytes: 2048,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'raw_sqlite',
              export_scope: null,
              schema_version: 7,
              source_data_mode: null,
              has_encrypted_credentials: false,
              is_pre_import_backup: false,
            },
          ],
        })}
        bridge={makeBridge(callTool)}
        onRefresh={vi.fn(async () => undefined)}
        onChecklistAction={vi.fn()}
      />,
    );

    // Inspect v7 -> displays Update Required alert, keeps Close Preview available, and hides restore button
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    expect(await screen.findByText(/Update Financial Planner before importing/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Restore Full Backup/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close Preview' }));
    expect(screen.queryByLabelText('Backup Inspection Preview')).not.toBeInTheDocument();

    // Oversized > 5 MiB file rejected client-side
    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const bigFile = new File([new Uint8Array(6 * 1024 * 1024)], 'huge.zip', { type: 'application/zip' });
    fireEvent.change(fileInput, { target: { files: [bigFile] } });
    expect(await screen.findByText(/exceeds the 5 MB direct upload limit/i)).toBeInTheDocument();
  });

  it('supports secret-free connections_config export, enforces Demo-into-Live on all modes, clears passphrases on mode switch, and refreshes post-import checklist live', async () => {
    const missingItem: CredentialChecklistItem = {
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
      hint: 'IBKR Flex token.',
      was_configured_on_source: true,
      included_in_encrypted_bundle: false,
    };
    const readyItem: CredentialChecklistItem = { ...missingItem, status: 'ready' };

    const demoBackupSummary = {
      filename: 'demo-enc.zip',
      location: 'backups' as const,
      path: '/tmp/fp/backups/demo-enc.zip',
      size_bytes: 2048,
      modified_at: '2026-12-07T09:00:00Z',
      kind: 'zip_backup' as const,
      export_scope: 'connections_config' as const,
      schema_version: 6,
      source_data_mode: 'demo' as const,
      has_encrypted_credentials: true,
      is_pre_import_backup: false,
    };

    const callTool = vi.fn(async (name: string) => {
      if (name === 'app_export_backup') {
        return {
          status: 'exported',
          scope: 'connections_config',
          filename: 'financial-planner-connections-20261207.zip',
          backup_path: '/tmp/fp/backups/financial-planner-connections-20261207.zip',
          size_bytes: 1024,
          schema_version: 6,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          summary: { institutions: 1 },
          backups: [demoBackupSummary],
        };
      }
      if (name === 'app_inspect_backup') {
        return {
          status: 'ok',
          source_kind: 'zip_backup',
          filename: 'demo-enc.zip',
          size_bytes: 2048,
          export_scope: 'connections_config',
          exported_at: '2026-12-07T09:00:00Z',
          app_version: '0.1.0',
          source_data_mode: 'demo',
          active_data_mode: 'live',
          compatible: true,
          needs_app_upgrade: false,
          detected_schema_version: 6,
          current_schema_version: 6,
          migration_required: false,
          pending_migrations: [],
          can_full_restore: false,
          can_connections_only: true,
          has_encrypted_credentials: true,
          encrypted_credentials_count: 1,
          encrypted_credential_keys: ['ibkr_us:token'],
          summary: { institutions: 1 },
          connections_preview: { institutions: [], gdrive_folders: [], country_groups: [] },
          credential_setup_checklist: [missingItem],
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
          warnings: [],
        };
      }
      if (name === 'app_import_backup') {
        return {
          status: 'imported',
          import_mode: 'connections_only',
          filename: 'demo-enc.zip',
          pre_import_backup_path: '/tmp/fp/backups/pre-import-1.zip',
          migrations_applied: [],
          from_schema_version: 6,
          to_schema_version: 6,
          legacy_sessions_scrubbed: 0,
          imported_summary: { institutions_added: 1 },
          conflicts: [],
          credentials_imported: 0,
          credentials_skipped_existing: 0,
          encrypted_credentials_skipped: true,
          credential_setup_checklist: [missingItem],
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
          warnings: [],
          backups: [],
        };
      }
      return {};
    });

    const onBackupImported = vi.fn(async () => undefined);
    const baseConnections = makeConnections({
      data_mode: 'live',
      backups: [
        {
          filename: 'demo-enc.zip',
          location: 'backups',
          path: '/tmp/fp/backups/demo-enc.zip',
          size_bytes: 2048,
          modified_at: '2026-12-07T09:00:00Z',
          kind: 'zip_backup',
          export_scope: 'connections_config',
          schema_version: 6,
          source_data_mode: 'demo',
          has_encrypted_credentials: true,
          is_pre_import_backup: false,
        },
      ],
      credential_setup_checklist: [missingItem],
    });

    const { rerender } = render(
      <BackupRestoreCard
        connections={baseConnections}
        bridge={makeBridge(callTool)}
        onRefresh={vi.fn(async () => undefined)}
        onBackupImported={onBackupImported}
        onChecklistAction={vi.fn()}
      />,
    );

    // 1. Secret-free connections_config export
    fireEvent.change(screen.getByLabelText('Export Scope'), { target: { value: 'connections_config' } });
    fireEvent.click(screen.getByRole('button', { name: /Create Export Backup/i }));
    await waitFor(() => {
      expect(callTool).toHaveBeenCalledWith('app_export_backup', {
        scope: 'connections_config',
        label: null,
        include_encrypted_credentials: false,
        passphrase: null,
      });
    });

    // 2. Inspect Demo backup in Live mode -> Demo-into-Live blocks BOTH connections_only AND credentials_only
    fireEvent.click(screen.getByRole('button', { name: 'Inspect' }));
    expect(await screen.findByText(/exported from Demo Mode/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Import Connections & Config/i })).toBeDisabled();

    fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'credentials_only' } });
    expect(screen.getByRole('button', { name: /Unlock Encrypted Keys/i })).toBeDisabled();

    // Check Demo-into-Live confirmation -> button unlocks; switch back to connections_only and import
    fireEvent.click(screen.getByRole('checkbox', { name: /exported from Demo Mode/i }));
    expect(screen.getByRole('button', { name: /Unlock Encrypted Keys/i })).not.toBeDisabled();

    // Short passphrase validation in credentials_only
    fireEvent.change(screen.getByLabelText('Backup Decryption Passphrase'), { target: { value: 'short' } });
    fireEvent.click(screen.getByRole('button', { name: /Unlock Encrypted Keys/i }));
    expect(await screen.findByText(/at least 12 characters/i)).toBeInTheDocument();

    // Switch back to connections_only without passphrase and execute import
    fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'connections_only' } });
    fireEvent.change(screen.getByLabelText('Backup Decryption Passphrase'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: /Import Connections & Config/i }));

    await waitFor(() => {
      expect(onBackupImported).toHaveBeenCalledWith('connections_only');
    });
    // Preview clears automatically after successful import
    expect(screen.queryByLabelText('Backup Inspection Preview')).not.toBeInTheDocument();

    // Live connections refresh updates post-import checklist status immediately from Missing -> Set,
    // removes resolved config_missing items, reconciles SimpleFIN access_url -> setup_token,
    // and keeps optional gdrive_oauth missing from inflating action_required!
    const optionalGdriveMissing: CredentialChecklistItem = {
      key_id: 'gdrive_oauth:token_json',
      scope: 'shared',
      connector_type: 'gdrive_folder',
      secret_id: 'gdrive_oauth',
      field: 'token_json',
      required: false,
      status: 'missing',
      kind: 'keyring_key',
      action_type: 'prefill_keyring',
      portability: 'session_or_rotating',
      used_by_institutions: ['folder:Docs'],
      institution_enabled: true,
      hint: 'Optional standalone OAuth token.',
      was_configured_on_source: true,
      included_in_encrypted_bundle: false,
    };
    const sfSetupReady: CredentialChecklistItem = {
      key_id: 'sf_1:setup_token',
      scope: 'institution',
      connector_type: 'simplefin',
      secret_id: 'sf_1',
      field: 'setup_token',
      required: true,
      status: 'ready',
      kind: 'keyring_key',
      action_type: 'prefill_keyring',
      portability: 'reusable',
      used_by_institutions: ['sf_1'],
      institution_enabled: true,
      hint: 'SimpleFIN setup token.',
      was_configured_on_source: null,
      included_in_encrypted_bundle: false,
    };
    rerender(
      <BackupRestoreCard
        connections={makeConnections({
          ...baseConnections,
          credential_setup_checklist: [readyItem, sfSetupReady, optionalGdriveMissing],
        })}
        bridge={makeBridge(callTool)}
        onRefresh={vi.fn(async () => undefined)}
        onBackupImported={onBackupImported}
        onChecklistAction={vi.fn()}
      />,
    );
    expect(screen.getAllByText('Set').length).toBeGreaterThanOrEqual(2);
    // Optional gdrive_oauth (required: false) must NOT trigger a red "setup needed" badge!
    const resultSection = screen.getByRole('region', { name: 'Import Result Summary' });
    expect(resultSection).not.toHaveTextContent('setup needed');

    // Type an export passphrase before switching data_mode -> verify mode switch clears passphrase & unchecks encryption
    fireEvent.click(screen.getByRole('checkbox', { name: /Include passphrase-encrypted OS Keyring credentials/i }));
    const exportPassInput = screen.getByLabelText('Export Encryption Passphrase') as HTMLInputElement;
    fireEvent.change(exportPassInput, { target: { value: 'sensitive-passphrase-123' } });
    expect(exportPassInput.value).toBe('sensitive-passphrase-123');

    rerender(
      <BackupRestoreCard
        connections={makeConnections({ ...baseConnections, data_mode: 'demo' })}
        bridge={makeBridge(callTool)}
        onRefresh={vi.fn(async () => undefined)}
        onBackupImported={onBackupImported}
        onChecklistAction={vi.fn()}
      />,
    );
    expect(screen.queryByRole('region', { name: 'Import Result Summary' })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Export Encryption Passphrase')).not.toBeInTheDocument();
  });

  it('shows red danger alert and Close Preview for FK-broken incompatible backups', async () => {
    const callTool = vi.fn(async (name: string) => {
      if (name === 'app_inspect_backup') {
        return {
          status: 'ok',
          source_kind: 'raw_sqlite',
          filename: 'broken_fk.db',
          size_bytes: 2048,
          export_scope: 'full',
          exported_at: null,
          app_version: null,
          source_data_mode: 'unknown',
          active_data_mode: 'live',
          compatible: false,
          needs_app_upgrade: false,
          detected_schema_version: 6,
          current_schema_version: 6,
          migration_required: false,
          pending_migrations: [],
          can_full_restore: false,
          can_connections_only: false,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          encrypted_credential_keys: [],
          summary: {},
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
          warnings: ['Database contains 1 foreign-key violation(s) in table(s): accounts.'],
        };
      }
      return {};
    });

    render(
      <BackupRestoreCard
        connections={makeConnections({
          backups: [
            {
              filename: 'broken_fk.db',
              location: 'backups',
              path: '/tmp/fp/backups/broken_fk.db',
              size_bytes: 2048,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'raw_sqlite',
              export_scope: null,
              schema_version: 6,
              source_data_mode: null,
              has_encrypted_credentials: false,
              is_pre_import_backup: false,
            },
          ],
        })}
        bridge={makeBridge(callTool)}
        onRefresh={vi.fn(async () => undefined)}
        onChecklistAction={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Inspect' }));
    expect(await screen.findByText(/Cannot Import \(Integrity \/ FK Issue\)/i)).toBeInTheDocument();
    expect(screen.getByText(/failed compatibility or foreign-key integrity checks/i)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Restore Full Backup/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close Preview' }));
    expect(screen.queryByRole('region', { name: 'Backup Inspection Preview' })).not.toBeInTheDocument();
  });

  it('blocks Live/raw-DB imports while in Demo Mode and closes open auth dialogs on credentials_only unlock in ConnectionsTab', async () => {
    const liveInDemoInspection = {
      status: 'ok',
      source_kind: 'zip_backup',
      filename: 'live_export.zip',
      size_bytes: 4096,
      export_scope: 'full',
      exported_at: '2026-12-07T09:00:00Z',
      app_version: '0.1.0',
      source_data_mode: 'live',
      active_data_mode: 'demo',
      compatible: true,
      needs_app_upgrade: false,
      detected_schema_version: 6,
      current_schema_version: 6,
      migration_required: false,
      pending_migrations: [],
      can_full_restore: false,
      can_connections_only: false,
      has_encrypted_credentials: true,
      encrypted_credentials_count: 1,
      encrypted_credential_keys: ['ibkr_us:token'],
      summary: { institutions: 1, accounts: 2 },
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
      warnings: [
        'Demo Mode only accepts Demo Mode backups to keep demo_ledger.db strictly synthetic. Switch to Live Ledger before importing this backup.',
      ],
    };

    const demoCallTool = vi.fn(async (name: string) => {
      if (name === 'app_inspect_backup') return liveInDemoInspection;
      return {};
    });

    const { unmount } = render(
      <BackupRestoreCard
        connections={makeConnections({
          data_mode: 'demo',
          backups: [
            {
              filename: 'live_export.zip',
              location: 'backups',
              path: '/tmp/fp/backups/live_export.zip',
              size_bytes: 4096,
              modified_at: '2026-12-07T09:00:00Z',
              kind: 'zip_backup',
              export_scope: 'full',
              schema_version: 6,
              source_data_mode: 'live',
              has_encrypted_credentials: true,
              is_pre_import_backup: false,
            },
          ],
        })}
        bridge={makeBridge(demoCallTool)}
        onRefresh={vi.fn(async () => undefined)}
        onChecklistAction={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Inspect' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(/Demo Mode only accepts Demo Mode backups/i);
    expect(screen.queryByRole('button', { name: /Restore Full Backup/i })).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Import Mode')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Close Preview' })).toBeInTheDocument();
    unmount();

    // Verify ConnectionsTab closes an open Enable Banking SCA dialog when credentials_only unlock completes
    const ebConnections = makeConnections({
      data_mode: 'live',
      institutions: [
        {
          id: 'openbank_es',
          name: 'Openbank ES',
          connector_type: 'enable_banking',
          country_group: 'ES',
          require_vpn_match: true,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          is_fresh_24h: false,
          has_credentials: false,
          config: { aspsp_name: 'Openbank', aspsp_country: 'ES' },
        },
      ],
      shared_enable_banking: {
        has_app_id: true,
        has_private_key: true,
        ready: true,
      },
      backups: [
        {
          filename: 'enc_keys.zip',
          location: 'backups',
          path: '/tmp/fp/backups/enc_keys.zip',
          size_bytes: 2048,
          modified_at: '2026-12-07T09:00:00Z',
          kind: 'zip_backup',
          export_scope: 'connections_config',
          schema_version: 6,
          source_data_mode: 'live',
          has_encrypted_credentials: true,
          is_pre_import_backup: false,
        },
      ],
    });

    const connCallTool = vi.fn(async (name: string) => {
      if (name === 'app_enable_banking_list_aspsps') {
        return { aspsps: [{ name: 'Openbank', country: 'ES' }] };
      }
      if (name === 'app_inspect_backup') {
        return {
          status: 'ok',
          source_kind: 'zip_backup',
          filename: 'enc_keys.zip',
          size_bytes: 2048,
          export_scope: 'connections_config',
          exported_at: '2026-12-07T09:00:00Z',
          app_version: '0.1.0',
          source_data_mode: 'live',
          active_data_mode: 'live',
          compatible: true,
          needs_app_upgrade: false,
          detected_schema_version: 6,
          current_schema_version: 6,
          migration_required: false,
          pending_migrations: [],
          can_full_restore: false,
          can_connections_only: true,
          has_encrypted_credentials: true,
          encrypted_credentials_count: 1,
          encrypted_credential_keys: ['ibkr_us:token'],
          summary: { institutions: 1 },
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
      }
      if (name === 'app_import_backup') {
        return {
          status: 'imported',
          import_mode: 'credentials_only',
          filename: 'enc_keys.zip',
          pre_import_backup_path: null,
          migrations_applied: [],
          from_schema_version: 6,
          to_schema_version: 6,
          legacy_sessions_scrubbed: 0,
          imported_summary: { credentials_imported: 1 },
          conflicts: [],
          credentials_imported: 1,
          credentials_skipped_existing: 0,
          encrypted_credentials_skipped: false,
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
          backups: [],
        };
      }
      return {};
    });

    render(
      <ConnectionsTab
        connections={ebConnections}
        bridge={makeBridge(connCallTool)}
        canSync={true}
        syncPending={false}
        syncingCountry={null}
        onSyncCountry={vi.fn(async () => undefined)}
        onRefresh={vi.fn(async () => undefined)}
        onLoadDemo={vi.fn(async () => undefined)}
        onSwitchToLive={vi.fn(async () => undefined)}
      />,
    );

    // Open Enable Banking SCA panel
    fireEvent.click(screen.getByRole('button', { name: /Authorize SCA/i }));
    expect(await screen.findByRole('region', { name: 'Enable Banking AIS Authorization' })).toBeInTheDocument();

    // Inspect encrypted backup and run credentials_only unlock -> open SCA panel MUST close!
    fireEvent.click(screen.getByRole('button', { name: 'Inspect' }));
    const modeSelect = await screen.findByLabelText('Import Mode');
    fireEvent.change(modeSelect, { target: { value: 'credentials_only' } });
    fireEvent.change(screen.getByLabelText('Backup Decryption Passphrase'), {
      target: { value: 'strong-passphrase-123' },
    });
    fireEvent.click(screen.getByRole('button', { name: /Unlock Encrypted Keys/i }));

    await waitFor(() => {
      expect(connCallTool).toHaveBeenCalledWith(
        'app_import_backup',
        expect.objectContaining({ credentials_only: true }),
      );
    });
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: 'Enable Banking AIS Authorization' })).not.toBeInTheDocument();
    });
  });

  it('formats saved backup sizes just under 1 MiB as 1.00 MB via shared formatBytes', () => {
    const backup = {
      filename: 'near-1mib-backup.zip',
      location: 'backups' as const,
      path: '/tmp/fp/backups/near-1mib-backup.zip',
      size_bytes: 1024 * 1024 - 1,
      modified_at: '2026-12-07T10:00:00Z',
      kind: 'zip_backup' as const,
      export_scope: 'full' as const,
      schema_version: 6,
      source_data_mode: 'live' as const,
      has_encrypted_credentials: false,
      is_pre_import_backup: false,
    };

    render(
      <BackupRestoreCard
        connections={makeConnections({ backups: [backup] })}
        bridge={makeBridge(vi.fn(async () => ({ backups_dir: '/tmp/fp/backups', backups: [backup] })))}
        onRefresh={vi.fn(async () => undefined)}
        onChecklistAction={vi.fn()}
      />,
    );

    expect(screen.getByText('near-1mib-backup.zip')).toBeInTheDocument();
    expect(screen.getByText('1.00 MB')).toBeInTheDocument();
    expect(screen.queryByText('1024.0 KB')).not.toBeInTheDocument();
  });
});
