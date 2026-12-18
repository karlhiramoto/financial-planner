/**
 * Characterization and hardening tests for the Connections tab's Add / Edit Institution form:
 * the create payload per connector (trimmed fields, per-connector config, GLOBAL VPN rule, blank
 * portal as null), masked Enable Banking `session_id` secret-input hardening and auto-remask,
 * the edit prefill from each institution's config and the changed-keys-only update payload,
 * connector and country switches, Cancel Edit, the save lifecycle (busy label and guards,
 * blank-field guards, error banner, form reset only when no other edit started mid-save,
 * unmount), live <-> demo data-mode isolation (form reset and dropping late saves / setup-link
 * rejections), in-form Next Steps to Link guide behaviors, and the parent boundaries that touch
 * the form: row Edit and checklist Edit Connection (closing the delete confirmation and clearing
 * the tab banner), deleting the edited institution (including in-flight delete races), and full /
 * connections_only / credentials_only backup restores. ConnectionsTab is rendered directly so each
 * test controls the bridge, `onRefresh`, and the connections payload.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, CredentialChecklistItem, HostBridge, InstitutionItem } from '../types';
import { BACKUP_FILE, INSPECTION, deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const INSTITUTIONS: InstitutionItem[] = [
  makeInstitution({
    id: 'synthetic_flex',
    name: 'Synthetic Flex',
    connector_type: 'ibkr_flex',
    country_group: 'US',
    require_vpn_match: true,
    portal_url: 'https://example.test/flex',
    config: { query_id: ' 777 ' },
  }),
  makeInstitution({
    id: 'synthetic_schwab_mcp',
    name: 'Synthetic Schwab MCP',
    connector_type: 'schwab_mcp',
    country_group: 'US',
    require_vpn_match: false,
    config: { mcp_url: ' https://example.test/mcp ' },
  }),
  makeInstitution({
    id: 'synthetic_eb',
    name: 'Synthetic EB Bank',
    connector_type: 'enable_banking',
    country_group: 'ES',
    config: {
      app_id: ' legacy-app ',
      aspsp_name: ' Synthetic Banco ',
      aspsp_country: ' pt ',
      redirect_url: ' https://example.test/cb ',
    },
  }),
  makeInstitution({
    id: 'synthetic_plaid',
    name: 'Synthetic Plaid Bank',
    connector_type: 'plaid',
    config: { environment: ' SANDBOX ' },
  }),
  makeInstitution({
    id: 'synthetic_global',
    name: 'Synthetic Global Portal',
    connector_type: 'browser_fallback',
    country_group: 'GLOBAL',
    require_vpn_match: true,
  }),
  makeInstitution({ id: 'synthetic_teller', name: 'Synthetic Teller', connector_type: 'teller' }),
  makeInstitution({ id: 'synthetic_custom', name: 'Synthetic Custom', connector_type: 'synthetic_custom_type' }),
  makeInstitution({ id: 'synthetic_jp', name: 'Synthetic JP Bank', connector_type: 'manual', country_group: 'JP' }),
  makeInstitution({ id: 'synthetic_drive', name: 'Synthetic Drive Folder', connector_type: 'gdrive_folder', country_group: 'GLOBAL' }),
];

const EDIT_CHECKLIST_ITEM: CredentialChecklistItem = {
  key_id: 'synthetic_flex:config',
  scope: 'institution',
  connector_type: 'ibkr_flex',
  secret_id: 'synthetic_flex',
  field: 'query_id',
  required: true,
  status: 'config_missing',
  kind: 'institution_config',
  action_type: 'edit_institution',
  portability: 'reusable',
  used_by_institutions: ['synthetic_flex'],
  institution_enabled: true,
  was_configured_on_source: null,
  included_in_encrypted_bundle: false,
  hint: 'Synthetic hint.',
};

function connectionsFor(): ConnectionsPayload {
  return makeConnections({
    data_mode: 'live',
    backups: [BACKUP_FILE],
    country_groups: {
      GLOBAL: { label: 'Global (No VPN)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain', expected_ip_countries: ['ES'] },
      ' ca ': { label: 'Canada', expected_ip_countries: ['CA'] },
    },
    institutions: INSTITUTIONS,
    credential_setup_checklist: [EDIT_CHECKLIST_ITEM],
    credential_setup_summary: {
      total: 1,
      ready: 0,
      missing: 0,
      invalid: 0,
      config_missing: 1,
      info: 0,
      optional: 0,
      deprecated: 0,
      action_required: 1,
    },
  });
}

type ToolHandler = (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;

interface TabPropOverrides {
  dataMode?: 'demo' | 'live';
  dataModeResetSeq?: number;
  modeSwitching?: boolean;
}

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  onRefresh: ReturnType<typeof vi.fn>;
  onLoadDemo: ReturnType<typeof vi.fn>;
  onSwitchToLive: ReturnType<typeof vi.fn>;
  unmount: () => void;
  /** Re-renders with new bridge overrides, connections payload overrides, and/or ConnectionsTab props. */
  rerenderWith: (
    bridgeOverrides?: Partial<HostBridge>,
    connectionsOverrides?: Partial<ConnectionsPayload>,
    tabProps?: TabPropOverrides,
  ) => void;
}

