import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App, EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import { ConnectionsPayload, HostBridge } from '../types';

function makeConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  return {
    data_mode: 'live',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
      GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
    },
    institutions: [
      {
        id: 'robinhood_us',
        name: 'Robinhood US',
        connector_type: 'robinhood_mcp',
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
        has_session_id: false,
        is_fresh_24h: false,
        has_credentials: false,
      },
      {
        id: 'openbank_es',
        name: 'Openbank Spain',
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
        config: { aspsp_name: 'Openbank', aspsp_country: 'ES' },
        accounts_count: 0,
        has_session_id: false,
        is_fresh_24h: false,
        has_credentials: false,
      },
    ],
    institutions_by_country: {},
    shared_enable_banking: { has_private_key: true, has_app_id: true, ready: true },
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

function makeBridge(
  toolImpl?: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>,
  openLinkImpl?: (url: string) => Promise<void>,
): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async (name, args) => {
      if (toolImpl) return toolImpl(name, args);
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makeConnections(),
        };
      }
      return {};
    }),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(openLinkImpl ?? (async () => {})),
  };
}

describe('ConnectionsTab inline Robinhood Official MCP OAuth workflow', () => {
  it('completes the 2-step Robinhood OAuth PKCE flow, opens login link, and refreshes credentials state', async () => {
    let authorized = false;
    const bridge = makeBridge(async (name, args) => {
      if (name === 'app_robinhood_start_auth') {
        expect(args).toEqual({
          institution_id: 'robinhood_us',
          redirect_url: 'http://localhost:8766/callback',
        });
        return {
          institution_id: 'robinhood_us',
          auth_url: 'https://robinhood.com/oauth?response_type=code&client_id=rh-dcr-1&state=st-123',
          redirect_uri: 'http://localhost:8766/callback',
          mcp_url: 'https://agent.robinhood.com/mcp/trading',
          registered_new_client: true,
          safety_reminder: 'Leave MCP account unfunded ($0).',
        };
      }
      if (name === 'app_robinhood_complete_auth') {
        expect(args).toEqual({
          institution_id: 'robinhood_us',
          callback_url: 'http://localhost:8766/callback?code=code-abc&state=st-123',
        });
        authorized = true;
        return {
          status: 'authorized',
          institution_id: 'robinhood_us',
          has_credentials: true,
          has_refresh_token: true,
          expires_at: null,
        };
      }
      if (name === 'app_get_dashboard_state') {
        const base = makeConnections();
        base.institutions[0].has_credentials = authorized;
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: base,
        };
      }
      return {};
    });

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    // Clicking Authorize OAuth opens the Robinhood inline panel with safety checklist
    fireEvent.click(screen.getByRole('button', { name: /Authorize Robinhood OAuth for Robinhood US/i }));
    const panel = screen.getByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i });
    expect(panel).toHaveTextContent(/unfunded \(\$0\)/i);
    expect(panel).toHaveTextContent(/Trade approvals ON/i);

    // Step 1: Generate login link
    fireEvent.click(within(panel).getByRole('button', { name: /1\. Generate Robinhood Login Link/i }));
    const openBtn = await within(panel).findByRole('button', { name: /Open Robinhood Login/i });
    const urlBox = within(panel).getByLabelText(/Robinhood Authorization URL/i) as HTMLInputElement;
    expect(urlBox.value).toContain('https://robinhood.com/oauth?');

    // Open external Robinhood login URL
    fireEvent.click(openBtn);
    await waitFor(() => {
      expect(bridge.openLink).toHaveBeenCalledWith(
        'https://robinhood.com/oauth?response_type=code&client_id=rh-dcr-1&state=st-123',
      );
    });

    // Step 2: Paste callback URL and complete OAuth
    const cbInput = within(panel).getByLabelText(/Robinhood OAuth Callback URL/i);
    fireEvent.change(cbInput, {
      target: { value: 'http://localhost:8766/callback?code=code-abc&state=st-123' },
    });
    fireEvent.click(within(panel).getByRole('button', { name: /2\. Complete Authorization/i }));

    // Panel closes, success status displays, and row button switches to Re-Authorize
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i })).not.toBeInTheDocument();
    });
    const statuses = screen.getAllByRole('status');
    expect(
      statuses.some((el) =>
        /Authorized 'Robinhood US' via Robinhood Official MCP OAuth 2\.1 PKCE \(auto-refresh enabled\)/i.test(
          el.textContent || '',
        ),
      ),
    ).toBe(true);
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Re-authorize Robinhood OAuth for Robinhood US/i })).toBeInTheDocument();
    });
  });

  it('surfaces inline errors on openLink failure and callback rejection, and closes cleanly on panel switches', async () => {
    const bridge = makeBridge(
      async (name) => {
        if (name === 'app_robinhood_start_auth') {
          return {
            institution_id: 'robinhood_us',
            auth_url: 'https://robinhood.com/oauth?state=s1',
            redirect_uri: 'http://localhost:8766/callback',
            mcp_url: 'https://agent.robinhood.com/mcp/trading',
            registered_new_client: false,
            safety_reminder: '',
          };
        }
        if (name === 'app_robinhood_complete_auth') {
          throw new Error("Callback 'state' mismatch");
        }
        return {};
      },
      async () => {
        throw new Error('Popup blocked');
      },
    );

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Authorize Robinhood OAuth for Robinhood US/i }));
    const panel = screen.getByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i });

    fireEvent.click(within(panel).getByRole('button', { name: /1\. Generate Robinhood Login Link/i }));
    const openBtn = await within(panel).findByRole('button', { name: /Open Robinhood Login/i });
    fireEvent.click(openBtn);
    await waitFor(() => {
      expect(within(panel).getByRole('alert')).toHaveTextContent(/Could not open Robinhood login link: Popup blocked/i);
    });

    const cbInput = within(panel).getByLabelText(/Robinhood OAuth Callback URL/i);
    fireEvent.change(cbInput, { target: { value: 'http://localhost:8766/callback?code=c&state=bad' } });
    fireEvent.click(within(panel).getByRole('button', { name: /2\. Complete Authorization/i }));
    await waitFor(() => {
      expect(within(panel).getByRole('alert')).toHaveTextContent(/Could not complete Robinhood authorization: Callback 'state' mismatch/i);
    });

    // Opening Enable Banking auth panel closes Robinhood panel cleanly
    fireEvent.click(screen.getByRole('button', { name: /Authorize SCA for Openbank Spain/i }));
    expect(screen.queryByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i })).not.toBeInTheDocument();
    expect(screen.getByRole('region', { name: /Enable Banking AIS Authorization/i })).toBeInTheDocument();
  });

  it('restores focus on Close, hides Open button when canOpenLinks=false, handles Step 1 errors, and drops stale openLink errors', async () => {
    let rejectOpenLink: ((err: Error) => void) | null = null;
    const bridge = makeBridge(
      async (name) => {
        if (name === 'app_robinhood_start_auth') {
          return {
            institution_id: 'robinhood_us',
            auth_url: 'https://robinhood.com/oauth?state=s2',
            redirect_uri: 'http://localhost:8766/callback',
            mcp_url: 'https://agent.robinhood.com/mcp/trading',
            registered_new_client: true,
            safety_reminder: '',
          };
        }
        return {};
      },
      () =>
        new Promise<void>((_, reject) => {
          rejectOpenLink = reject;
        }),
    );

    const { rerender } = render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    // Trigger -> Close restores focus back to trigger button
    const triggerBtn = screen.getByRole('button', { name: /Authorize Robinhood OAuth for Robinhood US/i });
    fireEvent.click(triggerBtn);
    const panel = screen.getByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i });
    fireEvent.click(within(panel).getByRole('button', { name: /1\. Generate Robinhood Login Link/i }));
    const openBtn = await within(panel).findByRole('button', { name: /Open Robinhood Login/i });
    fireEvent.click(openBtn);

    // Close panel while openLink promise is still in flight -> focus restored, stale rejection dropped after reopen
    fireEvent.click(within(panel).getByRole('button', { name: /Close Robinhood authorization panel/i }));
    await waitFor(() => {
      expect(document.activeElement).toBe(triggerBtn);
    });
    fireEvent.click(triggerBtn);
    const reopenedPanel = screen.getByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i });
    rejectOpenLink!(new Error('Stale openLink error'));
    await Promise.resolve();
    expect(within(reopenedPanel).queryByRole('alert')).not.toBeInTheDocument();

    // Opening Delete confirmation closes Robinhood panel cleanly
    fireEvent.click(screen.getByRole('button', { name: /Delete Robinhood US/i }));
    expect(screen.queryByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i })).not.toBeInTheDocument();

    // When canOpenLinks is false, a resolved Step 1 shows the copyable URL input without an Open button,
    // and Step 1 failures surface cleanly via role="alert".
    let shouldFailStart = false;
    const noLinkBridge: HostBridge = {
      ...makeBridge(async (name) => {
        if (name === 'app_robinhood_start_auth') {
          if (shouldFailStart) {
            throw new Error('DCR endpoint unavailable');
          }
          return {
            institution_id: 'robinhood_us',
            auth_url: 'https://robinhood.com/oauth?state=s-nolink',
            redirect_uri: 'http://localhost:8766/callback',
            mcp_url: 'https://agent.robinhood.com/mcp/trading',
            registered_new_client: false,
            safety_reminder: '',
          };
        }
        return {};
      }),
      canOpenLinks: false,
    };
    rerender(
      <App
        testBridge={noLinkBridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Authorize Robinhood OAuth for Robinhood US/i }));
    const panel2 = screen.getByRole('region', { name: /Robinhood Official MCP OAuth Authorization/i });
    fireEvent.click(within(panel2).getByRole('button', { name: /1\. Generate Robinhood Login Link/i }));
    const noLinkUrlBox = (await within(panel2).findByLabelText(/Robinhood Authorization URL/i)) as HTMLInputElement;
    expect(noLinkUrlBox.value).toContain('state=s-nolink');
    expect(within(panel2).queryByRole('button', { name: /Open Robinhood Login/i })).not.toBeInTheDocument();

    shouldFailStart = true;
    fireEvent.click(within(panel2).getByRole('button', { name: /1\. Generate Robinhood Login Link/i }));
    await waitFor(() => {
      expect(within(panel2).getByRole('alert')).toHaveTextContent(/Could not start Robinhood authorization: DCR endpoint unavailable/i);
    });
  });
});
