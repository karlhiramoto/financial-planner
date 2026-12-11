/**
 * Characterization tests for the Connections tab's inline Plaid Hosted Link panel, complementing
 * PlaidLink.test.tsx: environment and Update Mode defaults, Step 1/Step 2 payloads, busy and
 * cross-step guards, the Environment/Update Mode controls, success/failure feedback, late
 * responses dropped after close, a panel switch, a data-mode change, unmount, a removed
 * institution, Edit, an in-flight delete, or a backup restore, and mutual exclusion with the
 * other inline panels. ConnectionsTab is rendered directly so each test controls the bridge,
 * `onRefresh`, and the connections payload.
 */
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { ConnectionsTab } from '../components/ConnectionsTab';
import type { ConnectionsPayload, HostBridge, InstitutionItem } from '../types';
import { BACKUP_FILE, INSPECTION, deferred, makeBridge, makeConnections, makeInstitution } from './fixtures';

const REGION = 'Plaid Hosted Link Authorization';

interface PayloadOptions {
  dataMode?: 'demo' | 'live';
  linkedHasCreds?: boolean;
  linkedEnv?: 'production' | 'sandbox';
  dropLinked?: boolean;
}

function connectionsFor({
  dataMode = 'live',
  linkedHasCreds = true,
  linkedEnv = 'production',
  dropLinked = false,
}: PayloadOptions = {}): ConnectionsPayload {
  const institutions: InstitutionItem[] = [
    makeInstitution({
      id: 'synthetic_plaid_new',
      name: 'Synthetic New Bank',
      connector_type: 'plaid',
      country_group: 'ca',
      config: { environment: '  SandBox ' },
    }),
    makeInstitution({ id: 'synthetic_plaid_other', name: 'Synthetic Other Bank', connector_type: 'plaid' }),
    makeInstitution({ id: 'synthetic_eb', name: 'Synthetic EU Bank', connector_type: 'enable_banking', country_group: 'ES' }),
    makeInstitution({ id: 'synthetic_rh', name: 'Synthetic Robinhood', connector_type: 'robinhood_mcp' }),
    makeInstitution({ id: 'synthetic_portal', name: 'Synthetic Portal', connector_type: 'browser_fallback' }),
  ];
  if (!dropLinked) {
    institutions.unshift(
      makeInstitution({
        id: 'synthetic_plaid_linked',
        name: 'Synthetic Linked Bank',
        connector_type: 'plaid',
        has_credentials: linkedHasCreds,
        config: { environment: linkedEnv },
      }),
    );
  }
  return makeConnections({ data_mode: dataMode, institutions, backups: [BACKUP_FILE] });
}

type ToolHandler = (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>;

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  onRefresh: ReturnType<typeof vi.fn>;
  setPayload: (opts: PayloadOptions) => void;
  unmount: () => void;
}

function renderTab(
  handler: ToolHandler,
  bridgeOverrides: Partial<HostBridge> = {},
  initialPayload: PayloadOptions = {},
): Harness {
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
  const { rerender, unmount } = render(tab(connectionsFor(initialPayload)));
  return { callServerTool, onRefresh, setPayload: (opts) => rerender(tab(connectionsFor(opts))), unmount };
}

function calls(h: Harness, tool: string): unknown[][] {
  return h.callServerTool.mock.calls.filter(([n]) => n === tool);
}

