import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App, EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import { ConnectionsPayload, HostBridge } from '../types';

function makePlaidConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  return {
    data_mode: 'live',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
    },
    institutions: [
      {
        id: 'chase_us',
        name: 'Chase US',
        connector_type: 'plaid',
        country_group: 'US',
        require_vpn_match: true,
        enabled: true,
        sync_cadence_hours: 24,
        last_synced_at: null,
        last_sync_status: null,
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: null,
        config: { environment: 'production' },
        accounts_count: 0,
        is_fresh_24h: false,
        has_credentials: false,
      },
      {
        id: 'legacy_teller',
        name: 'Old Teller Bank',
        connector_type: 'teller',
        country_group: 'US',
        require_vpn_match: true,
        enabled: false,
        sync_cadence_hours: 24,
        last_synced_at: '2026-06-15T10:00:00Z',
        last_sync_status: 'error',
        last_sync_error: 'API discontinued',
        consent_expires_at: null,
        portal_url: null,
        config: {},
        accounts_count: 1,
        is_fresh_24h: false,
        has_credentials: true,
      },
    ],
    institutions_by_country: {},
    shared_enable_banking: { has_private_key: true, has_app_id: true, ready: true },
    shared_plaid: { has_client_id: true, has_secret: true, has_sandbox_secret: false, ready: true },
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

