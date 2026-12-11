/**
 * Characterization tests for the Connections tab's inline Enable Banking AIS (SCA) panel:
 * ASPSP country / bank / redirect / consent-day defaults, Load Banks, Step 1 consent-day
 * validation and payload, the Open Bank Login link, Step 2, busy states, success/failure
 * feedback, late responses dropped after Close, a newer request, another panel opening, Edit,
 * a delete, a data-mode change, unmount, or a backup restore, and mutual exclusion with the
 * other inline panels. Late responses are proven dropped through tab-level effects (status
 * banner, `onRefresh`) or a newer in-flight request, because the closed panel renders nothing.
 * ConnectionsTab is rendered directly so each test controls the bridge, `onRefresh`, and the
 * connections payload.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, HostBridge } from '../types';
import { BACKUP_FILE, INSPECTION, deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const REGION = 'Enable Banking AIS Authorization';

function connectionsFor(dataMode: 'demo' | 'live' = 'live'): ConnectionsPayload {
  return makeConnections({
    data_mode: dataMode,
    backups: [BACKUP_FILE],
    institutions: [
      makeInstitution({
        id: 'synthetic_eb_cfg',
        name: 'Synthetic Config Bank',
        connector_type: 'enable_banking',
        country_group: 'ES',
        config: { aspsp_country: ' pt ', aspsp_name: 'Synthetic Banco', redirect_url: 'https://example.test/eb/cb' },
      }),
      makeInstitution({ id: 'synthetic_eb_fr', name: 'Synthetic French Bank', connector_type: 'enable_banking', country_group: 'fr' }),
      makeInstitution({
        id: 'synthetic_eb_eu',
        name: 'Synthetic EU Bank',
        connector_type: 'enable_banking',
        country_group: 'EU',
        has_credentials: true,
      }),
      makeInstitution({ id: 'synthetic_rh', name: 'Synthetic Robinhood', connector_type: 'robinhood_mcp' }),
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
  return { bridge, callServerTool, onRefresh, setMode: (mode) => rerender(tab(connectionsFor(mode))), unmount };
}

function calls(h: Harness, tool: string): unknown[][] {
  return h.callServerTool.mock.calls.filter(([n]) => n === tool);
}

function openPanel(name = 'Synthetic French Bank', verb = 'Authorize'): HTMLElement {
  fireEvent.click(screen.getByRole('button', { name: `${verb} SCA for ${name}` }));
  return screen.getByRole('region', { name: REGION });
}

function queryPanel(): HTMLElement | null {
  return screen.queryByRole('region', { name: REGION });
}

function field(panel: HTMLElement, label: string): HTMLInputElement {
  return within(panel).getByLabelText(label) as HTMLInputElement;
}

function bankOptions(panel: HTMLElement): string[] {
  const listId = field(panel, 'ASPSP Bank Name').getAttribute('list') as string;
  const list = document.getElementById(listId) as HTMLDataListElement;
  return Array.from(list.querySelectorAll('option')).map((o) => o.value);
}

function startForm(panel: HTMLElement): HTMLFormElement {
  return field(panel, 'ASPSP Country').closest('form') as HTMLFormElement;
}

function completeForm(panel: HTMLElement): HTMLFormElement {
  return field(panel, 'Enable Banking Callback URL').closest('form') as HTMLFormElement;
}

function fillBank(panel: HTMLElement, bank = '  Synthetic Caixa  '): void {
  fireEvent.change(field(panel, 'ASPSP Bank Name'), { target: { value: bank } });
}

function pasteCallback(panel: HTMLElement, value = 'https://example.test/eb/cb?code=c1&state=s1'): void {
  fireEvent.change(field(panel, 'Enable Banking Callback URL'), { target: { value } });
}

/** Shows a tab-level banner first: the success focus only lands when one is already showing. */
async function showTabBanner(): Promise<void> {
  fireEvent.change(screen.getByLabelText('Google Drive folder URL or ID'), { target: { value: 'DEMO_FOLDER_EB' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));
  });
  expect(screen.getByRole('alert')).toHaveTextContent('Could not link Drive folder: Folder not shared');
}

const LINK = {
  auth_url: 'https://example.test/eb/login?state=s1',
  aspsp_name: 'Synthetic Caixa SA',
  valid_until: '2027-06-09T10:00:00Z',
  effective_valid_days: 90,
  max_consent_days: 90,
};

const SUCCESS_RE = /^Authorized 'Synthetic French Bank'/;

