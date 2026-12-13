/**
 * Shared synthetic fixtures for UI tests. Import these instead of re-declaring bridges,
 * connection payloads and dashboard-state envelopes in each test file.
 */
import { vi } from 'vitest';
import { EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import type {
  BackupFileSummary,
  ConnectionsPayload,
  CurrencyCode,
  HostBridge,
  InstitutionItem,
  TabId,
} from '../types';

/** Host bridge with every capability enabled and no-op async mocks; override any member. */
export function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({})),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
    ...overrides,
  };
}

/** Recharts legend entries under `root`, in rendered order. */
export function legendLabels(root: Element): Array<string | null> {
  return Array.from(root.querySelectorAll('.recharts-legend-item-text')).map((el) => el.textContent);
}

/** Synthetic enabled, never-synced US institution; override any field. */
export function makeInstitution(overrides: Partial<InstitutionItem> = {}): InstitutionItem {
  return {
    id: 'synthetic_broker_us',
    name: 'Synthetic Broker US',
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
    config: {},
    accounts_count: 0,
    is_fresh_24h: false,
    has_credentials: false,
    ...overrides,
  };
}

/**
 * Live-mode Connections payload with GLOBAL/US/ES country groups and no institutions by default.
 * Derives `institutions_by_country` from `institutions` unless explicitly overridden.
 */
export function makeConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  const institutions = overrides.institutions ?? [];
  const institutionsByCountry: Record<string, InstitutionItem[]> = {};
  if (overrides.institutions_by_country === undefined) {
    for (const inst of institutions) {
      if (!Object.prototype.hasOwnProperty.call(institutionsByCountry, inst.country_group)) {
        institutionsByCountry[inst.country_group] = [];
      }
      institutionsByCountry[inst.country_group].push(inst);
    }
  }
  return {
    data_mode: 'live',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      GLOBAL: { label: 'Global (No VPN)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain', expected_ip_countries: ['ES'] },
    },
    institutions,
    institutions_by_country: institutionsByCountry,
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

/** The version/tool fields an up-to-date server adds to every dashboard-state response. */
export function currentServerFields(): { server_api_version: number; server_app_tools: string[] } {
  return { server_api_version: EXPECTED_SERVER_API_VERSION, server_app_tools: [...REQUIRED_APP_TOOLS] };
}

/**
 * `app_get_dashboard_state`-shaped result from an up-to-date server, merged with tab payload keys.
 * Uses `tab` (matching `app_get_dashboard_state`) rather than `active_tab` (used only by
 * `open_financial_dashboard` to force tab navigation).
 */
export function dashboardStateResult(
  payload: Record<string, unknown> = {},
  { tab = 'overview', currency = 'USD' }: { tab?: TabId; currency?: CurrencyCode } = {},
): Record<string, unknown> {
  return { tab, currency, ...currentServerFields(), ...payload };
}

/** Promise whose resolve/reject are exposed, for holding a mocked server call in flight. */
export function deferred<T = void>(): {
  promise: Promise<T>;
  resolve: (value: T | PromiseLike<T>) => void;
  reject: (reason?: unknown) => void;
} {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function deepFreeze<T>(value: T): T {
  if (value !== null && typeof value === 'object') {
    Object.freeze(value);
    for (const nested of Object.values(value as Record<string, unknown>)) {
      deepFreeze(nested);
    }
  }
  return value;
}

/** Synthetic full-scope ZIP backup listed in the Connections tab's Backup & Restore card. */
export const BACKUP_FILE: BackupFileSummary = deepFreeze({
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
});

/** `app_inspect_backup` result for `BACKUP_FILE`: compatible, no migrations, no credentials. */
export const INSPECTION = deepFreeze({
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
});
