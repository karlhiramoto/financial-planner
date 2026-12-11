/**
 * Characterization tests for the Connections tab's inline Robinhood Official MCP OAuth panel,
 * complementing RobinhoodOAuth.test.tsx: redirect defaults and payload trimming, busy and
 * double-submit guards, success/failure feedback, stale responses after close/reopen, panel
 * switches and data-mode changes, and mutual exclusion with the other inline panels.
 * ConnectionsTab is rendered directly so each test controls the bridge and `onRefresh`.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, HostBridge } from '../types';
import { deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const REGION = 'Robinhood Official MCP OAuth Authorization';
const DEFAULT_REDIRECT = 'http://localhost:8766/callback';

function connectionsFor(dataMode: 'demo' | 'live' = 'live'): ConnectionsPayload {
  return makeConnections({
    data_mode: dataMode,
    institutions: [
      makeInstitution({
        id: 'synthetic_rh',
        name: 'Synthetic Robinhood',
        connector_type: 'robinhood_mcp',
        country_group: 'global',
      }),
      makeInstitution({
        id: 'synthetic_rh_cfg',
        name: 'Configured Robinhood',
        connector_type: 'robinhood_mcp',
        config: { redirect_url: '  http://127.0.0.1:9900/cb  ' },
      }),
      makeInstitution({
        id: 'synthetic_eb',
        name: 'Synthetic EU Bank',
        connector_type: 'enable_banking',
        country_group: 'ES',
      }),
      makeInstitution({ id: 'synthetic_plaid', name: 'Synthetic Plaid Bank', connector_type: 'plaid' }),
      makeInstitution({ id: 'synthetic_portal', name: 'Synthetic Portal', connector_type: 'browser_fallback' }),
    ],
  });
}

type ToolHandler = (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;

interface Harness {
  bridge: HostBridge;
  callServerTool: ReturnType<typeof vi.fn>;
  onRefresh: ReturnType<typeof vi.fn>;
  setMode: (mode: 'demo' | 'live') => void;
  unmount: () => void;
}

function renderTab(handler: ToolHandler, bridgeOverrides: Partial<HostBridge> = {}): Harness {
  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => handler(name, args));
  const bridge = makeBridge({ callServerTool, ...bridgeOverrides });
  const onRefresh = vi.fn(async () => {});
  const tab = (connections: ConnectionsPayload) => (
    <ConnectionsTab
      connections={connections}
      bridge={bridge}
      canSync
      syncPending={false}
      syncingCountry={null}
      onSyncCountry={vi.fn(async () => {})}
      onRefresh={onRefresh}
      onLoadDemo={vi.fn(async () => {})}
      onSwitchToLive={vi.fn(async () => {})}
    />
  );
  const { rerender, unmount } = render(tab(connectionsFor()));
  return {
    bridge,
    callServerTool,
    onRefresh,
    setMode: (mode) => rerender(tab(connectionsFor(mode))),
    unmount,
  };
}

function rhCalls(h: Harness, tool: string): unknown[][] {
  return h.callServerTool.mock.calls.filter(([n]) => n === tool);
}

function openPanel(name = 'Synthetic Robinhood'): HTMLElement {
  fireEvent.click(screen.getByRole('button', { name: `Authorize Robinhood OAuth for ${name}` }));
  return screen.getByRole('region', { name: REGION });
}

function queryPanel(): HTMLElement | null {
  return screen.queryByRole('region', { name: REGION });
}

function startForm(panel: HTMLElement): HTMLFormElement {
  return within(panel).getByLabelText('Robinhood OAuth Redirect URL').closest('form') as HTMLFormElement;
}

function completeForm(panel: HTMLElement): HTMLFormElement {
  return within(panel).getByLabelText('Robinhood OAuth Callback URL').closest('form') as HTMLFormElement;
}

const LINK = {
  auth_url: 'https://robinhood.com/oauth?response_type=code&client_id=synthetic&state=s1',
  redirect_uri: 'http://localhost:9001/cb',
  mcp_url: 'https://agent.robinhood.com/mcp/trading',
  registered_new_client: true,
  safety_reminder: 'Keep the MCP account unfunded.',
};

describe('ConnectionsTab Robinhood OAuth panel', () => {
  it('opens with the trimmed configured redirect or the default, clears prior link/callback on switch, and focuses the heading', async () => {
    renderTab(async (name) => (name === 'app_robinhood_start_auth' ? LINK : {}));
    let panel = openPanel('Configured Robinhood');
    expect(within(panel).getByLabelText('Robinhood OAuth Redirect URL')).toHaveValue('http://127.0.0.1:9900/cb');
    const heading = within(panel).getByRole('heading', { level: 4 });
    expect(heading).toHaveTextContent('Robinhood Official MCP OAuth (Read-Only): Configured Robinhood (synthetic_rh_cfg)');
    await waitFor(() => expect(document.activeElement).toBe(heading));

    // Populate Step 1 link data and a callback draft before switching directly to another institution
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Robinhood Authorization URL')).toHaveValue(LINK.auth_url);
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://127.0.0.1:9900/cb?code=stale&state=s1' },
    });

    panel = openPanel('Synthetic Robinhood');
    expect(within(panel).getByLabelText('Robinhood OAuth Redirect URL')).toHaveValue(DEFAULT_REDIRECT);
    expect(within(panel).getByRole('heading', { level: 4 })).toHaveTextContent('Synthetic Robinhood (synthetic_rh)');
    expect(within(panel).queryByLabelText('Robinhood Authorization URL')).not.toBeInTheDocument();
    expect(within(panel).getByLabelText('Robinhood OAuth Callback URL')).toHaveValue('');
    expect(within(panel).queryByText(/link ready/)).not.toBeInTheDocument();
  });

  it('Step 1 sends the trimmed redirect, shows busy state, ignores a second submit, then shows the link and clears a pasted callback', async () => {
    const start = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_robinhood_start_auth' ? start.promise : {}));
    const panel = openPanel();
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Redirect URL'), {
      target: { value: '  http://localhost:9000/cb  ' },
    });
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=old&state=old' },
    });

    fireEvent.click(within(panel).getByRole('button', { name: '1. Generate Robinhood Login Link' }));
    expect(rhCalls(h, 'app_robinhood_start_auth')).toEqual([
      ['app_robinhood_start_auth', { institution_id: 'synthetic_rh', redirect_url: 'http://localhost:9000/cb' }],
    ]);
    const busyBtn = within(panel).getByRole('button', { name: 'Registering & Generating...' });
    expect(busyBtn).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');
    fireEvent.submit(startForm(panel));
    expect(rhCalls(h, 'app_robinhood_start_auth')).toHaveLength(1);

    await act(async () => {
      start.resolve(LINK);
    });
    const status = within(panel).getByText(/Robinhood OAuth PKCE link ready \(redirect: http:\/\/localhost:9001\/cb\)\./);
    expect(status).toHaveClass('fp-alert');
    expect(status).not.toHaveClass('fp-alert--warn');
    expect(status.closest('[role="status"]')).not.toBeNull();
    expect(within(panel).getByLabelText('Robinhood OAuth Redirect URL')).toHaveValue('http://localhost:9001/cb');
    expect(within(panel).getByLabelText('Robinhood Authorization URL')).toHaveValue(LINK.auth_url);
    expect(within(panel).getByLabelText('Robinhood OAuth Callback URL')).toHaveValue('');
    expect(panel).toHaveTextContent('http://localhost:9001/cb?code=...&state=...');
    expect(within(panel).getByRole('button', { name: '1. Generate Robinhood Login Link' })).not.toBeDisabled();
    expect(panel).not.toHaveAttribute('aria-busy');
  });

  it('Step 1 sends null for a blank redirect and falls back to the typed or default redirect when the server omits one', async () => {
    const h = renderTab(async (name) =>
      name === 'app_robinhood_start_auth' ? { auth_url: 'https://robinhood.com/oauth?state=s2' } : {},
    );
    const panel = openPanel();
    const redirect = within(panel).getByLabelText('Robinhood OAuth Redirect URL');

    fireEvent.change(redirect, { target: { value: '   ' } });
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(rhCalls(h, 'app_robinhood_start_auth')[0][1]).toEqual({ institution_id: 'synthetic_rh', redirect_url: null });
    expect(within(panel).getByText(/link ready \(redirect: http:\/\/localhost:8766\/callback\)/)).toBeInTheDocument();
    expect(redirect).toHaveValue(DEFAULT_REDIRECT);

    fireEvent.change(redirect, { target: { value: ' http://localhost:9100/cb ' } });
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByText(/link ready \(redirect: http:\/\/localhost:9100\/cb\)/)).toBeInTheDocument();
    expect(redirect).toHaveValue('http://localhost:9100/cb');
  });

  it('a new Step 1 clears an earlier error while it is pending', async () => {
    const second = deferred<Record<string, unknown>>();
    let calls = 0;
    renderTab(async (name) => {
      if (name !== 'app_robinhood_start_auth') return {};
      calls += 1;
      if (calls === 1) throw new Error('DCR endpoint unavailable');
      return second.promise;
    });
    const panel = openPanel();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent(
      'Could not start Robinhood authorization: DCR endpoint unavailable',
    );

    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => {
      second.resolve(LINK);
    });
    expect(within(panel).getByText(/link ready/)).toBeInTheDocument();
  });

  it('Step 2 ignores a blank callback, sends the trimmed callback, shows busy state, and ignores a second submit', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_robinhood_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    const callback = within(panel).getByLabelText('Robinhood OAuth Callback URL');

    fireEvent.change(callback, { target: { value: '   ' } });
    fireEvent.submit(completeForm(panel));
    expect(rhCalls(h, 'app_robinhood_complete_auth')).toHaveLength(0);

    fireEvent.change(callback, { target: { value: '  http://localhost:8766/callback?code=c1&state=s1  ' } });
    fireEvent.click(within(panel).getByRole('button', { name: '2. Complete Authorization' }));
    expect(rhCalls(h, 'app_robinhood_complete_auth')).toEqual([
      [
        'app_robinhood_complete_auth',
        { institution_id: 'synthetic_rh', callback_url: 'http://localhost:8766/callback?code=c1&state=s1' },
      ],
    ]);
    expect(within(panel).getByRole('button', { name: 'Exchanging Tokens...' })).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');
    fireEvent.submit(completeForm(panel));
    expect(rhCalls(h, 'app_robinhood_complete_auth')).toHaveLength(1);

    await act(async () => {
      complete.reject(new Error('expired code'));
    });
    expect(within(panel).getByRole('button', { name: '2. Complete Authorization' })).not.toBeDisabled();
  });

  it('Step 2 success closes the panel, reports the uppercased country without auto-refresh, focuses the tab feedback, and refreshes', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_robinhood_complete_auth') return { status: 'authorized', has_refresh_token: false };
      if (name === 'app_add_gdrive_folder') throw new Error('Folder not shared');
      return {};
    });
    // The success focus is queued before React renders a new banner, so it only lands when a tab
    // banner is already showing (pre-existing behaviour). Show one first via a failed Drive link.
    fireEvent.change(screen.getByLabelText('Google Drive folder URL or ID'), { target: { value: 'DEMO_FOLDER_X' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Could not link Drive folder: Folder not shared');

    const panel = openPanel();
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=c2&state=s2' },
    });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });

    expect(queryPanel()).not.toBeInTheDocument();
    const text =
      "Authorized 'Synthetic Robinhood' via Robinhood Official MCP OAuth 2.1 PKCE. Tokens saved securely in OS " +
      'Keyring. Connect your matching VPN (if enabled) and click Sync GLOBAL.';
    const feedback = screen.getByText(text);
    expect(feedback).toHaveAttribute('role', 'status');
    await waitFor(() => expect(document.activeElement).toBe(feedback));
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('Step 2 failure keeps the panel and the pasted callback, shows an alert, and does not refresh', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_robinhood_complete_auth') throw new Error("Callback 'state' mismatch");
      return {};
    });
    const panel = openPanel();
    const callback = within(panel).getByLabelText('Robinhood OAuth Callback URL');
    fireEvent.change(callback, { target: { value: 'http://localhost:8766/callback?code=c3&state=bad' } });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent(
      "Could not complete Robinhood authorization: Callback 'state' mismatch",
    );
    expect(callback).toHaveValue('http://localhost:8766/callback?code=c3&state=bad');
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('drops a Step 1 response that resolves after the panel is closed and reopened', async () => {
    const start = deferred<Record<string, unknown>>();
    renderTab(async (name) => (name === 'app_robinhood_start_auth' ? start.promise : {}));
    let panel = openPanel();
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('button', { name: 'Registering & Generating...' })).toBeDisabled();

    fireEvent.click(within(panel).getByRole('button', { name: 'Close Robinhood authorization panel' }));
    expect(queryPanel()).not.toBeInTheDocument();
    panel = openPanel();
    expect(within(panel).getByRole('button', { name: '1. Generate Robinhood Login Link' })).not.toBeDisabled();

    await act(async () => {
      start.resolve(LINK);
    });
    expect(within(panel).queryByLabelText('Robinhood Authorization URL')).not.toBeInTheDocument();
    expect(within(panel).queryByText(/link ready/)).not.toBeInTheDocument();
    expect(within(panel).getByLabelText('Robinhood OAuth Redirect URL')).toHaveValue(DEFAULT_REDIRECT);
  });

  it('drops a Step 2 success that resolves after switching to the Plaid panel', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_robinhood_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=c4&state=s4' },
    });
    fireEvent.submit(completeForm(panel));

    fireEvent.click(screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic Plaid Bank' }));
    expect(queryPanel()).not.toBeInTheDocument();
    await act(async () => {
      complete.resolve({ status: 'authorized', has_refresh_token: true });
    });
    expect(screen.queryByText(/Authorized 'Synthetic Robinhood'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('a data-mode change closes the panel and drops a pending Step 2 without refreshing or posting feedback', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_robinhood_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=c5&state=s5' },
    });
    fireEvent.submit(completeForm(panel));

    act(() => h.setMode('demo'));
    expect(queryPanel()).not.toBeInTheDocument();
    await act(async () => {
      complete.resolve({ status: 'authorized', has_refresh_token: true });
    });
    expect(queryPanel()).not.toBeInTheDocument();
    expect(screen.queryByText(/Authorized 'Synthetic Robinhood'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('drops a pending Step 2 completion if ConnectionsTab unmounts before it settles', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_robinhood_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=c6&state=s6' },
    });
    fireEvent.submit(completeForm(panel));

    h.unmount();
    await act(async () => {
      complete.resolve({ status: 'authorized', has_refresh_token: true });
    });
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('Step 2 clears a prior error while pending, and a stale Step 1 rejection does not clear a newer Step 1 busy state', async () => {
    const firstStart = deferred<Record<string, unknown>>();
    const secondStart = deferred<Record<string, unknown>>();
    const secondComplete = deferred<Record<string, unknown>>();
    let startCalls = 0;
    let completeCalls = 0;
    renderTab(async (name) => {
      if (name === 'app_robinhood_start_auth') {
        startCalls += 1;
        return startCalls === 1 ? firstStart.promise : secondStart.promise;
      }
      if (name === 'app_robinhood_complete_auth') {
        completeCalls += 1;
        if (completeCalls === 1) throw new Error('temporary exchange failure');
        return secondComplete.promise;
      }
      return {};
    });

    // Stale Step 1 rejection + finally must not surface an alert or clear a newer in-flight Step 1
    let panel = openPanel();
    fireEvent.submit(startForm(panel));
    fireEvent.click(within(panel).getByRole('button', { name: 'Close Robinhood authorization panel' }));
    panel = openPanel();
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('button', { name: 'Registering & Generating...' })).toBeDisabled();

    await act(async () => {
      firstStart.reject(new Error('stale DCR error'));
    });
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: 'Registering & Generating...' })).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      secondStart.resolve(LINK);
    });
    expect(within(panel).getByRole('button', { name: '1. Generate Robinhood Login Link' })).not.toBeDisabled();

    // A new Step 2 submission clears an earlier Step 2 error while in flight
    fireEvent.change(within(panel).getByLabelText('Robinhood OAuth Callback URL'), {
      target: { value: 'http://localhost:8766/callback?code=c7&state=s7' },
    });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent(
      'Could not complete Robinhood authorization: temporary exchange failure',
    );
    fireEvent.submit(completeForm(panel));
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: 'Exchanging Tokens...' })).toBeDisabled();

    await act(async () => {
      secondComplete.resolve({ status: 'authorized', has_refresh_token: false });
    });
    expect(queryPanel()).not.toBeInTheDocument();
  });

  it('closes the panel when editing an institution or when an in-flight delete removes its target institution', async () => {
    const del = deferred<Record<string, unknown>>();
    renderTab(async (name) => (name === 'app_delete_institution' ? del.promise : {}));

    // Clicking Edit closes an open Robinhood panel
    openPanel();
    expect(queryPanel()).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Robinhood' }));
    expect(queryPanel()).not.toBeInTheDocument();

    // Start deleting Synthetic Robinhood, reopen Robinhood OAuth while delete is in flight, then resolve delete
    fireEvent.click(screen.getByRole('button', { name: 'Delete Synthetic Robinhood' }));
    const deleteRegion = screen.getByRole('region', { name: 'Confirm Institution Deletion' });
    fireEvent.click(within(deleteRegion).getByRole('button', { name: 'Confirm Delete' }));
    openPanel('Synthetic Robinhood');
    expect(queryPanel()).toBeInTheDocument();

    await act(async () => {
      del.resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(queryPanel()).not.toBeInTheDocument();
  });

  it.each([
    { other: 'Enable Banking', open: 'Authorize SCA for Synthetic EU Bank', region: 'Enable Banking AIS Authorization' },
    { other: 'Plaid', open: 'Connect Plaid Link for Synthetic Plaid Bank', region: 'Plaid Hosted Link Authorization' },
    { other: 'delete confirmation', open: 'Delete Synthetic Plaid Bank', region: 'Confirm Institution Deletion' },
    { other: 'sync helper', open: 'Browser Sync for Synthetic Portal', region: 'Browser Sync Command for Synthetic Portal' },
  ])('is mutually exclusive with the $other panel', ({ open, region }) => {
    renderTab(async () => ({}), { canMessage: false });
    fireEvent.click(screen.getByRole('button', { name: open }));
    expect(screen.getByRole('region', { name: region })).toBeInTheDocument();

    openPanel();
    expect(screen.queryByRole('region', { name: region })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: open }));
    expect(screen.getByRole('region', { name: region })).toBeInTheDocument();
    expect(queryPanel()).not.toBeInTheDocument();
  });
});