describe('Plaid Hosted Link UI & Legacy Teller Deprecation', () => {
  it('completes inline Plaid Hosted Link flow, surfaces shared key badge, and labels legacy Teller as Discontinued', async () => {
    let linked = false;
    const openLink = vi.fn(async () => undefined);
    const callServerTool = vi.fn(async (name: string, args?: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state') {
        const base = makePlaidConnections();
        base.institutions[0].has_credentials = linked;
        return {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: base,
        };
      }
      if (name === 'app_plaid_start_link') {
        return {
          institution_id: args?.institution_id ?? 'chase_us',
          hosted_link_url: 'https://hosted.plaid.com/link/test-hosted-01',
          environment: args?.environment ?? 'production',
          update_mode: Boolean(args?.update_mode),
          expiration: '2026-12-03T23:00:00Z',
          optional_products_skipped: false,
        };
      }
      if (name === 'app_plaid_complete_link') {
        linked = true;
        return {
          status: 'linked',
          institution_id: args?.institution_id ?? 'chase_us',
          update_mode: false,
          plaid_institution_name: 'Chase',
          accounts_linked: 2,
          has_credentials: true,
        };
      }
      return {};
    });

    const bridge: HostBridge = {
      canMessage: true,
      canUpdateContext: true,
      canOpenLinks: true,
      callServerTool,
      sendMessage: vi.fn(async () => undefined),
      updateModelContext: vi.fn(async () => undefined),
      openLink,
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: makePlaidConnections(),
        }}
      />,
    );

    // Header badge reflects shared_plaid readiness
    expect(screen.getByText(/Shared Plaid Key: Ready/i)).toBeInTheDocument();

    // Legacy Teller row is clearly flagged as Discontinued
    const tellerRow = screen.getByText('Old Teller Bank').closest('tr');
    expect(tellerRow).not.toBeNull();
    expect(within(tellerRow!).getByText('Discontinued')).toBeInTheDocument();

    // Clicking Edit on legacy Teller shows the discontinued warning guide and descriptive label
    fireEvent.click(screen.getByRole('button', { name: /Edit Old Teller Bank/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    expect(editForm).toHaveTextContent(/Teller\.io \(Discontinued — API Shut Down July 2026\)/i);
    expect(editForm).toHaveTextContent(/Switch to Plaid/i);
    fireEvent.click(within(editForm).getByRole('button', { name: /Cancel Edit/i }));

    // Open inline Plaid Hosted Link panel for Chase US
    fireEvent.click(screen.getByRole('button', { name: /Connect Plaid Link for Chase US/i }));
    const plaidPanel = screen.getByRole('region', { name: /Plaid Hosted Link Authorization/i });
    expect(plaidPanel).toBeInTheDocument();

    // Step 1: Generate Hosted Link
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /1\. Generate Plaid Link/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_plaid_start_link', {
        institution_id: 'chase_us',
        environment: 'production',
        update_mode: false,
      });
    });

    const hostedUrlInput = within(plaidPanel).getByLabelText(/Plaid Hosted Link URL/i) as HTMLInputElement;
    expect(hostedUrlInput.value).toBe('https://hosted.plaid.com/link/test-hosted-01');

    // Open Hosted Link via host bridge
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /Open Plaid Link/i }));
    expect(openLink).toHaveBeenCalledWith('https://hosted.plaid.com/link/test-hosted-01');

    // Step 2: Complete Link (zero redirect URL copy-paste required)
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /2\. Complete Link/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_plaid_complete_link', {
        institution_id: 'chase_us',
        public_token: null,
      });
    });

    await waitFor(() => {
      expect(screen.queryByRole('region', { name: /Plaid Hosted Link Authorization/i })).not.toBeInTheDocument();
    });
    expect(screen.getByText(/Linked 'Chase US' \(Chase\) via Plaid \(2 account\(s\)\)/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Repair or re-link Plaid Link for Chase US/i })).toBeInTheDocument();
  });

  it('defaults already-linked Plaid institutions to Update Mode, handles retryable errors, and supports manual public_token', async () => {
    const baseConnections = makePlaidConnections();
    baseConnections.institutions[0].has_credentials = true;
    baseConnections.institutions[0].last_sync_status = 'needs_consent';

    let failOnce = true;
    const openLink = vi.fn(async () => {
      throw new Error('Popup blocked');
    });
    const callServerTool = vi.fn(async (name: string, args?: Record<string, unknown>) => {
      if (name === 'app_get_dashboard_state') {
        return {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: baseConnections,
        };
      }
      if (name === 'app_plaid_start_link') {
        return {
          institution_id: 'chase_us',
          hosted_link_url: 'https://hosted.plaid.com/link/upd-01',
          environment: args?.environment ?? 'production',
          update_mode: Boolean(args?.update_mode),
          expiration: '2026-12-03T23:00:00Z',
          optional_products_skipped: false,
        };
      }
      if (name === 'app_plaid_complete_link') {
        if (failOnce) {
          failOnce = false;
          throw new Error('Plaid Link has not finished yet.');
        }
        return {
          status: args?.public_token ? 'linked' : 'updated',
          institution_id: 'chase_us',
          update_mode: !args?.public_token,
          plaid_institution_name: 'Chase',
          accounts_linked: 0,
          has_credentials: true,
        };
      }
      return {};
    });

    const bridge: HostBridge = {
      canMessage: true,
      canUpdateContext: true,
      canOpenLinks: true,
      callServerTool,
      sendMessage: vi.fn(async () => undefined),
      updateModelContext: vi.fn(async () => undefined),
      openLink,
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: baseConnections,
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Repair or re-link Plaid Link for Chase US/i }));
    const plaidPanel = screen.getByRole('region', { name: /Plaid Hosted Link Authorization/i });

    // Update Mode checkbox is checked by default for already-linked Plaid rows
    const updateCheckbox = within(plaidPanel).getByRole('checkbox', {
      name: /Repair Login \(Update Mode/i,
    }) as HTMLInputElement;
    expect(updateCheckbox.checked).toBe(true);

    // Switching Plaid Link Environment away from 'production' auto-unchecks Update Mode
    const linkEnvSelect = within(plaidPanel).getByLabelText(/Plaid Link Environment/i) as HTMLSelectElement;
    fireEvent.change(linkEnvSelect, { target: { value: 'sandbox' } });
    expect(updateCheckbox.checked).toBe(false);
    // Re-checking Update Mode restores 'production'
    fireEvent.click(updateCheckbox);
    expect(updateCheckbox.checked).toBe(true);
    expect(linkEnvSelect.value).toBe('production');

    // Empty Step 2 submit without generating a link shows inline validation error
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /2\. Complete Link/i }));
    expect(within(plaidPanel).getByRole('alert')).toHaveTextContent(/Generate a Plaid Hosted Link in Step 1 first/i);

    // Generate Repair Link
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /1\. Generate Repair Link/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_plaid_start_link', {
        institution_id: 'chase_us',
        environment: 'production',
        update_mode: true,
      });
    });

    // Manual public_token input is disabled in Update Mode and Step 2 copy matches "2. Complete Repair"
    expect(within(plaidPanel).getByLabelText(/Optional Manual Plaid Public Token/i)).toBeDisabled();
    expect(plaidPanel).toHaveTextContent(/click 2\. Complete Repair/i);

    // openLink failure surfaces inline inside the Plaid panel
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /Open Plaid Link/i }));
    await waitFor(() => {
      expect(within(plaidPanel).getByRole('alert')).toHaveTextContent(/Popup blocked/i);
    });

    // First complete attempt fails retryably; second succeeds in Update Mode
    fireEvent.click(within(plaidPanel).getByRole('button', { name: /2\. Complete Repair/i }));
    await waitFor(() => {
      expect(within(plaidPanel).getByRole('alert')).toHaveTextContent(/not finished yet/i);
    });

    fireEvent.click(within(plaidPanel).getByRole('button', { name: /2\. Complete Repair/i }));
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: /Plaid Hosted Link Authorization/i })).not.toBeInTheDocument();
    });
    expect(screen.getByText(/Repaired Plaid login for 'Chase US' in Update Mode/i)).toBeInTheDocument();

    // Re-open panel and submit an explicit manual public_token directly
    const triggerBtn = screen.getByRole('button', { name: /Repair or re-link Plaid Link for Chase US/i });
    fireEvent.click(triggerBtn);
    const panelAgain = screen.getByRole('region', { name: /Plaid Hosted Link Authorization/i });
    fireEvent.change(within(panelAgain).getByLabelText(/Optional Manual Plaid Public Token/i), {
      target: { value: 'public-production-manual-token-01' },
    });
    fireEvent.click(within(panelAgain).getByRole('button', { name: /2\. Complete Link/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_plaid_complete_link', {
        institution_id: 'chase_us',
        public_token: 'public-production-manual-token-01',
      });
    });
  });

  it('closes cleanly restoring focus, shows Sandbox Only shared badge, and supports custom CA country group & Edit environment', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_get_dashboard_state') {
        return {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makePlaidConnections({
            country_groups: {
              GLOBAL: { label: 'Global', expected_ip_countries: [] },
              US: { label: 'United States', expected_ip_countries: ['US'] },
              CA: { label: 'Canada', expected_ip_countries: ['CA'] },
            },
            shared_plaid: {
              has_client_id: true,
              has_secret: false,
              has_sandbox_secret: true,
              client_id_valid: true,
              secret_valid: false,
              sandbox_secret_valid: true,
              production_ready: false,
              sandbox_ready: true,
              ready: false,
            },
          }),
        };
      }
      return { status: 'saved', institution_id: 'chase_us' };
    });

    const bridge: HostBridge = {
      canMessage: true,
      canUpdateContext: true,
      canOpenLinks: true,
      callServerTool,
      sendMessage: vi.fn(async () => undefined),
      updateModelContext: vi.fn(async () => undefined),
      openLink: vi.fn(async () => undefined),
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: makePlaidConnections({
            country_groups: {
              GLOBAL: { label: 'Global', expected_ip_countries: [] },
              US: { label: 'United States', expected_ip_countries: ['US'] },
              CA: { label: 'Canada', expected_ip_countries: ['CA'] },
            },
            shared_plaid: {
              has_client_id: true,
              has_secret: false,
              has_sandbox_secret: true,
              client_id_valid: true,
              secret_valid: false,
              sandbox_secret_valid: true,
              production_ready: false,
              sandbox_ready: true,
              ready: false,
            },
          }),
        }}
      />,
    );

    // Sandbox-only shared keys display Sandbox Only (not Ready)
    expect(screen.getByText(/Shared Plaid Key: Sandbox Only/i)).toBeInTheDocument();

    // Open & Close Plaid panel restores focus to the trigger button
    const connectTrigger = screen.getByRole('button', { name: /Connect Plaid Link for Chase US/i });
    fireEvent.click(connectTrigger);
    const panel = screen.getByRole('region', { name: /Plaid Hosted Link Authorization/i });
    fireEvent.click(within(panel).getByRole('button', { name: /Close Plaid Link panel/i }));
    await waitFor(() => {
      expect(document.activeElement).toBe(connectTrigger);
    });

    // Custom CA group is selectable in Add Institution, and Edit Plaid transmits changed environment
    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    const countrySelect = within(addForm).getByLabelText(/Country \/ VPN Group/i);
    expect(within(countrySelect).getByRole('option', { name: /Country: CA/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Edit Chase US/i }));
    const editForm = screen.getByRole('form', { name: /Edit Institution/i });
    fireEvent.change(within(editForm).getByLabelText(/^Plaid Environment$/i), { target: { value: 'sandbox' } });
    fireEvent.click(within(editForm).getByRole('button', { name: /Save Changes/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'update',
          id: 'chase_us',
          config: { environment: 'sandbox' },
        }),
      });
    });
  });

  it('saves Plaid environment from Add Institution and pre-fills shared plaid keyring shortcuts', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_get_dashboard_state') {
        return {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makePlaidConnections({
            shared_plaid: { has_client_id: false, has_secret: false, ready: false },
          }),
        };
      }
      return { status: 'saved', institution_id: 'amex_us' };
    });

    const bridge: HostBridge = {
      canMessage: true,
      canUpdateContext: true,
      canOpenLinks: true,
      callServerTool,
      sendMessage: vi.fn(async () => undefined),
      updateModelContext: vi.fn(async () => undefined),
      openLink: vi.fn(async () => undefined),
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: makePlaidConnections({
            shared_plaid: { has_client_id: false, has_secret: false, ready: false },
          }),
        }}
      />,
    );

    expect(screen.getByText(/Shared Plaid Key: Not Set/i)).toBeInTheDocument();

    const addForm = screen.getByRole('form', { name: /Add Institution/i });
    fireEvent.change(within(addForm).getByLabelText(/Institution Slug/i), { target: { value: 'amex_us' } });
    fireEvent.change(within(addForm).getByLabelText(/Institution Display Name/i), { target: { value: 'Amex US' } });
    fireEvent.change(within(addForm).getByLabelText(/Connector Type/i), { target: { value: 'plaid' } });
    fireEvent.change(within(addForm).getByLabelText(/^Plaid Environment$/i), { target: { value: 'sandbox' } });

    // Pre-fill shared plaid:secret shortcut populates OS Keyring form with slug 'plaid' and field 'secret'
    fireEvent.click(
      within(addForm).getByRole('button', { name: /Pre-fill OS Keyring for plaid field secret/i }),
    );
    const credForm = screen.getByRole('form', { name: /Store Credential in OS Keyring/i });
    expect((within(credForm).getByLabelText(/Credential Institution Slug/i) as HTMLInputElement).value).toBe('plaid');
    expect((within(credForm).getByLabelText(/Credential Field Name/i) as HTMLSelectElement).value).toBe('secret');

    // Submit Add Institution with Plaid environment='sandbox'
    fireEvent.click(within(addForm).getByRole('button', { name: /^Save$/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_add_institution', {
        payload: expect.objectContaining({
          mode: 'create',
          id: 'amex_us',
          name: 'Amex US',
          connector_type: 'plaid',
          country_group: 'US',
          config: { environment: 'sandbox' },
        }),
      });
    });
  });
});