function openNew(): HTMLElement {
  fireEvent.click(screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic New Bank' }));
  return screen.getByRole('region', { name: REGION });
}

function openLinked(): HTMLElement {
  fireEvent.click(screen.getByRole('button', { name: 'Repair or re-link Plaid Link for Synthetic Linked Bank' }));
  return screen.getByRole('region', { name: REGION });
}

function queryPanel(): HTMLElement | null {
  return screen.queryByRole('region', { name: REGION });
}

function envSelect(panel: HTMLElement): HTMLSelectElement {
  return within(panel).getByLabelText('Plaid Link Environment') as HTMLSelectElement;
}

function repairBox(panel: HTMLElement): HTMLInputElement {
  return within(panel).getByRole('checkbox', { name: /Repair Login \(Update Mode/ }) as HTMLInputElement;
}

function tokenInput(panel: HTMLElement): HTMLInputElement {
  return within(panel).getByLabelText('Optional Manual Plaid Public Token') as HTMLInputElement;
}

function startForm(panel: HTMLElement): HTMLFormElement {
  return envSelect(panel).closest('form') as HTMLFormElement;
}

function completeForm(panel: HTMLElement): HTMLFormElement {
  return tokenInput(panel).closest('form') as HTMLFormElement;
}

const LINK = {
  hosted_link_url: 'https://secure.plaid.com/hl/synthetic-link',
  environment: 'sandbox',
  update_mode: false,
  expiration: '2026-12-11T12:00:00Z',
  optional_products_skipped: false,
};

describe('ConnectionsTab Plaid Hosted Link panel', () => {
  it('opens a new institution in its trimmed configured environment without Update Mode, and focuses the heading', async () => {
    renderTab(async () => ({}));
    const panel = openNew();
    const heading = within(panel).getByRole('heading', { level: 4 });
    expect(heading).toHaveTextContent('Plaid Hosted Link (Read-Only): Synthetic New Bank (synthetic_plaid_new)');
    await waitFor(() => expect(document.activeElement).toBe(heading));
    expect(envSelect(panel)).toHaveValue('sandbox');
    expect(within(panel).queryByRole('checkbox')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '2. Complete Link' })).toBeInTheDocument();
    expect(tokenInput(panel)).not.toBeDisabled();
    expect(tokenInput(panel)).toHaveAttribute(
      'placeholder',
      'Optional: leave blank for Hosted Link (or paste manual public-sandbox-... token)',
    );
  });

  it('opens a linked institution in Update Mode with the manual token disabled, and switching rows resets the token, link and environment', async () => {
    renderTab(async (name) => (name === 'app_plaid_start_link' ? LINK : {}));
    let panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-draft' } });
    fireEvent.click(screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic Other Bank' }));
    expect(tokenInput(panel)).toHaveValue('');
    expect(envSelect(panel)).toHaveValue('production');

    panel = openNew();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();

    panel = openLinked();
    expect(within(panel).getByRole('heading', { level: 4 })).toHaveTextContent('Synthetic Linked Bank');
    expect(envSelect(panel)).toHaveValue('production');
    expect(repairBox(panel)).toBeChecked();
    expect(tokenInput(panel)).toBeDisabled();
    expect(tokenInput(panel)).toHaveValue('');
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();
    expect(within(panel).getByRole('button', { name: '1. Generate Repair Link' })).toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '2. Complete Repair' })).toBeInTheDocument();
  });

  it('Step 1 sends the environment and Update Mode, locks both steps while pending, and shows the link', async () => {
    const start = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_start_link' ? start.promise : {}));
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-typed' } });

    fireEvent.click(within(panel).getByRole('button', { name: '1. Generate Plaid Link' }));
    expect(calls(h, 'app_plaid_start_link')).toEqual([
      ['app_plaid_start_link', { institution_id: 'synthetic_plaid_new', environment: 'sandbox', update_mode: false }],
    ]);
    expect(within(panel).getByRole('button', { name: 'Creating Link...' })).toBeDisabled();
    expect(within(panel).getByRole('button', { name: '2. Complete Link' })).toBeDisabled();
    expect(envSelect(panel)).toBeDisabled();
    expect(tokenInput(panel)).toBeDisabled();
    expect(envSelect(panel).closest('[aria-busy]')).toHaveAttribute('aria-busy', 'true');
    fireEvent.submit(startForm(panel));
    fireEvent.submit(completeForm(panel));
    expect(calls(h, 'app_plaid_start_link')).toHaveLength(1);
    expect(calls(h, 'app_plaid_complete_link')).toHaveLength(0);

    await act(async () => {
      start.resolve({ ...LINK, optional_products_skipped: true });
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);
    expect(tokenInput(panel)).toHaveValue('');
    expect(panel).toHaveTextContent('(Link expires 2026-12-11T12:00:00Z.)');
    const status = within(panel).getByText(/^Plaid Hosted Link ready \(sandbox\)\./);
    expect(status).toHaveTextContent('Optional investments/liabilities products were not enabled');
    expect(status).toHaveTextContent('then click "2. Complete Link" below.');
    expect(status.closest('[role="status"]')).not.toBeNull();
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).not.toBeDisabled();
    expect(envSelect(panel).closest('[aria-busy]')).toBeNull();
  });

  it('Step 1 in Update Mode asks for a repair link and labels Step 2 from the server response', async () => {
    const h = renderTab(async (name) =>
      name === 'app_plaid_start_link' ? { ...LINK, environment: '', update_mode: true, expiration: null } : {},
    );
    const panel = openLinked();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(calls(h, 'app_plaid_start_link')[0][1]).toEqual({
      institution_id: 'synthetic_plaid_linked',
      environment: 'production',
      update_mode: true,
    });
    const status = within(panel).getByText(/^Plaid Update Mode link ready \(production\)/);
    expect(status).toHaveTextContent('then click "2. Complete Repair" below.');
    expect(panel).not.toHaveTextContent('Link expires');
    expect(within(panel).getByRole('button', { name: '2. Complete Repair' })).toBeInTheDocument();
  });

  it('Step 1 reports a missing hosted_link_url and clears an earlier link', async () => {
    let n = 0;
    renderTab(async (name) => {
      if (name !== 'app_plaid_start_link') return {};
      n += 1;
      return n === 1 ? LINK : { hosted_link_url: '   ' };
    });
    const panel = openNew();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).getByRole('alert')).toHaveTextContent(
      'Could not start Plaid Link: server returned an incomplete response (missing hosted_link_url).',
    );
  });

  it('changing the environment clears the link and feedback, and leaving the linked environment turns off Update Mode', async () => {
    renderTab(async (name) => (name === 'app_plaid_start_link' ? { ...LINK, environment: 'production' } : {}));
    const panel = openLinked();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();

    fireEvent.change(envSelect(panel), { target: { value: 'sandbox' } });
    expect(envSelect(panel)).toHaveValue('sandbox');
    expect(repairBox(panel)).not.toBeChecked();
    expect(tokenInput(panel)).not.toBeDisabled();
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();

    // Back to the linked environment keeps Update Mode off
    fireEvent.change(envSelect(panel), { target: { value: 'production' } });
    expect(repairBox(panel)).not.toBeChecked();
  });

  it('turning Update Mode on restores the linked environment and clears an existing link, feedback and manual token; off keeps the environment', async () => {
    renderTab(
      async (name) => (name === 'app_plaid_start_link' ? { ...LINK, environment: 'production' } : {}),
      {},
      { linkedEnv: 'sandbox' },
    );
    const panel = openLinked();
    expect(envSelect(panel)).toHaveValue('sandbox');
    expect(repairBox(panel)).toBeChecked();

    // Selecting the already-linked environment keeps Update Mode on
    fireEvent.change(envSelect(panel), { target: { value: 'sandbox' } });
    expect(repairBox(panel)).toBeChecked();

    // Turning Update Mode off preserves the non-default linked environment ('sandbox')
    fireEvent.click(repairBox(panel));
    expect(repairBox(panel)).not.toBeChecked();
    expect(envSelect(panel)).toHaveValue('sandbox');

    // Generate a link in production and enter a manual token, then re-enable Update Mode
    fireEvent.change(envSelect(panel), { target: { value: 'production' } });
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);
    expect(within(panel).getByText(/^Plaid Hosted Link ready \(production\)/)).toBeInTheDocument();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-production-manual' } });

    fireEvent.click(repairBox(panel));
    expect(repairBox(panel)).toBeChecked();
    expect(envSelect(panel)).toHaveValue('sandbox');
    expect(tokenInput(panel)).toHaveValue('');
    expect(tokenInput(panel)).toBeDisabled();
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();
  });

  it('ignores Environment and Update Mode change events while Step 1 is pending so the in-flight request settles cleanly', async () => {
    const start = deferred<Record<string, unknown>>();
    renderTab(async (name) => (name === 'app_plaid_start_link' ? start.promise : {}));
    const panel = openLinked();
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('button', { name: 'Creating Link...' })).toBeDisabled();

    fireEvent.change(envSelect(panel), { target: { value: 'sandbox' } });
    fireEvent.click(repairBox(panel));
    expect(envSelect(panel)).toHaveValue('production');
    expect(repairBox(panel)).toBeChecked();

    await act(async () => {
      start.resolve({ ...LINK, environment: 'production', update_mode: true });
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);
    expect(within(panel).getByRole('button', { name: '1. Generate Repair Link' })).not.toBeDisabled();
  });

  it('Step 2 without a link asks for Step 1 first, with the message matching the mode', () => {
    const h = renderTab(async () => ({}));
    let panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: '   ' } });
    fireEvent.submit(completeForm(panel));
    expect(within(panel).getByRole('alert')).toHaveTextContent(
      'Generate a Plaid Hosted Link in Step 1 first (or enter a manual public_token below).',
    );

    panel = openLinked();
    fireEvent.submit(completeForm(panel));
    expect(within(panel).getByRole('alert')).toHaveTextContent('Generate a Plaid Repair Link in Step 1 first.');
    expect(calls(h, 'app_plaid_complete_link')).toHaveLength(0);
  });

  it('Step 2 sends a trimmed manual token, shows busy state, and on success reports the bank, accounts and country', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_complete_link' ? complete.promise : {}));
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: '  public-sandbox-abc  ' } });
    fireEvent.click(within(panel).getByRole('button', { name: '2. Complete Link' }));
    expect(calls(h, 'app_plaid_complete_link')).toEqual([
      ['app_plaid_complete_link', { institution_id: 'synthetic_plaid_new', public_token: 'public-sandbox-abc' }],
    ]);
    expect(within(panel).getByRole('button', { name: 'Completing Link...' })).toBeDisabled();
    expect(envSelect(panel).closest('[aria-busy]')).toHaveAttribute('aria-busy', 'true');
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).toBeDisabled();
    fireEvent.submit(completeForm(panel));
    fireEvent.submit(startForm(panel));
    expect(calls(h, 'app_plaid_complete_link')).toHaveLength(1);
    expect(calls(h, 'app_plaid_start_link')).toHaveLength(0);

    await act(async () => {
      complete.resolve({ update_mode: false, plaid_institution_name: 'Synthetic Plaid Name', accounts_linked: 3 });
    });
    expect(queryPanel()).not.toBeInTheDocument();
    const fb = screen.getByText(
      "Linked 'Synthetic New Bank' (Synthetic Plaid Name) via Plaid (3 account(s)). Access token stored securely in OS " +
        'Keyring. Connect your matching VPN (if enabled) and click Sync CA.',
    );
    expect(fb).toHaveAttribute('role', 'status');
    expect(h.onRefresh).toHaveBeenCalledTimes(1);
  });

  it('Step 2 after a Hosted Link sends a null token; an Update Mode success reports the repair', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_plaid_start_link') return { ...LINK, environment: 'production', update_mode: true };
      if (name === 'app_plaid_complete_link') return { update_mode: true, accounts_linked: 0 };
      return {};
    });
    const panel = openLinked();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(calls(h, 'app_plaid_complete_link')[0][1]).toEqual({
      institution_id: 'synthetic_plaid_linked',
      public_token: null,
    });
    expect(queryPanel()).not.toBeInTheDocument();
    expect(
      screen.getByText(
        "Repaired Plaid login for 'Synthetic Linked Bank' in Update Mode (existing access_token preserved; no Trial " +
          'slot consumed). Click Sync US to refresh.',
      ),
    ).toBeInTheDocument();
  });

  it('Step 2 success moves focus to the tab banner (when a banner is already showing)', async () => {
    renderTab(async (name) => {
      if (name === 'app_plaid_complete_link') return { update_mode: false, accounts_linked: 0 };
      if (name === 'app_add_gdrive_folder') throw new Error('Folder not shared');
      return {};
    });
    // The success focus is queued before React renders a new banner, so it only lands when a tab
    // banner is already showing (pre-existing behaviour). Show one first via a failed Drive link.
    fireEvent.change(screen.getByLabelText('Google Drive folder URL or ID'), { target: { value: 'DEMO_FOLDER_P' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));
    });
    expect(screen.getByRole('alert')).toHaveTextContent('Could not link Drive folder: Folder not shared');

    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-f' } });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    const fb = screen.getByText(/^Linked 'Synthetic New Bank' via Plaid\. Access token stored securely/);
    expect(fb).toHaveAttribute('role', 'status');
    await waitFor(() => expect(document.activeElement).toBe(fb));
  });

  it('Step 2 failure keeps the panel, the token and the link, shows an alert, and does not refresh', async () => {
    const h = renderTab(async (name) => {
      if (name === 'app_plaid_start_link') return LINK;
      if (name === 'app_plaid_complete_link') throw new Error('ITEM_LOGIN_REQUIRED');
      return {};
    });
    const panel = openNew();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);

    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-bad' } });
    await act(async () => {
      fireEvent.submit(completeForm(panel));
    });
    expect(within(panel).getByRole('alert')).toHaveTextContent('Could not complete Plaid Link: ITEM_LOGIN_REQUIRED');
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);
    expect(tokenInput(panel)).toHaveValue('public-sandbox-bad');
    expect(within(panel).getByRole('button', { name: '2. Complete Link' })).not.toBeDisabled();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('drops a pending Step 2 completion when closed, restores focus, and keeps a newer Step 1 locked when a closed Step 1 settles', async () => {
    const complete = deferred<Record<string, unknown>>();
    const firstStart = deferred<Record<string, unknown>>();
    const secondStart = deferred<Record<string, unknown>>();
    let startCalls = 0;
    const h = renderTab(async (name) => {
      if (name === 'app_plaid_complete_link') return complete.promise;
      if (name === 'app_plaid_start_link') {
        startCalls += 1;
        return startCalls === 1 ? firstStart.promise : secondStart.promise;
      }
      return {};
    });
    const trigger = screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic New Bank' });
    let panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-close' } });
    fireEvent.submit(completeForm(panel));
    fireEvent.click(within(panel).getByRole('button', { name: 'Close Plaid Link panel' }));
    expect(queryPanel()).not.toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBe(trigger));

    await act(async () => {
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(queryPanel()).not.toBeInTheDocument();
    expect(screen.queryByText(/Linked 'Synthetic New Bank'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();

    // Closing while Step 1 is pending, reopening, and starting a new Step 1: stale Step 1 must not clobber or unlock it
    panel = openNew();
    fireEvent.submit(startForm(panel));
    fireEvent.click(within(panel).getByRole('button', { name: 'Close Plaid Link panel' }));
    panel = openNew();
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('button', { name: 'Creating Link...' })).toBeDisabled();

    await act(async () => {
      firstStart.reject(new Error('stale link error'));
    });
    expect(within(panel).queryByRole('alert')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: 'Creating Link...' })).toBeDisabled();
    expect(envSelect(panel).closest('[aria-busy]')).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      secondStart.resolve(LINK);
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toHaveValue(LINK.hosted_link_url);
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).not.toBeDisabled();
  });

  it('drops a Step 1 response for another institution after switching rows', async () => {
    const start = deferred<Record<string, unknown>>();
    renderTab(async (name) => (name === 'app_plaid_start_link' ? start.promise : {}));
    fireEvent.submit(startForm(openNew()));
    fireEvent.click(screen.getByRole('button', { name: 'Connect Plaid Link for Synthetic Other Bank' }));
    const panel = screen.getByRole('region', { name: REGION });
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).not.toBeDisabled();

    await act(async () => {
      start.resolve(LINK);
    });
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).not.toBeDisabled();
  });

  it('drops a Step 2 success after switching to the Robinhood panel', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_complete_link' ? complete.promise : {}));
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-x' } });
    fireEvent.submit(completeForm(panel));
    fireEvent.click(screen.getByRole('button', { name: 'Authorize Robinhood OAuth for Synthetic Robinhood' }));
    expect(queryPanel()).not.toBeInTheDocument();

    await act(async () => {
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(screen.queryByText(/Linked 'Synthetic New Bank'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('a data-mode change closes the panel and drops a pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_complete_link' ? complete.promise : {}));
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-y' } });
    fireEvent.submit(completeForm(panel));

    act(() => h.setPayload({ dataMode: 'demo' }));
    expect(queryPanel()).not.toBeInTheDocument();
    await act(async () => {
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(queryPanel()).not.toBeInTheDocument();
    expect(screen.queryByText(/Linked 'Synthetic New Bank'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('drops a pending Step 2 if ConnectionsTab unmounts before it settles', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_complete_link' ? complete.promise : {}));
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-z' } });
    fireEvent.submit(completeForm(panel));
    h.unmount();
    await act(async () => {
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('closes when its institution disappears from the payload and drops that pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_complete_link' ? complete.promise : {}));
    const panel = openLinked();
    fireEvent.click(repairBox(panel));
    fireEvent.change(tokenInput(panel), { target: { value: 'public-production-q' } });
    fireEvent.submit(completeForm(panel));

    act(() => h.setPayload({ dropLinked: true }));
    expect(queryPanel()).not.toBeInTheDocument();
    act(() => h.setPayload({}));
    expect(queryPanel()).not.toBeInTheDocument();
    await act(async () => {
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(screen.queryByText(/Linked 'Synthetic Linked Bank'/)).not.toBeInTheDocument();
    expect(h.onRefresh).not.toHaveBeenCalled();
  });

  it('turns off Update Mode and drops a pending repair link when the institution loses its credentials', async () => {
    const start = deferred<Record<string, unknown>>();
    const h = renderTab(async (name) => (name === 'app_plaid_start_link' ? start.promise : {}));
    const panel = openLinked();
    fireEvent.submit(startForm(panel));
    expect(within(panel).getByRole('button', { name: 'Creating Link...' })).toBeDisabled();

    act(() => h.setPayload({ linkedHasCreds: false }));
    expect(within(panel).queryByRole('checkbox')).not.toBeInTheDocument();
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).not.toBeDisabled();
    expect(tokenInput(panel)).not.toBeDisabled();
    // Resolve with update_mode false so only the bumped Step 1 sequence (not the Update Mode link
    // clean-up) can drop it.
    await act(async () => {
      start.resolve({ ...LINK, environment: 'production', update_mode: false });
    });
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();

    // Credentials coming back do not re-enable Update Mode on the open panel
    act(() => h.setPayload({}));
    expect(repairBox(panel)).not.toBeChecked();
    expect(within(panel).getByRole('button', { name: '1. Generate Plaid Link' })).toBeInTheDocument();
  });

  it('clears an Update Mode link when the institution loses its credentials, but keeps a new-link one', async () => {
    let n = 0;
    const h = renderTab(async (name) => {
      if (name !== 'app_plaid_start_link') return {};
      n += 1;
      return n === 1 ? { ...LINK, environment: 'production', update_mode: true } : { ...LINK, environment: 'production' };
    });
    let panel = openLinked();
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();
    act(() => h.setPayload({ linkedHasCreds: false }));
    expect(within(panel).queryByLabelText('Plaid Hosted Link URL')).not.toBeInTheDocument();
    expect(within(panel).queryByRole('status')).toBeEmptyDOMElement();

    act(() => h.setPayload({}));
    panel = openLinked();
    fireEvent.click(repairBox(panel));
    await act(async () => {
      fireEvent.submit(startForm(panel));
    });
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();
    act(() => h.setPayload({ linkedHasCreds: false }));
    expect(within(panel).getByLabelText('Plaid Hosted Link URL')).toBeInTheDocument();
    expect(within(panel).getByText(/^Plaid Hosted Link ready/)).toBeInTheDocument();
  });

  it('closes the panel when editing an institution or when an in-flight delete removes its target', async () => {
    const del = deferred<Record<string, unknown>>();
    renderTab(async (name) => (name === 'app_delete_institution' ? del.promise : {}));
    openNew();
    fireEvent.click(screen.getByRole('button', { name: 'Edit Synthetic Other Bank' }));
    expect(queryPanel()).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Delete Synthetic New Bank' }));
    const deleteRegion = screen.getByRole('region', { name: 'Confirm Institution Deletion' });
    fireEvent.click(within(deleteRegion).getByRole('button', { name: 'Confirm Delete' }));
    openNew();
    await act(async () => {
      del.resolve({ status: 'deleted', deleted_accounts: 0, warnings: [] });
    });
    expect(queryPanel()).not.toBeInTheDocument();
  });

  it('a backup restore closes the panel and drops its pending Step 2', async () => {
    const complete = deferred<Record<string, unknown>>();
    const h = renderTab(async (name, args) => {
      if (name === 'app_plaid_complete_link') return complete.promise;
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
    const panel = openNew();
    fireEvent.change(tokenInput(panel), { target: { value: 'public-sandbox-r' } });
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
      complete.resolve({ update_mode: false, accounts_linked: 1 });
    });
    expect(screen.queryByText(/Linked 'Synthetic New Bank'/)).not.toBeInTheDocument();
    expect(h.onRefresh).toHaveBeenCalledTimes(refreshesAfterImport);
  });

  it.each([
    { other: 'Enable Banking', open: 'Authorize SCA for Synthetic EU Bank', region: 'Enable Banking AIS Authorization' },
    { other: 'Robinhood', open: 'Authorize Robinhood OAuth for Synthetic Robinhood', region: 'Robinhood Official MCP OAuth Authorization' },
    { other: 'delete confirmation', open: 'Delete Synthetic Other Bank', region: 'Confirm Institution Deletion' },
    { other: 'sync helper', open: 'Browser Sync for Synthetic Portal', region: 'Browser Sync Command for Synthetic Portal' },
  ])('is mutually exclusive with the $other panel', ({ open, region }) => {
    renderTab(async () => ({}), { canMessage: false });
    fireEvent.click(screen.getByRole('button', { name: open }));
    expect(screen.getByRole('region', { name: region })).toBeInTheDocument();

    openNew();
    expect(screen.queryByRole('region', { name: region })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: open }));
    expect(screen.getByRole('region', { name: region })).toBeInTheDocument();
    expect(queryPanel()).not.toBeInTheDocument();
  });
});