describe('ConnectionsTab Enable Banking SCA panel', () => {
  it('opens with the trimmed configured ASPSP country, bank and redirect, and focuses the heading', async () => {
    renderTab(async () => ({}));
    const panel = openPanel('Synthetic Config Bank');
    const heading = within(panel).getByRole('heading', { level: 4 });
    expect(heading).toHaveTextContent('Enable Banking AIS Consent (Read-Only): Synthetic Config Bank (synthetic_eb_cfg)');
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect(field(panel, 'ASPSP Country')).toHaveValue('PT');
    expect(field(panel, 'ASPSP Bank Name')).toHaveValue('Synthetic Banco');
    expect(field(panel, 'Allowed Redirect URL')).toHaveValue('https://example.test/eb/cb');
    expect(field(panel, 'Consent Days')).toHaveValue(180);
  });

  it('defaults the ASPSP country from a two-letter country group, else ES, and switching rows resets every field', async () => {
    renderTab(async (name) =>
      name === 'app_enable_banking_list_aspsps'
        ? { aspsps: [{ name: 'Synthetic Listed', country: 'FR', maximum_consent_validity_days: 90 }], country: 'fr' }
        : {},
    );
    let panel = openPanel('Synthetic French Bank');
    expect(field(panel, 'ASPSP Country')).toHaveValue('FR');
    expect(field(panel, 'ASPSP Bank Name')).toHaveValue('');
    expect(field(panel, 'Allowed Redirect URL')).toHaveValue('');

    await act(async () => {
      fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
    });
    expect(bankOptions(panel)).toEqual(['Synthetic Listed']);
    fillBank(panel, 'Typed Bank');
    fireEvent.change(field(panel, 'Allowed Redirect URL'), { target: { value: 'https://example.test/typed' } });
    fireEvent.change(field(panel, 'Consent Days'), { target: { value: '30' } });
    pasteCallback(panel);

    panel = openPanel('Synthetic EU Bank', 'Renew');
    expect(within(panel).getByRole('heading', { level: 4 })).toHaveTextContent('Synthetic EU Bank (synthetic_eb_eu)');
    expect(field(panel, 'ASPSP Country')).toHaveValue('ES');
    expect(field(panel, 'ASPSP Bank Name')).toHaveValue('');
    expect(field(panel, 'Allowed Redirect URL')).toHaveValue('');
    expect(field(panel, 'Consent Days')).toHaveValue(180);
    expect(field(panel, 'Enable Banking Callback URL')).toHaveValue('');
    expect(bankOptions(panel)).toEqual([]);
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();
  });

  it('Load Banks sends the trimmed country (ES when blank), shows busy state, and lists the banks under the server-echoed country', async () => {
    const load = deferred<Record<string, unknown>>();
    let n = 0;
    const h = renderTab(async (name) => {
      if (name !== 'app_enable_banking_list_aspsps') return {};
      n += 1;
      return n === 1 ? load.promise : { aspsps: 'not-a-list' };
    });
    const panel = openPanel();
    fireEvent.change(field(panel, 'ASPSP Country'), { target: { value: ' de' } });
    expect(field(panel, 'ASPSP Country')).toHaveValue(' DE');

    fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
    expect(calls(h, 'app_enable_banking_list_aspsps')).toEqual([
      ['app_enable_banking_list_aspsps', { country: 'DE', institution_id: 'synthetic_eb_fr' }],
    ]);
    expect(within(panel).getByRole('button', { name: 'Loading...' })).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      load.resolve({
        aspsps: [
          { name: 'Synthetic Bank A', country: 'DE', maximum_consent_validity_days: 180 },
          { name: 'Synthetic Bank B', country: 'DE', maximum_consent_validity_days: null },
        ],
        country: 'at',
      });
    });
    expect(bankOptions(panel)).toEqual(['Synthetic Bank A', 'Synthetic Bank B']);
    const status = within(panel).getByText('Loaded 2 bank(s) for AT. Pick or type the bank name below.');
    expect(status.closest('[role="status"]')).not.toBeNull();
    expect(within(panel).getByRole('button', { name: 'Load Banks' })).not.toBeDisabled();
    expect(panel).not.toHaveAttribute('aria-busy');

    // Editing the country clears the loaded list; a blank country loads ES; a non-array result lists none
    fireEvent.change(field(panel, 'ASPSP Country'), { target: { value: '' } });
    expect(bankOptions(panel)).toEqual([]);
    await act(async () => {
      fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
    });
    expect(calls(h, 'app_enable_banking_list_aspsps')[1][1]).toEqual({ country: 'ES', institution_id: 'synthetic_eb_fr' });
    expect(within(panel).getByText('Loaded 0 bank(s) for ES. Pick or type the bank name below.')).toBeInTheDocument();
  });

  it('Load Banks failure shows an alert, and a new load clears it while pending', async () => {
    const second = deferred<Record<string, unknown>>();
    let n = 0;
    renderTab(async (name) => {
      if (name !== 'app_enable_banking_list_aspsps') return {};
      n += 1;
      if (n === 1) throw new Error('rate limited');
      return second.promise;
    });
    const panel = openPanel();
    await act(async () => {
      fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent('Could not load banks: rate limited');
    fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => {
      second.resolve({ aspsps: [], country: 'FR' });
    });
    expect(within(panel).getByText(/^Loaded 0 bank\(s\) for FR\./)).toBeInTheDocument();
  });

  it.each(['0', '181', 'abc', ''])('Step 1 rejects %j consent days without calling the server', (days) => {
    const h = renderTab(async () => ({}));
    const panel = openPanel();
    fillBank(panel);
    fireEvent.change(field(panel, 'Consent Days'), { target: { value: days } });
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('alert')).toHaveTextContent('Consent days must be an integer between 1 and 180.');
    expect(calls(h, 'app_enable_banking_start_auth')).toHaveLength(0);
  });

  it('Step 1 sends trimmed fields and integer days, shows busy state, ignores a second submit, then shows the link', async () => {
    const start = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_start_auth' ? start.promise : {}));
    const panel = openPanel();
    fireEvent.change(field(panel, 'ASPSP Country'), { target: { value: 'fr ' } });
    fillBank(panel);
    fireEvent.change(field(panel, 'Allowed Redirect URL'), { target: { value: '  https://example.test/eb/typed  ' } });
    fireEvent.change(field(panel, 'Consent Days'), { target: { value: '1' } });

    fireEvent.click(within(panel).getByRole('button', { name: '1. Generate Bank Login Link' }));
    expect(calls(h, 'app_enable_banking_start_auth')).toEqual([
      [
        'app_enable_banking_start_auth',
        {
          institution_id: 'synthetic_eb_fr',
          aspsp_name: 'Synthetic Caixa',
          aspsp_country: 'FR',
          redirect_url: 'https://example.test/eb/typed',
          valid_days: 1,
        },
      ],
    ]);
    expect(within(panel).getByRole('button', { name: 'Generating...' })).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');
    fireEvent.submit(startForm(panel));
    expect(calls(h, 'app_enable_banking_start_auth')).toHaveLength(1);

    await act(async () => {
      start.resolve(LINK);
    });
    expect(field(panel, 'Bank Authorization URL')).toHaveValue(LINK.auth_url);
    expect(field(panel, 'ASPSP Bank Name')).toHaveValue('Synthetic Caixa SA');
    const status = within(panel).getByText(
      'Bank login link ready for Synthetic Caixa SA (90d consent until 2027-06-09). Complete SCA in your browser, then paste the final redirect URL below.',
    );
    expect(status.closest('[role="status"]')).not.toBeNull();
    expect(within(panel).getByRole('button', { name: '1. Generate Bank Login Link' })).not.toBeDisabled();
  });

  it('Step 1 sends a null blank redirect, and falls back to the requested bank and days when the server omits them', async () => {
    const h = renderTab(async (name) =>
      name === 'app_enable_banking_start_auth' ? { auth_url: 'https://example.test/eb/login?state=s2' } : {},
    );
    const panel = openPanel('Synthetic Config Bank');
    fireEvent.change(field(panel, 'Allowed Redirect URL'), { target: { value: '   ' } });
    fillBank(panel, ' Synthetic Banco Two ');
    fireEvent.change(field(panel, 'Consent Days'), { target: { value: '45' } });
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(calls(h, 'app_enable_banking_start_auth')[0][1]).toEqual({
      institution_id: 'synthetic_eb_cfg',
      aspsp_name: 'Synthetic Banco Two',
      aspsp_country: 'PT',
      redirect_url: null,
      valid_days: 45,
    });
    expect(field(panel, 'ASPSP Bank Name')).toHaveValue('Synthetic Banco Two');
    expect(within(panel).getByText(/^Bank login link ready for Synthetic Banco Two \(45d consent until \)\./)).toBeInTheDocument();
  });

  it('Step 1 failure shows an alert, and a new Step 1 clears it while pending', async () => {
    const second = deferred<Record<string, unknown>>();
    let n = 0;
    renderTab(async (name) => {
      if (name !== 'app_enable_banking_start_auth') return {};
      n += 1;
      if (n === 1) throw new Error('ASPSP not found');
      return second.promise;
    });
    const panel = openPanel();
    fillBank(panel);
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent('Could not start bank authorization: ASPSP not found');
    fireEvent.submit(startForm(panel));
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => {
      second.resolve(LINK);
    });
    expect(field(panel, 'Bank Authorization URL')).toHaveValue(LINK.auth_url);
  });

  it('Open Bank Login opens the link when the host allows it and reports a failure in the tab banner', async () => {
    const openLink = vi.fn(async () => {
      throw new Error('popup blocked');
    });
    renderTab(async (name) => (name === 'app_enable_banking_start_auth' ? LINK : {}), { openLink });
    const panel = openPanel();
    fillBank(panel);
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    await act(async () => {
      fireEvent.click(within(panel).getByRole('button', { name: 'Open Bank Login' }));
    });
    expect(openLink).toHaveBeenCalledWith(LINK.auth_url);
    const alert = screen.getByText('Could not open link: popup blocked');
    expect(alert).toHaveAttribute('role', 'alert');
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
  });

  it('hides Open Bank Login when the host cannot open links', async () => {
    renderTab(async (name) => (name === 'app_enable_banking_start_auth' ? LINK : {}), { canOpenLinks: false });
    const panel = openPanel();
    fillBank(panel);
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(field(panel, 'Bank Authorization URL')).toHaveValue(LINK.auth_url);
    expect(within(panel).queryByRole('button', { name: 'Open Bank Login' })).not.toBeInTheDocument();
  });

  it('Step 2 ignores a blank callback, sends the trimmed callback, shows busy state, and ignores a second submit', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    pasteCallback(panel, '   ');
    fireEvent.submit(completeForm(panel));
    expect(calls(h, 'app_enable_banking_complete_auth')).toHaveLength(0);

    pasteCallback(panel, '  https://example.test/eb/cb?code=c2&state=s2  ');
    fireEvent.click(within(panel).getByRole('button', { name: '2. Complete Authorization' }));
    expect(calls(h, 'app_enable_banking_complete_auth')).toEqual([
      [
        'app_enable_banking_complete_auth',
        { institution_id: 'synthetic_eb_fr', callback_url_or_code: 'https://example.test/eb/cb?code=c2&state=s2' },
      ],
    ]);
    expect(within(panel).getByRole('button', { name: 'Saving Session...' })).toBeDisabled();
    expect(panel).toHaveAttribute('aria-busy', 'true');
    fireEvent.submit(completeForm(panel));
    expect(calls(h, 'app_enable_banking_complete_auth')).toHaveLength(1);

    await act(async () => {
      complete.reject(new Error('code expired'));
    });
    expect(within(panel).getByRole('button', { name: '2. Complete Authorization' })).not.toBeDisabled();
  });

  it('Step 2 success closes the panel, reports accounts and consent expiry, focuses the tab banner, and refreshes', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_enable_banking_complete_auth') {
        return { accounts_authorized: 2, consent_expires_at: '2027-06-09T10:00:00Z' };
      }
      if (name === 'app_add_gdrive_folder') throw new Error('Folder not shared');
      return {};
    });
    await showTabBanner();
    const panel = openPanel();
    pasteCallback(panel);
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(queryPanel()).not.toBeInTheDocument();
    const fb = screen.getByText(
      "Authorized 'Synthetic French Bank' (2 account(s); consent valid until 2027-06-09). Session saved securely in OS Keyring.",
    );
    expect(fb).toHaveAttribute('role', 'status');
    await waitFor(() => expect(document.activeElement).toBe(fb));
    expect(h.onRefresh).toHaveBeenCalledTimes(1);

    // Reopening after success starts clean
    const reopened = openPanel();
    expect(field(reopened, 'Enable Banking Callback URL')).toHaveValue('');
  });

  it('Step 2 success without an expiry reports "up to 180d" and zero accounts', async () => {
    renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? {} : {}));
    const panel = openPanel();
    pasteCallback(panel);
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(
      screen.getByText(
        "Authorized 'Synthetic French Bank' (0 account(s); consent valid until up to 180d). Session saved securely in OS Keyring.",
      ),
    ).toBeInTheDocument();
  });

  it('Step 2 failure keeps the panel, the link and the pasted callback, shows an alert, and does not refresh', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_enable_banking_start_auth') return LINK;
      if (name === 'app_enable_banking_complete_auth') throw new Error('state mismatch');
      return {};
    });
    const panel = openPanel();
    fillBank(panel);
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    pasteCallback(panel, 'https://example.test/eb/cb?code=c3&state=bad');
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent('Could not complete authorization: state mismatch');
    expect(field(panel, 'Enable Banking Callback URL')).toHaveValue('https://example.test/eb/cb?code=c3&state=bad');
    expect(field(panel, 'Bank Authorization URL')).toHaveValue(LINK.auth_url);
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('Close restores focus to the trigger and drops a pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? complete.promise : {}));
    const trigger = screen.getByRole('button', { name: 'Authorize SCA for Synthetic French Bank' });
    const panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));
    fireEvent.click(within(panel).getByRole('button', { name: 'Close authorization panel' }));
    expect(queryPanel()).not.toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(trigger));

    await act(async () => {
      complete.resolve({ accounts_authorized: 1 });
    });
    expect(screen.queryByText(SUCCESS_RE)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('a stale Load Banks or Step 1 settling after Close and reopen neither shows its result nor unlocks the newer request', async () => {
    const loads = [0, 1, 2].map(() => deferred<Record<string, unknown>>());
    const starts = [0, 1, 2].map(() => deferred<Record<string, unknown>>());
    let nl = 0;
    let ns = 0;
    renderTab(async (name) => {
      if (name === 'app_enable_banking_list_aspsps') return loads[nl++].promise;
      if (name === 'app_enable_banking_start_auth') return starts[ns++].promise;
      return {};
    });
    const requestBoth = (panel: HTMLElement) => {
      fillBank(panel);
      fireEvent.click(within(panel).getByRole('button', { name: 'Load Banks' }));
      fireEvent.submit(startForm(panel));
    };
    const reopen = (panel: HTMLElement): HTMLElement => {
      fireEvent.click(within(panel).getByRole('button', { name: 'Close authorization panel' }));
      return openPanel();
    };
    const expectStillPending = (panel: HTMLElement) => {
      expect(bankOptions(panel)).toEqual([]);
      expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
      expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();
      expect(within(panel).queryByLabelText('Bank Authorization URL')).not.toBeInTheDocument();
      expect(within(panel).getByRole('button', { name: 'Loading...' })).toBeDisabled();
      expect(within(panel).getByRole('button', { name: 'Generating...' })).toBeDisabled();
    };
    const bank = (name: string) => ({ aspsps: [{ name, country: 'FR', maximum_consent_validity_days: 90 }], country: 'FR' });

    let panel = openPanel();
    requestBoth(panel);
    panel = reopen(panel);
    requestBoth(panel);
    // Round 1: the stale load resolves and the stale Step 1 rejects
    await act(async () => {
      loads[0].resolve(bank('Stale Bank 1'));
      starts[0].reject(new Error('stale start'));
    });
    expectStillPending(panel);

    panel = reopen(panel);
    requestBoth(panel);
    // Round 2: the stale load rejects and the stale Step 1 resolves
    await act(async () => {
      loads[1].reject(new Error('stale load'));
      starts[1].resolve(LINK);
    });
    expectStillPending(panel);

    await act(async () => {
      loads[2].resolve(bank('Fresh Bank'));
      starts[2].resolve(LINK);
    });
    expect(bankOptions(panel)).toEqual(['Fresh Bank']);
    expect(field(panel, 'Bank Authorization URL')).toHaveValue(LINK.auth_url);
  });

  it('a stale Step 2 settling after Close and reopen neither reports success nor unlocks the newer Step 2', async () => {
    const completes = [0, 1].map(() => deferred<Record<string, unknown>>());
    let nc = 0;
    const h = renderTab(async (name) =>
      name === 'app_enable_banking_complete_auth' ? completes[nc++].promise : {},
    );
    let panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));
    fireEvent.click(within(panel).getByRole('button', { name: 'Close authorization panel' }));
    panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));
    expect(within(panel).getByRole('button', { name: 'Saving Session...' })).toBeDisabled();

    await act(async () => {
      completes[0].reject(new Error('stale complete'));
    });
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: 'Saving Session...' })).toBeDisabled();
    fireEvent.submit(completeForm(panel));
    expect(calls(h, 'app_enable_banking_complete_auth')).toHaveLength(2);

    await act(async () => {
      completes[1].resolve({ accounts_authorized: 1 });
    });
    expect(queryPanel()).not.toBeInTheDocument();
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it.each([
    { by: 'opening Robinhood OAuth', act: () => fireEvent.click(screen.getByRole('button', { name: 'Authorize Robinhood OAuth for Synthetic Robinhood' })) },
    { by: 'opening Plaid Link', act: () => fireEvent.click(screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic Plaid Bank' })) },
    { by: 'opening the sync helper', act: () => fireEvent.click(screen.getByRole('button', { name: 'Browser Sync for Synthetic Portal' })) },
    { by: 'opening a delete confirmation', act: () => fireEvent.click(screen.getByRole('button', { name: 'Delete Synthetic Plaid Bank' })) },
    { by: 'editing an institution', act: () => fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Plaid Bank' })) },
    { by: 'opening it for another institution', act: () => fireEvent.click(screen.getByRole('button', { name: 'Renew SCA for Synthetic EU Bank' })) },
  ])('drops a pending Step 2 after $by', async ({ act: other }) => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? complete.promise : {}), {
      canMessage: false,
    });
    const panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));

    other();
    const stillOpen = queryPanel();
    if (stillOpen) {
      expect(within(stillOpen).getByRole('heading', { level: 4 })).toHaveTextContent('Synthetic EU Bank');
    }
    await act(async () => {
      complete.resolve({ accounts_authorized: 1 });
    });
    expect(screen.queryByText(SUCCESS_RE)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
    if (stillOpen) {
      expect(within(stillOpen).getByRole('button', { name: '2. Complete Authorization' })).not.toBeDisabled();
    }
  });

  it('a data-mode change closes the panel and drops a pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));
    act(() => h.setMode('demo'));
    expect(queryPanel()).not.toBeInTheDocument();
    await act(async () => {
      complete.resolve({ accounts_authorized: 1 });
    });
    expect(screen.queryByText(SUCCESS_RE)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('drops a pending Step 2 if ConnectionsTab unmounts before it settles', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_enable_banking_complete_auth' ? complete.promise : {}));
    const panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));
    h.unmount();
    await act(async () => {
      complete.resolve({ accounts_authorized: 1 });
    });
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('an in-flight delete closes a reopened panel for its own institution but not for another', async () => {
    const dels = [deferred<Record<string, unknown>>(), deferred<Record<string, unknown>>()];
    let n = 0;
    renderTab(async (name) => (name === 'app_delete_institution' ? dels[n++].promise : {}));
    const confirmDelete = (name: string) => {
      fireEvent.click(screen.getByRole('button', { name: `Delete ${name}` }));
      const region = screen.getByRole('region', { name: 'Confirm Institution Deletion' });
      fireEvent.click(within(region).getByRole('button', { name: 'Confirm Delete' }));
    };

    confirmDelete('Synthetic French Bank');
    openPanel('Synthetic French Bank');
    await act(async () => {
      dels[0].resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(queryPanel()).not.toBeInTheDocument();

    confirmDelete('Synthetic Plaid Bank');
    openPanel('Synthetic French Bank');
    await act(async () => {
      dels[1].resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(queryPanel()).toBeInTheDocument();
  });

  it('a backup restore closes the panel and drops its pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name, args) => {
      if (name === 'app_enable_banking_complete_auth') return complete.promise;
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
      return {};
    });
    const panel = openPanel();
    pasteCallback(panel);
    fireEvent.submit(completeForm(panel));

    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    await screen.findByLabelText('Backup Inspection Preview');
    fireEvent.click(screen.getByRole('button', { name: /Restore Full Backup/i }));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Confirm & Restore Database/i }));
    });
    await waitFor(() => expect(calls(h, 'app_import_backup')).toHaveLength(1));
    await waitFor(() => expect(queryPanel()).not.toBeInTheDocument());
    const refreshesAfterImport = h.onRefresh.mock.calls.length;

    await act(async () => {
      complete.resolve({ accounts_authorized: 1 });
    });
    expect(screen.queryByText(SUCCESS_RE)).not.toBeInTheDocument();
    expect(h.onRefresh).toHaveBeenCalledTimes(refreshesAfterImport);
  });

  it.each([
    { other: 'Robinhood', open: 'Authorize Robinhood OAuth for Synthetic Robinhood', region: 'Robinhood Official MCP OAuth Authorization' },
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