const defaultHandler: ToolHandler = async (name, args) => {
  if (name === 'app_add_gdrive_folder') throw new Error('Folder not shared');
  if (name === 'app_delete_institution') return { status: 'deleted', deleted_accounts: 0, warnings: [] };
  if (name === 'app_inspect_backup') return INSPECTION as unknown as Record<string, unknown>;
  if (name === 'app_import_backup') {
    return {
      ...(INSPECTION as unknown as Record<string, unknown>),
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
  return {};
};

function renderTab(handler: ToolHandler = defaultHandler, bridgeOverrides: Partial<HostBridge> = {}): Harness {
  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => handler(name, args));
  const onRefresh = vi.fn(async () => {});
  const onSyncCountry = vi.fn(async () => {});
  const onLoadDemo = vi.fn(async () => {});
  const onSwitchToLive = vi.fn(async () => {});
  const tab = (bridge: HostBridge, connections: ConnectionsPayload, tabProps: TabPropOverrides = {}) => (
    <ConnectionsTab
      connections={connections}
      bridge={bridge}
      dataMode={tabProps.dataMode}
      dataModeResetSeq={tabProps.dataModeResetSeq}
      modeSwitching={tabProps.modeSwitching}
      canSync
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={onSyncCountry}
      onRefresh={onRefresh}
      onLoadDemo={onLoadDemo}
      onSwitchToLive={onSwitchToLive}
    />
  );
  const { rerender, unmount } = render(tab(makeBridge({ callServerTool, ...bridgeOverrides }), connectionsFor()));
  const rerenderWith = (
    nextBridge: Partial<HostBridge> = {},
    nextConnections: Partial<ConnectionsPayload> = {},
    tabProps: TabPropOverrides = {},
  ) =>
    rerender(
      tab(
        makeBridge({ callServerTool, ...bridgeOverrides, ...nextBridge }),
        { ...connectionsFor(), ...nextConnections },
        tabProps,
      ),
    );
  return { callServerTool, onRefresh, onLoadDemo, onSwitchToLive, unmount, rerenderWith };
}

/** Routes `app_add_institution` through deferreds so a test can hold each save open. */
function renderWithPendingSaves() {
  const saves: Array<ReturnType<typeof deferred<Record<string, unknown>>>> = [];
  const h = renderTab(async (name, args) => {
    if (name !== 'app_add_institution') return defaultHandler(name, args);
    const d = deferred<Record<string, unknown>>();
    saves.push(d);
    return d.promise;
  });
  return { h, saves };
}

function addCalls(h: Harness): Array<Record<string, unknown>> {
  return h.callServerTool.mock.calls
    .filter(([n]) => n === 'app_add_institution')
    .map(([, args]) => (args as { payload: Record<string, unknown> }).payload);
}
function lastPayload(h: Harness): Record<string, unknown> {
  const all = addCalls(h);
  return all[all.length - 1];
}

const form = (): HTMLElement => screen.getByRole('form', { name: /^(Add|Edit) Institution$/ });
const input = (label: string): HTMLInputElement => within(form()).getByLabelText(label) as HTMLInputElement;
const select = (label: string): HTMLSelectElement => within(form()).getByLabelText(label) as HTMLSelectElement;
const queryInput = (label: string): HTMLElement | null => within(form()).queryByLabelText(label);
const vpnBox = (): HTMLInputElement => within(form()).getByRole('checkbox', { name: 'Require VPN match' }) as HTMLInputElement;
const submitButton = (): HTMLButtonElement =>
  within(form()).getByRole('button', { name: /^(Save|Save Changes|Saving\.\.\.)$/ }) as HTMLButtonElement;
const heading = (): string => within(form()).getByRole('heading', { level: 3 }).textContent ?? '';

function type(label: string, value: string): void {
  fireEvent.change(input(label), { target: { value } });
}
function choose(label: string, value: string): void {
  fireEvent.change(select(label), { target: { value } });
}
async function submit(): Promise<void> {
  await act(async () => {
    fireEvent.submit(form());
  });
}
async function editRow(name: string): Promise<void> {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: `Edit ${name}` }));
  });
}
function cancelEdit(): void {
  fireEvent.click(within(form()).getByRole('button', { name: /Cancel Edit/ }));
}

/** Shows a tab-level banner via a failed Drive link. */
async function showTabBanner(): Promise<void> {
  fireEvent.change(screen.getByLabelText('Google Drive folder URL or ID'), { target: { value: 'DEMO_FOLDER_INST' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));
  });
  expect(screen.getByText('Could not link Drive folder: Folder not shared')).toBeInTheDocument();
}

const EB_FIELDS = [
  'Enable Banking Bank Name',
  'Enable Banking Bank Country',
  'Enable Banking Redirect URL',
  'Enable Banking Application ID',
  'Enable Banking Session ID',
];

function fillAllEnableBankingFields(): void {
  type('Enable Banking Bank Name', '  Synthetic Banco Nuevo  ');
  type('Enable Banking Bank Country', 'pt');
  type('Enable Banking Redirect URL', '  https://example.test/new-cb  ');
  type('Enable Banking Application ID', '  new-app  ');
  type('Enable Banking Session ID', '  synthetic-session  ');
}

function expectBlankAddForm(): void {
  expect(heading()).toBe('Add Institution');
  expect(form()).toHaveAccessibleName('Add Institution');
  expect(input('Institution Slug').value).toBe('');
  expect(input('Institution Slug')).not.toHaveAttribute('readonly');
  expect(input('Institution Display Name').value).toBe('');
  expect(select('Connector Type').value).toBe('ibkr_flex');
  expect(select('Connector Type')).not.toBeDisabled();
  expect(select('Country / VPN Group').value).toBe('US');
  expect(vpnBox().checked).toBe(true);
  expect(input('Optional Portal URL').value).toBe('');
  expect(input('IBKR Flex Query ID').value).toBe('');
  expect(submitButton()).toHaveTextContent(/^\s*Save$/);
}

describe('Add Institution (create)', () => {
  it('saves an IBKR Flex institution with trimmed fields, then resets the form and refreshes', async () => {
    const { h, saves } = renderWithPendingSaves();
    type('Institution Slug', '  synthetic_new  ');
    type('Institution Display Name', '  Synthetic New  ');
    type('IBKR Flex Query ID', '  123  ');
    type('Optional Portal URL', '  https://example.test/p  ');
    choose('Country / VPN Group', 'GLOBAL');
    choose('Country / VPN Group', 'ES');
    expect(vpnBox().checked).toBe(true);
    await submit();

    expect(submitButton()).toHaveTextContent('Saving...');
    expect(submitButton()).toBeDisabled();
    expect(lastPayload(h)).toEqual({
      mode: 'create',
      id: 'synthetic_new',
      name: 'Synthetic New',
      connector_type: 'ibkr_flex',
      country_group: 'ES',
      require_vpn_match: true,
      portal_url: 'https://example.test/p',
      config: { query_id: '123' },
    });
    expect(h.onRefresh).not.toHaveBeenCalled();

    await act(async () => {
      saves[0].resolve({});
    });
    expectBlankAddForm();
    expect(screen.getByText('Institution saved to local ledger.')).toBeInTheDocument();
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('saves an MCP endpoint, applies the GLOBAL no-VPN rule, and sends a blank portal as null', async () => {
    const h = renderTab();
    choose('Connector Type', 'schwab_mcp');
    expect(queryInput('IBKR Flex Query ID')).toBeNull();
    type('Institution Slug', 'synthetic_mcp_new');
    type('Institution Display Name', 'Synthetic MCP New');
    type('Optional Custom MCP Endpoint URL', '  https://example.test/mcp-new  ');
    type('Optional Portal URL', '   ');
    choose('Country / VPN Group', 'GLOBAL');
    expect(vpnBox().checked).toBe(false);
    expect(vpnBox()).toBeDisabled();
    await submit();
    expect(lastPayload(h)).toEqual({
      mode: 'create',
      id: 'synthetic_mcp_new',
      name: 'Synthetic MCP New',
      connector_type: 'schwab_mcp',
      country_group: 'GLOBAL',
      require_vpn_match: false,
      portal_url: null,
      config: { mcp_url: 'https://example.test/mcp-new' },
    });
  });

  it('sends no extra config for a blank Flex query or a connector without an extra field', async () => {
    const h = renderTab();
    type('Institution Slug', 'synthetic_blank_q');
    type('Institution Display Name', 'Synthetic Blank Q');
    type('IBKR Flex Query ID', '   ');
    choose('Country / VPN Group', 'US');
    fireEvent.click(vpnBox());
    expect(vpnBox().checked).toBe(false);
    await submit();
    expect(lastPayload(h)).toMatchObject({ require_vpn_match: false });
    expect(lastPayload(h).config).toEqual({});

    choose('Connector Type', 'browser_fallback');
    type('Institution Slug', 'synthetic_portal_new');
    type('Institution Display Name', 'Synthetic Portal New');
    await submit();
    expect(lastPayload(h)).toMatchObject({ connector_type: 'browser_fallback' });
    expect(lastPayload(h).config).toEqual({});
  });

  it('saves every Enable Banking field trimmed (bank country uppercased as typed), and none when blank', async () => {
    const h = renderTab();
    choose('Connector Type', 'enable_banking');
    type('Institution Slug', 'synthetic_eb_new');
    type('Institution Display Name', 'Synthetic EB New');
    fillAllEnableBankingFields();
    expect(input('Enable Banking Bank Country').value).toBe('PT');
    await submit();
    expect(lastPayload(h)).toMatchObject({
      connector_type: 'enable_banking',
      config: {
        application_id: 'new-app',
        session_id: 'synthetic-session',
        aspsp_name: 'Synthetic Banco Nuevo',
        aspsp_country: 'PT',
        redirect_url: 'https://example.test/new-cb',
      },
    });

    choose('Connector Type', 'enable_banking');
    type('Institution Slug', 'synthetic_eb_blank');
    type('Institution Display Name', 'Synthetic EB Blank');
    for (const label of EB_FIELDS) type(label, '   ');
    await submit();
    expect(lastPayload(h)).toMatchObject({ connector_type: 'enable_banking' });
    expect(lastPayload(h).config).toEqual({});
  });

  it('masks Enable Banking Session ID with secret-input hardening and auto-remasks on transitions', async () => {
    const { h, saves } = renderWithPendingSaves();
    choose('Connector Type', 'enable_banking');
    const sessionInput = input('Enable Banking Session ID');
    const toggleBtn = within(form()).getByRole('button', { name: 'Show session ID' });

    expect(sessionInput).toHaveAttribute('type', 'password');
    expect(sessionInput).toHaveAttribute('autocomplete', 'new-password');
    expect(sessionInput).toHaveAttribute('autocapitalize', 'off');
    expect(sessionInput).toHaveAttribute('autocorrect', 'off');
    expect(sessionInput).toHaveAttribute('spellcheck', 'false');
    expect(sessionInput).toHaveAttribute('data-1p-ignore', 'true');
    expect(sessionInput).toHaveAttribute('data-lpignore', 'true');
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'false');
    expect(toggleBtn).toHaveAttribute('aria-controls', sessionInput.id);

    // Reveal then verify connector switch remasks
    fireEvent.click(toggleBtn);
    expect(sessionInput).toHaveAttribute('type', 'text');
    expect(toggleBtn).toHaveAttribute('aria-pressed', 'true');
    choose('Connector Type', 'plaid');
    choose('Connector Type', 'enable_banking');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');

    // Reveal, start save -> input is readOnly and toggle is ignored while saving, then remasks on save
    type('Institution Slug', 'synthetic_eb_masked');
    type('Institution Display Name', 'Synthetic EB Masked');
    type('Enable Banking Session ID', 'synthetic-secret-session');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    await submit();
    expect(input('Enable Banking Session ID')).toHaveAttribute('readonly');
    expect(within(form()).getByRole('button', { name: 'Show session ID' })).toHaveAttribute(
      'aria-disabled',
      'true',
    );
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');

    await act(async () => {
      saves[0].resolve({});
    });
    choose('Connector Type', 'enable_banking');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');

    // Starting an edit also remasks
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    await editRow('Synthetic EB Bank');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    expect(input('Enable Banking Session ID').value).toBe('');
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('always sends the chosen Plaid environment', async () => {
    const h = renderTab();
    choose('Connector Type', 'plaid');
    type('Institution Slug', 'synthetic_plaid_sb');
    type('Institution Display Name', 'Synthetic Plaid Sandbox');
    choose('Plaid Environment', 'sandbox');
    expect(select('Plaid Environment').value).toBe('sandbox');
    await submit();
    expect(lastPayload(h)).toMatchObject({ connector_type: 'plaid', config: { environment: 'sandbox' } });

    choose('Connector Type', 'plaid');
    type('Institution Slug', 'synthetic_plaid_prod');
    type('Institution Display Name', 'Synthetic Plaid Prod');
    await submit();
    expect(lastPayload(h)).toMatchObject({ connector_type: 'plaid', config: { environment: 'production' } });
  });

  it('a connector switch clears every connector-specific field', () => {
    renderTab();
    type('IBKR Flex Query ID', '999');
    choose('Connector Type', 'schwab_mcp');
    expect(input('Optional Custom MCP Endpoint URL').value).toBe('');

    choose('Connector Type', 'enable_banking');
    fillAllEnableBankingFields();
    choose('Connector Type', 'plaid');
    choose('Plaid Environment', 'sandbox');
    choose('Connector Type', 'enable_banking');
    for (const label of EB_FIELDS) expect(input(label).value).toBe('');
    choose('Connector Type', 'plaid');
    expect(select('Plaid Environment').value).toBe('production');
  });

  it('lists the default and configured non-EU country groups once each, omits EU, and includes Other', () => {
    renderTab();
    const options = Array.from(select('Country / VPN Group').options).map((o) => o.value);
    expect(options).toEqual(['US', 'ES', 'GLOBAL', 'CA', '__OTHER__']);
    expect(options).not.toContain('EU');
  });

  it('supports Other country with valid 2-letter ISO code and rejects invalid codes', async () => {
    const h = renderTab();
    type('Institution Slug', 'synthetic_de_bank');
    type('Institution Display Name', 'Synthetic Germany Bank');
    choose('Country / VPN Group', '__OTHER__');
    expect(vpnBox().checked).toBe(true);
    expect(vpnBox()).not.toBeDisabled();

    // Invalid 2-letter code shows inline error and blocks submit
    type('Other ISO Country Code', 'xx');
    expect(input('Other ISO Country Code').value).toBe('XX');
    expect(within(form()).getByRole('alert')).toHaveTextContent(/valid 2-letter ISO country code/i);
    await submit();
    expect(addCalls(h)).toHaveLength(0);

    // EU is not a valid ISO 3166-1 alpha-2 country code
    type('Other ISO Country Code', 'eu');
    expect(within(form()).getByRole('alert')).toHaveTextContent(/valid 2-letter ISO country code/i);
    await submit();
    expect(addCalls(h)).toHaveLength(0);

    // Valid ISO code clears error, previews country name, and submits uppercase code
    type('Other ISO Country Code', 'de');
    expect(input('Other ISO Country Code').value).toBe('DE');
    expect(within(form()).queryByRole('alert')).toBeNull();
    expect(within(form()).getByText('Germany')).toBeInTheDocument();
    await submit();
    expect(lastPayload(h)).toMatchObject({
      mode: 'create',
      id: 'synthetic_de_bank',
      country_group: 'DE',
      require_vpn_match: true,
    });
  });

  it('only renders Sync <country> buttons for countries with institutions and includes custom ISO countries', () => {
    const conns = makeConnections({
      country_groups: {
        US: { label: 'United States', expected_ip_countries: ['US'] },
        ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
        EU: { label: 'European Union', expected_ip_countries: ['ES', 'DE'] },
        GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
      },
      institutions: [
        makeInstitution({ id: 'syn_us', name: 'Syn US', country_group: 'US' }),
        makeInstitution({ id: 'syn_de', name: 'Syn DE', country_group: 'DE' }),
      ],
    });
    const h = renderTab();
    h.rerenderWith({}, conns);
    expect(screen.getByRole('button', { name: /Sync US \(United States\)/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Sync DE \(Germany\)/i })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Sync ES/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Sync EU/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Sync GLOBAL/i })).not.toBeInTheDocument();
  });

  it('shows empty-state sync guidance when no institutions exist', () => {
    const conns = makeConnections({ institutions: [] });
    const h = renderTab();
    h.rerenderWith({}, conns);
    const syncHeading = screen.getByRole('heading', { name: /VPN-Safe On-Demand Sync/i });
    const syncCard = syncHeading.closest('.fp-card') as HTMLElement;
    expect(within(syncCard).queryByRole('button', { name: /^Sync /i })).not.toBeInTheDocument();
    expect(within(syncCard).getByText(/No institutions configured yet/i)).toBeInTheDocument();
  });

  it('ignores a submit while a save is in flight, and one with a blank slug or name', async () => {
    const { h, saves } = renderWithPendingSaves();
    type('Institution Slug', '   ');
    type('Institution Display Name', 'Synthetic Name');
    await submit();
    type('Institution Slug', 'synthetic_slug');
    type('Institution Display Name', '   ');
    await submit();
    expect(addCalls(h)).toHaveLength(0);

    type('Institution Display Name', 'Synthetic Name');
    await submit();
    await submit();
    expect(addCalls(h)).toHaveLength(1);
    await act(async () => {
      saves[0].resolve({});
    });
  });

  it('shows a failed save, keeps the values, clears the banner on the next submit, and allows a retry', async () => {
    const { h, saves } = renderWithPendingSaves();
    type('Institution Slug', 'synthetic_retry');
    type('Institution Display Name', 'Synthetic Retry');
    await submit();
    await act(async () => {
      saves[0].reject(new Error('Synthetic save failure'));
    });
    expect(screen.getByText('Could not save institution: Synthetic save failure')).toBeInTheDocument();
    expect(input('Institution Slug').value).toBe('synthetic_retry');
    expect(submitButton()).not.toBeDisabled();
    expect(h.onRefresh).not.toHaveBeenCalled();

    await submit();
    expect(addCalls(h)).toHaveLength(2);
    expect(screen.queryByText('Could not save institution: Synthetic save failure')).not.toBeInTheDocument();
    await act(async () => {
      saves[1].resolve({});
    });
    expect(screen.getByText('Institution saved to local ledger.')).toBeInTheDocument();
  });

  it('a save that settles after unmount does not refresh', async () => {
    const { h, saves } = renderWithPendingSaves();
    type('Institution Slug', 'synthetic_unmount');
    type('Institution Display Name', 'Synthetic Unmount');
    await submit();
    h.unmount();
    await act(async () => {
      saves[0].resolve({});
    });
    expect(h.onRefresh).not.toHaveBeenCalled();
  });
});

describe('Edit Institution', () => {
  it('prefills an IBKR Flex institution, locks slug and connector, focuses the name, and sends only changed keys', async () => {
    const h = renderTab();
    await editRow('Synthetic Flex');
    await act(async () => {});
    expect(heading()).toBe('Edit Institution (synthetic_flex)');
    expect(form()).toHaveAccessibleName('Edit Institution');
    expect(input('Institution Slug').value).toBe('synthetic_flex');
    expect(input('Institution Slug')).toHaveAttribute('readonly');
    expect(select('Connector Type').value).toBe('ibkr_flex');
    expect(select('Connector Type')).toBeDisabled();
    expect(input('Institution Display Name').value).toBe('Synthetic Flex');
    expect(input('Institution Display Name')).toHaveFocus();
    expect(input('IBKR Flex Query ID').value).toBe('777');
    expect(input('Optional Portal URL').value).toBe('https://example.test/flex');
    expect(vpnBox().checked).toBe(true);
    expect(submitButton()).toHaveTextContent('Save Changes');

    await submit();
    expect(lastPayload(h)).toEqual({
      mode: 'update',
      id: 'synthetic_flex',
      name: 'Synthetic Flex',
      connector_type: 'ibkr_flex',
      country_group: 'US',
      require_vpn_match: true,
      portal_url: 'https://example.test/flex',
      config: {},
    });
    expect(screen.getByText("Institution 'Synthetic Flex' updated in local ledger.")).toBeInTheDocument();
    expectBlankAddForm();

    await editRow('Synthetic Flex');
    type('IBKR Flex Query ID', ' 778 ');
    type('Institution Display Name', '  Synthetic Flex Renamed  ');
    await submit();
    expect(lastPayload(h)).toMatchObject({ mode: 'update', name: 'Synthetic Flex Renamed', config: { query_id: '778' } });
    expect(screen.getByText("Institution 'Synthetic Flex Renamed' updated in local ledger.")).toBeInTheDocument();
  });

  it('prefills an MCP endpoint and sends it only when changed', async () => {
    const h = renderTab();
    await editRow('Synthetic Schwab MCP');
    expect(input('Optional Custom MCP Endpoint URL').value).toBe('https://example.test/mcp');
    expect(vpnBox().checked).toBe(false);
    await submit();
    expect(lastPayload(h)).toMatchObject({ mode: 'update', require_vpn_match: false, portal_url: null });
    expect(lastPayload(h).config).toEqual({});

    await editRow('Synthetic Schwab MCP');
    type('Optional Custom MCP Endpoint URL', 'https://example.test/mcp2');
    await submit();
    expect(lastPayload(h).config).toEqual({ mcp_url: 'https://example.test/mcp2' });
  });

  it('prefills Enable Banking from its config (legacy app_id, uppercased country) with a blank session', async () => {
    const h = renderTab();
    await editRow('Synthetic EB Bank');
    expect(input('Enable Banking Application ID').value).toBe('legacy-app');
    expect(input('Enable Banking Bank Name').value).toBe('Synthetic Banco');
    expect(input('Enable Banking Bank Country').value).toBe('PT');
    expect(input('Enable Banking Redirect URL').value).toBe('https://example.test/cb');
    expect(input('Enable Banking Session ID').value).toBe('');
    expect(select('Country / VPN Group').value).toBe('ES');
    await submit();
    expect(lastPayload(h)).toMatchObject({ mode: 'update', connector_type: 'enable_banking' });
    expect(lastPayload(h).config).toEqual({});
  });

  it.each([
    { field: 'Enable Banking Application ID', value: ' new-app ', config: { application_id: 'new-app', app_id: null } },
    { field: 'Enable Banking Bank Name', value: 'Synthetic Banco 2', config: { aspsp_name: 'Synthetic Banco 2' } },
    { field: 'Enable Banking Bank Country', value: 'fr', config: { aspsp_country: 'FR' } },
    { field: 'Enable Banking Redirect URL', value: 'https://example.test/cb2', config: { redirect_url: 'https://example.test/cb2' } },
    { field: 'Enable Banking Session ID', value: ' synthetic-session ', config: { session_id: 'synthetic-session' } },
  ])('an Enable Banking edit sends only the changed $field', async ({ field, value, config }) => {
    const h = renderTab();
    await editRow('Synthetic EB Bank');
    type(field, value);
    await submit();
    expect(lastPayload(h).config).toEqual(config);
  });

  it('prefills the Plaid environment case-insensitively and sends it only when changed', async () => {
    const h = renderTab();
    await editRow('Synthetic Plaid Bank');
    expect(select('Plaid Environment').value).toBe('sandbox');
    await submit();
    expect(lastPayload(h).config).toEqual({});

    await editRow('Synthetic Plaid Bank');
    choose('Plaid Environment', 'production');
    await submit();
    expect(lastPayload(h).config).toEqual({ environment: 'production' });
  });

  it('turns VPN matching off for a GLOBAL institution and keeps unlisted connector types and countries selectable', async () => {
    renderTab();
    await editRow('Synthetic Global Portal');
    expect(vpnBox().checked).toBe(false);
    expect(vpnBox()).toBeDisabled();

    await editRow('Synthetic Teller');
    expect(select('Connector Type').value).toBe('teller');
    expect(within(select('Connector Type')).getByRole('option', { name: /^Teller\.io \(Discontinued/ })).toBeInTheDocument();

    await editRow('Synthetic Custom');
    expect(select('Connector Type').value).toBe('synthetic_custom_type');
    expect(within(select('Connector Type')).getByRole('option', { name: 'synthetic_custom_type' })).toBeInTheDocument();

    await editRow('Synthetic JP Bank');
    expect(select('Country / VPN Group').value).toBe('__OTHER__');
    expect(input('Other ISO Country Code').value).toBe('JP');
    expect(within(form()).getByText('Japan')).toBeInTheDocument();
  });

  it('shows Country: <CODE> (Legacy) when editing legacy EU or non-ISO rows and allows saving unchanged country', async () => {
    const legacyConns = makeConnections({
      institutions: [
        makeInstitution({ id: 'legacy_eu_bank', name: 'Legacy EU Bank', connector_type: 'enable_banking', country_group: 'EU' }),
        makeInstitution({ id: 'legacy_uk_bank', name: 'Legacy UK Bank', connector_type: 'manual', country_group: 'UK' }),
        makeInstitution({ id: 'legacy_latam_bank', name: 'Legacy LATAM Bank', connector_type: 'manual', country_group: 'LATAM' }),
      ],
    });
    const h = renderTab();
    h.rerenderWith({}, legacyConns);
    // Add mode must NOT expose EU, UK, or LATAM
    expect(within(select('Country / VPN Group')).queryByRole('option', { name: /EU/i })).toBeNull();
    expect(within(select('Country / VPN Group')).queryByRole('option', { name: /UK/i })).toBeNull();
    expect(within(select('Country / VPN Group')).queryByRole('option', { name: /LATAM/i })).toBeNull();

    // Edit mode preserves legacy EU
    await editRow('Legacy EU Bank');
    expect(select('Country / VPN Group').value).toBe('EU');
    expect(within(select('Country / VPN Group')).getByRole('option', { name: 'Country: EU (Legacy)' })).toBeInTheDocument();

    // Edit mode preserves legacy non-ISO rows (UK, LATAM) and allows saving an unrelated rename
    await editRow('Legacy UK Bank');
    expect(select('Country / VPN Group').value).toBe('UK');
    expect(within(select('Country / VPN Group')).getByRole('option', { name: 'Country: UK (Legacy)' })).toBeInTheDocument();
    type('Institution Display Name', 'Legacy UK Bank Renamed');
    await submit();
    expect(lastPayload(h)).toMatchObject({
      mode: 'update',
      id: 'legacy_uk_bank',
      name: 'Legacy UK Bank Renamed',
      country_group: 'UK',
    });

    await editRow('Legacy LATAM Bank');
    expect(select('Country / VPN Group').value).toBe('LATAM');
    expect(within(select('Country / VPN Group')).getByRole('option', { name: 'Country: LATAM (Legacy)' })).toBeInTheDocument();
    type('Institution Display Name', 'Legacy LATAM Bank Renamed');
    await submit();
    expect(lastPayload(h)).toMatchObject({
      mode: 'update',
      id: 'legacy_latam_bank',
      name: 'Legacy LATAM Bank Renamed',
      country_group: 'LATAM',
    });
  });

  it('starting another edit clears a typed session ID', async () => {
    renderTab();
    await editRow('Synthetic EB Bank');
    type('Enable Banking Session ID', 'synthetic-session');
    await editRow('Synthetic EB Bank');
    expect(input('Enable Banking Session ID').value).toBe('');
  });

  it('Cancel Edit restores a blank Add form, and the next save is a create', async () => {
    const h = renderTab();
    await editRow('Synthetic Schwab MCP');
    type('Optional Portal URL', 'https://example.test/typed');
    cancelEdit();
    expect(input('IBKR Flex Query ID').value).toBe('');
    expect(vpnBox().checked).toBe(true);

    await editRow('Synthetic Flex');
    cancelEdit();
    expectBlankAddForm();

    await editRow('Synthetic EB Bank');
    cancelEdit();
    choose('Connector Type', 'enable_banking');
    for (const label of EB_FIELDS) expect(input(label).value).toBe('');

    await editRow('Synthetic Plaid Bank');
    cancelEdit();
    choose('Connector Type', 'plaid');
    expect(select('Plaid Environment').value).toBe('production');

    choose('Connector Type', 'ibkr_flex');
    type('Institution Slug', 'synthetic_after_cancel');
    type('Institution Display Name', 'Synthetic After Cancel');
    await submit();
    expect(lastPayload(h)).toMatchObject({ mode: 'create', id: 'synthetic_after_cancel' });
  });

  it('a save that settles after another edit started keeps that edit open', async () => {
    const { h, saves } = renderWithPendingSaves();
    await editRow('Synthetic Flex');
    await submit();
    await editRow('Synthetic Schwab MCP');
    await act(async () => {
      saves[0].resolve({});
    });
    expect(heading()).toBe('Edit Institution (synthetic_schwab_mcp)');
    expect(screen.getByText("Institution 'Synthetic Flex' updated in local ledger.")).toBeInTheDocument();
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('a save that settles after Cancel Edit keeps the newly typed Add values', async () => {
    const { saves } = renderWithPendingSaves();
    await editRow('Synthetic Flex');
    await submit();
    cancelEdit();
    type('Institution Slug', 'synthetic_typed_mid_save');
    await act(async () => {
      saves[0].resolve({});
    });
    expect(input('Institution Slug').value).toBe('synthetic_typed_mid_save');
  });
});

describe('Next Steps to Link guide inside the form', () => {
  const guide = (): HTMLElement => within(form()).getByRole('region', { name: /Next Steps to Link/ });
  const portalButton = (): HTMLElement => within(guide()).getByRole('button', { name: /Open IBKR Client Portal/ });
  const guideAlert = (): HTMLElement | null => within(guide()).queryByRole('alert');

  function pendingOpenLink() {
    const opens: Array<ReturnType<typeof deferred<void>>> = [];
    const openLink = vi.fn(() => {
      const d = deferred<void>();
      opens.push(d);
      return d.promise;
    });
    return { opens, openLink };
  }

  it('drops a setup-link failure that settles after a newer attempt', async () => {
    const { opens, openLink } = pendingOpenLink();
    renderTab(defaultHandler, { openLink });
    fireEvent.click(portalButton());
    fireEvent.click(portalButton());
    await act(async () => {
      opens[1].resolve();
    });
    await act(async () => {
      opens[0].reject(new Error('Synthetic stale link failure'));
    });
    expect(guideAlert()).toBeNull();
  });

  it('drops a setup-link failure that settles after Cancel Edit', async () => {
    const { opens, openLink } = pendingOpenLink();
    renderTab(defaultHandler, { openLink });
    await editRow('Synthetic Flex');
    fireEvent.click(portalButton());
    cancelEdit();
    await act(async () => {
      opens[0].reject(new Error('Synthetic late link failure'));
    });
    expect(guideAlert()).toBeNull();
  });

  it('drops an in-flight setup-link failure that settles after a data_mode switch', async () => {
    const { opens, openLink } = pendingOpenLink();
    const h = renderTab(defaultHandler, { openLink });
    fireEvent.click(portalButton());
    h.rerenderWith({}, { data_mode: 'demo' });
    await act(async () => {
      opens[0].reject(new Error('Synthetic cross-mode link failure'));
    });
    expect(guideAlert()).toBeNull();
  });

  it('hides a setup-link error once the host can no longer open links', async () => {
    const openLink = vi.fn(async () => {
      throw new Error('Synthetic host refusal');
    });
    const h = renderTab(defaultHandler, { openLink });
    await act(async () => {
      fireEvent.click(portalButton());
    });
    expect(guideAlert()).toHaveTextContent('Could not open link: Synthetic host refusal');
    h.rerenderWith({ openLink, canOpenLinks: false });
    expect(guideAlert()).toBeNull();
  });

  it('passes the shared Plaid readiness and standalone Drive OAuth state to the guide', async () => {
    const h = renderTab();
    h.rerenderWith({}, {
      shared_plaid: {
        has_client_id: true,
        has_secret: true,
        client_id_valid: true,
        secret_valid: true,
        production_ready: true,
        ready: true,
      },
      gdrive_standalone_oauth_configured: true,
    } as Partial<ConnectionsPayload>);
    choose('Connector Type', 'plaid');
    expect(within(guide()).getByRole('button', { name: /field client_id \(already set\)$/ })).toBeInTheDocument();
    await editRow('Synthetic Drive Folder');
    expect(within(guide()).getByRole('button', { name: /field token_json \(already set\)$/ })).toBeInTheDocument();
  });
});

describe('Parent boundaries that touch the institution form', () => {
  it('row Edit closes an open delete confirmation and clears the tab banner', async () => {
    renderTab();
    await showTabBanner();
    fireEvent.click(screen.getByRole('button', { name: 'Delete Synthetic Plaid Bank' }));
    expect(screen.getByRole('region', { name: 'Confirm Institution Deletion' })).toBeInTheDocument();
    await editRow('Synthetic Flex');
    expect(screen.queryByRole('region', { name: 'Confirm Institution Deletion' })).not.toBeInTheDocument();
    expect(screen.queryByText('Could not link Drive folder: Folder not shared')).not.toBeInTheDocument();
  });

  it('the checklist Edit Connection action opens that institution for editing', async () => {
    renderTab();
    fireEvent.click(screen.getByRole('button', { name: /Show Current Machine Keys/ }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Edit Connection' }));
    });
    expect(heading()).toBe('Edit Institution (synthetic_flex)');
    expect(input('IBKR Flex Query ID').value).toBe('777');
  });

  it('deleting the edited institution resets the form; deleting another keeps the edit (including in-flight delete races)', async () => {
    const deletes: Array<ReturnType<typeof deferred<Record<string, unknown>>>> = [];
    renderTab(async (name, args) => {
      if (name === 'app_delete_institution') {
        const d = deferred<Record<string, unknown>>();
        deletes.push(d);
        return d.promise;
      }
      return defaultHandler(name, args);
    });
    const startDelete = (name: string) => {
      fireEvent.click(screen.getByRole('button', { name: `Delete ${name}` }));
      const region = screen.getByRole('region', { name: 'Confirm Institution Deletion' });
      fireEvent.click(within(region).getByRole('button', { name: 'Confirm Delete' }));
    };

    // Deleting a non-edited institution keeps the current edit open
    await editRow('Synthetic Flex');
    startDelete('Synthetic Plaid Bank');
    await act(async () => {
      deletes[0].resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(heading()).toBe('Edit Institution (synthetic_flex)');

    // In-flight delete started while not editing Synthetic Flex, then user edits Synthetic Flex mid-delete -> resets on settle
    cancelEdit();
    startDelete('Synthetic Flex');
    await editRow('Synthetic Flex');
    expect(heading()).toBe('Edit Institution (synthetic_flex)');
    await act(async () => {
      deletes[1].resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expectBlankAddForm();

    // In-flight delete of Synthetic Flex while editing it, then user switches edit to Synthetic Schwab MCP mid-delete -> keeps Schwab edit
    await editRow('Synthetic Flex');
    startDelete('Synthetic Flex');
    await editRow('Synthetic Schwab MCP');
    await act(async () => {
      deletes[2].resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(heading()).toBe('Edit Institution (synthetic_schwab_mcp)');
  });

  it('resets form state, remasks session ID, unlocks submit, and drops late in-flight saves across live <-> demo switches', async () => {
    const { h, saves } = renderWithPendingSaves();
    await editRow('Synthetic EB Bank');
    type('Enable Banking Session ID', 'synthetic-live-secret');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');

    // Start a save in live mode, then switch to demo mode before it resolves
    await submit();
    expect(submitButton()).toBeDisabled();
    h.rerenderWith({}, { data_mode: 'demo' });

    // Form is fully reset, secret remasked, and submit unlocked in demo mode
    expectBlankAddForm();
    expect(submitButton()).not.toBeDisabled();
    choose('Connector Type', 'enable_banking');
    expect(input('Enable Banking Session ID').value).toBe('');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');

    // Late resolution of the live-mode save does not bleed feedback, reset demo typing, or call onRefresh
    type('Institution Slug', 'synthetic_demo_draft');
    await act(async () => {
      saves[0].resolve({});
    });
    expect(input('Institution Slug').value).toBe('synthetic_demo_draft');
    expect(screen.queryByText(/updated in local ledger/i)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();

    // Late rejection of a demo-mode save after switching back to live mode is also dropped
    type('Institution Display Name', 'Synthetic Demo Draft');
    await submit();
    h.rerenderWith({}, { data_mode: 'live' });
    expectBlankAddForm();
    expect(submitButton()).not.toBeDisabled();
    await act(async () => {
      saves[1].reject(new Error('Synthetic cross-mode failure'));
    });
    expect(screen.queryByText(/Synthetic cross-mode failure/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();

    // ABA round-trip (live -> demo -> live) before pre-switch saves settle drops both resolve and reject
    await editRow('Synthetic EB Bank');
    await submit();
    h.rerenderWith({}, { data_mode: 'demo' });
    h.rerenderWith({}, { data_mode: 'live' });
    choose('Connector Type', 'enable_banking');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    await act(async () => {
      saves[2].resolve({});
    });
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    expect(screen.queryByText(/updated in local ledger/i)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();

    type('Institution Slug', 'synthetic_aba_err');
    type('Institution Display Name', 'Synthetic ABA Err');
    await submit();
    h.rerenderWith({}, { data_mode: 'demo' });
    h.rerenderWith({}, { data_mode: 'live' });
    await act(async () => {
      saves[3].reject(new Error('Synthetic ABA rejection'));
    });
    expect(screen.queryByText(/Synthetic ABA rejection/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('stale pre-switch saves and pre-switch onRefresh settlements do not unlock a newer post-switch save', async () => {
    const { h, saves } = renderWithPendingSaves();
    const refreshes: Array<ReturnType<typeof deferred<void>>> = [];
    h.onRefresh.mockImplementation(() => {
      const d = deferred<void>();
      refreshes.push(d);
      return d.promise;
    });

    // 1. Live save stays pending -> switch to demo -> start new demo save -> settle stale live save (resolve)
    await editRow('Synthetic Flex');
    await submit();
    h.rerenderWith({}, { data_mode: 'demo' });
    type('Institution Slug', 'synthetic_demo_locked');
    type('Institution Display Name', 'Synthetic Demo Locked');
    await submit();
    expect(submitButton()).toBeDisabled();
    const callsAfterDemoSubmit = addCalls(h).length;

    await act(async () => {
      saves[0].resolve({});
    });
    expect(submitButton()).toBeDisabled();
    await submit();
    expect(addCalls(h)).toHaveLength(callsAfterDemoSubmit);

    // 2. Now resolve demo save so its onRefresh (refreshes[0]) is pending -> switch to live -> start live save -> resolve stale refreshes[0]
    await act(async () => {
      saves[1].resolve({});
    });
    expect(refreshes).toHaveLength(1);
    expect(submitButton()).toBeDisabled();

    h.rerenderWith({}, { data_mode: 'live' });
    expect(submitButton()).not.toBeDisabled();
    type('Institution Slug', 'synthetic_live_after_refresh');
    type('Institution Display Name', 'Synthetic Live After Refresh');
    await submit();
    expect(submitButton()).toBeDisabled();
    const callsAfterLiveSubmit = addCalls(h).length;

    await act(async () => {
      refreshes[0].resolve();
    });
    expect(submitButton()).toBeDisabled();
    await submit();
    expect(addCalls(h)).toHaveLength(callsAfterLiveSubmit);

    // 3. Stale rejection from another pre-switch save also must not unlock a newer post-switch save
    h.rerenderWith({}, { data_mode: 'demo' });
    type('Institution Slug', 'synthetic_demo_after_reject');
    type('Institution Display Name', 'Synthetic Demo After Reject');
    await submit();
    expect(submitButton()).toBeDisabled();
    const callsBeforeStaleReject = addCalls(h).length;

    await act(async () => {
      saves[2].reject(new Error('Synthetic stale rejection'));
    });
    expect(submitButton()).toBeDisabled();
    await submit();
    expect(addCalls(h)).toHaveLength(callsBeforeStaleReject);

    await act(async () => {
      saves[3].resolve({});
    });
    await act(async () => {
      refreshes[1].resolve();
    });
    expect(submitButton()).not.toBeDisabled();
  });

  it('locks InstitutionForm during mode switches, disables mode buttons while saving, remasks immediately, and resets demo-to-demo on dataModeResetSeq', async () => {
    const { h, saves } = renderWithPendingSaves();
    const pendingDemo = deferred<void>();
    h.onLoadDemo.mockImplementationOnce(() => pendingDemo.promise);

    choose('Connector Type', 'enable_banking');
    type('Institution Slug', 'synthetic_eb_switch');
    type('Institution Display Name', 'Synthetic EB Switch');
    type('Enable Banking Session ID', 'synthetic-live-session');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');

    // Clicking Load Isolated Demo Data immediately remasks and locks submit & Show toggle while pending
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    expect(input('Enable Banking Session ID')).toHaveAttribute('readonly');
    expect(submitButton()).toBeDisabled();
    expect(within(form()).getByRole('button', { name: 'Show session ID' })).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    await submit();
    expect(addCalls(h)).toHaveLength(0);

    await act(async () => {
      pendingDemo.reject(new Error('Synthetic demo switch failure'));
    });
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    expect(submitButton()).not.toBeDisabled();

    // While an institution save is in flight, both Demo and Live switch buttons are disabled
    h.rerenderWith({}, { data_mode: 'demo' }, { dataMode: 'demo', dataModeResetSeq: 1 });
    await editRow('Synthetic EB Bank');
    await submit();
    expect(screen.getByRole('button', { name: /Load Isolated Demo Data/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Switch to Live Ledger/i })).toBeDisabled();
    await act(async () => {
      saves[0].resolve({});
    });

    // In demo mode: a non-throwing failed reload (no dataModeResetSeq increment) remasks session_id while keeping edits
    await editRow('Synthetic EB Bank');
    type('Enable Banking Session ID', 'synthetic-demo-session');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    });
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
    expect(heading()).toBe('Edit Institution (synthetic_eb)');
    expect(input('Enable Banking Session ID').value).toBe('synthetic-demo-session');

    // In demo mode: Switch to Live immediately remasks even if the switch fails
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    h.onSwitchToLive.mockRejectedValueOnce(new Error('Synthetic live switch failure'));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    });
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');

    // Authoritative dataModeResetSeq bump (demo -> demo reload success or Retry) resets the form and clears session_id
    h.rerenderWith({}, { data_mode: 'demo' }, { dataMode: 'demo', dataModeResetSeq: 2 });
    expectBlankAddForm();
    choose('Connector Type', 'enable_banking');
    expect(input('Enable Banking Session ID').value).toBe('');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
  });

  it.each(['full', 'connections_only'] as const)('a %s backup restore leaves edit mode (even mid-save), clears session_id, and keeps non-secret typed values', async (mode) => {
    const { h, saves } = renderWithPendingSaves();
    await editRow('Synthetic EB Bank');
    type('Enable Banking Session ID', 'synthetic-pre-restore-secret');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    await submit();
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    await screen.findByLabelText('Backup Inspection Preview');
    if (mode === 'full') {
      fireEvent.click(screen.getByRole('button', { name: /Restore Full Backup/i }));
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Confirm & Restore Database/i }));
      });
    } else {
      fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'connections_only' } });
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: /Import Connections & Config/i }));
      });
    }
    await waitFor(() => expect(h.callServerTool.mock.calls.filter(([n]) => n === 'app_import_backup')).toHaveLength(1));
    await waitFor(() => expect(heading()).toBe('Add Institution'));
    expect(input('Institution Slug').value).toBe('synthetic_eb');
    expect(input('Institution Slug')).not.toHaveAttribute('readonly');
    expect(input('Enable Banking Application ID').value).toBe('legacy-app');
    expect(input('Enable Banking Session ID').value).toBe('');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');

    // Settling the pre-restore save must not wipe the preserved non-secret values
    await act(async () => {
      saves[0].resolve({});
    });
    expect(input('Institution Slug').value).toBe('synthetic_eb');
    expect(input('Enable Banking Application ID').value).toBe('legacy-app');
    expect(input('Enable Banking Session ID').value).toBe('');

    await submit();
    await act(async () => {
      saves[1].resolve({});
    });
    expect(lastPayload(h)).toMatchObject({ mode: 'create', id: 'synthetic_eb', config: { application_id: 'legacy-app' } });
    expect((lastPayload(h).config as Record<string, unknown>).session_id).toBeUndefined();
  });

  it('a credentials_only backup restore keeps edit mode intact and remasks session_id', async () => {
    const h = renderTab(async (name, args) => {
      if (name === 'app_inspect_backup') {
        return {
          ...(INSPECTION as unknown as Record<string, unknown>),
          has_encrypted_credentials: true,
          encrypted_credentials_count: 1,
          encrypted_credential_keys: ['synthetic_flex:token'],
        };
      }
      return defaultHandler(name, args);
    });
    await editRow('Synthetic EB Bank');
    fireEvent.click(within(form()).getByRole('button', { name: 'Show session ID' }));
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'text');
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    await screen.findByLabelText('Backup Inspection Preview');
    fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'credentials_only' } });
    fireEvent.change(screen.getByLabelText('Backup Decryption Passphrase'), {
      target: { value: 'synthetic-passphrase-1234' },
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Unlock Encrypted Keys/i }));
    });
    await waitFor(() => expect(h.callServerTool.mock.calls.filter(([n]) => n === 'app_import_backup')).toHaveLength(1));
    expect(heading()).toBe('Edit Institution (synthetic_eb)');
    expect(input('Institution Slug')).toHaveAttribute('readonly');
    expect(input('Enable Banking Session ID')).toHaveAttribute('type', 'password');
  });

  it('a backup restore while editing a legacy EU row resets Country to US so the next create submit matches the UI', async () => {
    const h = renderTab();
    const legacyConns = makeConnections({
      backups: [BACKUP_FILE],
      institutions: [
        makeInstitution({ id: 'legacy_eu_bank', name: 'Legacy EU Bank', connector_type: 'enable_banking', country_group: 'EU' }),
      ],
    });
    h.rerenderWith({}, legacyConns);
    await editRow('Legacy EU Bank');
    expect(select('Country / VPN Group').value).toBe('EU');

    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    await screen.findByLabelText('Backup Inspection Preview');
    fireEvent.change(screen.getByLabelText('Import Mode'), { target: { value: 'connections_only' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Import Connections & Config/i }));
    });
    await waitFor(() => expect(heading()).toBe('Add Institution'));

    // Legacy EU option is gone and controlled select + next submit both use US (never stale EU)
    expect(within(select('Country / VPN Group')).queryByRole('option', { name: /EU/i })).toBeNull();
    expect(select('Country / VPN Group').value).toBe('US');
    await submit();
    expect(lastPayload(h)).toMatchObject({
      mode: 'create',
      id: 'legacy_eu_bank',
      country_group: 'US',
    });
  });
});
