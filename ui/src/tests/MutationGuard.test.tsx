/**
 * Characterization tests for App's mutation guard: the shared availability check and the
 * current / stale / dropped decision every dashboard mutation handler makes when its server
 * response arrives (account edits, ticker categories, reclassify, allocation targets, and
 * real estate). The three editing tabs and Overview are stubbed so each test calls App's
 * handlers directly and controls when every server response resolves.
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { TabId } from '../types';
import { currentServerFields, deferred, makeBridge, makeConnections } from './fixtures';

type StubProps = Record<string, unknown>;
interface HostAppStub {
  callServerTool: { mock: { calls: unknown[][] } };
}
type Handler = (...args: unknown[]) => Promise<unknown>;

const stubs = vi.hoisted(() => ({
  props: {} as Record<string, Record<string, unknown>>,
  capabilities: { serverTools: true } as Record<string, unknown>,
  hostApp: null as HostAppStub | null,
}));

vi.mock('../components/AccountsTab', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/AccountsTab')>()),
  AccountsTab: (props: StubProps) => {
    stubs.props.accounts = props;
    return null;
  },
}));
vi.mock('../components/AllocationTab', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/AllocationTab')>()),
  AllocationTab: (props: StubProps) => {
    stubs.props.allocation = props;
    return null;
  },
}));
vi.mock('../components/RealEstateTab', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/RealEstateTab')>()),
  RealEstateTab: (props: StubProps) => {
    stubs.props.real_estate = props;
    return null;
  },
}));
vi.mock('../components/OverviewTab', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../components/OverviewTab')>()),
  OverviewTab: (props: StubProps) => {
    stubs.props.overview = props;
    return null;
  },
}));
vi.mock('@modelcontextprotocol/ext-apps', () => {
  class MockApp {
    ontoolinput?: (input: unknown) => void;
    ontoolresult?: (result: unknown) => void;
    onhostcontextchanged?: (ctx: unknown) => void;
    connect = vi.fn(async () => {});
    close = vi.fn(async () => {});
    getHostContext = vi.fn(() => ({ theme: 'light' }));
    getHostCapabilities = vi.fn(() => stubs.capabilities);
    callServerTool = vi.fn(async () => ({ structuredContent: {} }));
    sendMessage = vi.fn(async () => ({}));
    updateModelContext = vi.fn(async () => ({}));
    openLink = vi.fn(async () => ({}));
    constructor() {
      stubs.hostApp = this;
    }
  }
  return { App: MockApp, applyDocumentTheme: vi.fn(), applyHostStyleVariables: vi.fn() };
});

type EditTab = 'accounts' | 'allocation' | 'real_estate';

interface MutationCase {
  label: string;
  tab: EditTab;
  tool: string;
  unavailable: string;
  invoke: (props: StubProps) => Promise<unknown>;
}

const MUTATION_CASES: MutationCase[] = [
  {
    label: 'handleUpdateAccount',
    tab: 'accounts',
    tool: 'app_update_account',
    unavailable: 'Account editing is unavailable because host server tools are disabled.',
    invoke: (p) => (p.onUpdateAccount as Handler)({ account_id: 'synthetic_acct_1', display_name: 'Renamed' }),
  },
  {
    label: 'handleSetTickerCategory',
    tab: 'accounts',
    tool: 'app_set_ticker_category',
    unavailable: 'Category editing is unavailable because host server tools are disabled.',
    invoke: (p) => (p.onSetTickerCategory as Handler)({ ticker: 'vti', category: 'US Equity' }),
  },
  {
    label: 'handleImportTickerCategories',
    tab: 'accounts',
    tool: 'app_import_ticker_categories',
    unavailable: 'Category import is unavailable because host server tools are disabled.',
    invoke: (p) => (p.onImportTickerCategories as Handler)({ raw_text: 'VTI,US Equity' }),
  },
  {
    label: 'handleReclassifyHoldings',
    tab: 'allocation',
    tool: 'app_reclassify_holdings',
    unavailable: 'Auto-categorize is unavailable because host server tools are disabled.',
    invoke: (p) => (p.onReclassifyHoldings as Handler)(),
  },
  {
    label: 'handleSaveAllocationTargets',
    tab: 'allocation',
    tool: 'app_save_profile_settings',
    unavailable: 'Saving allocation targets is unavailable because host server tools are disabled.',
    invoke: (p) =>
      (p.onSaveAllocationTargets as Handler)([
        {
          category: 'US Equity',
          target_pct: 100,
          drift_band_abs_pct: 5,
          drift_band_rel_pct: 25,
          preferred_ticker: null,
        },
      ]),
  },
  {
    label: 'handleRealEstateMutation',
    tab: 'real_estate',
    tool: 'app_upsert_property',
    unavailable: 'Real estate editing is unavailable because host server tools are disabled.',
    invoke: (p) => (p.onMutateRealEstate as Handler)('app_upsert_property', { payload: { id: 'synthetic_prop_1' } }),
  },
];

/** The tab payload key and stub prop that carry each editing tab's data. */
const TAB_DATA: Record<EditTab | 'overview', { key: string; prop: string }> = {
  accounts: { key: 'accounts_overview', prop: 'overview' },
  allocation: { key: 'rebalancing', prop: 'rebalancing' },
  real_estate: { key: 'real_estate', prop: 'realEstate' },
  overview: { key: 'net_worth', prop: 'netWorth' },
};

function tabPayload(tab: EditTab | 'overview', marker: string, period = 'TTM'): Record<string, unknown> {
  if (tab === 'allocation') return { marker, contribution_usd: 0, mode: 'cash_only' };
  if (tab === 'real_estate') return { marker, period };
  return { marker };
}

/** The marker of the data the stubbed tab is currently rendering. */
function shownMarker(tab: EditTab | 'overview'): unknown {
  const data = stubs.props[tab]?.[TAB_DATA[tab].prop] as { marker?: unknown } | null | undefined;
  return data?.marker;
}

interface DashboardFetch {
  tab: string;
  currency: unknown;
  period: unknown;
}

interface Harness {
  callServerTool: ReturnType<typeof vi.fn>;
  fetches: DashboardFetch[];
  pending: Array<ReturnType<typeof deferred<Record<string, unknown>>>>;
  pendingFetches: Array<ReturnType<typeof deferred<Record<string, unknown>>>>;
  unmount: () => void;
}

function fetchCount(h: Harness, tab: string, currency?: string): number {
  return h.fetches.filter((f) => f.tab === tab && (currency === undefined || f.currency === currency)).length;
}

function assertHandlerReturn(c: MutationCase, resolved: unknown, rawResponse: Record<string, unknown>): void {
  if (c.label === 'handleRealEstateMutation') {
    expect(resolved).toBe(rawResponse);
  } else if (c.label === 'handleSetTickerCategory') {
    expect(resolved).toMatchObject({ normalized_ticker: 'VTI', category: 'US Equity', holdings_updated: 0 });
  } else if (c.label === 'handleImportTickerCategories') {
    expect(resolved).toMatchObject({
      imported_count: 0,
      holdings_updated: 0,
      skipped_rows: 0,
      warnings: [],
      reclassified_count: 0,
    });
  } else if (c.label === 'handleReclassifyHoldings') {
    expect(resolved).toMatchObject({ updated_count: 0, unchanged_count: 0, locked_count: 0, changes: [] });
  } else {
    expect(resolved).toBeUndefined();
  }
}

function renderOn(c: MutationCase, options: { deferFetches?: boolean } = {}): Harness {
  stubs.props = {};
  const fetches: DashboardFetch[] = [];
  const pending: Harness['pending'] = [];
  const pendingFetches: Harness['pendingFetches'] = [];
  let mode: 'demo' | 'live' = 'live';
  const callServerTool = vi.fn(async (name: string, args: Record<string, unknown> = {}) => {
    if (name === c.tool) {
      const d = deferred<Record<string, unknown>>();
      pending.push(d);
      return d.promise;
    }
    if (name === 'load_demo_data') {
      mode = 'demo';
      return { status: 'ok', data_mode: 'demo' };
    }
    if (name === 'app_get_dashboard_state') {
      const tab = String(args.tab);
      const filters = args.filters as { period?: string } | undefined;
      fetches.push({ tab, currency: args.currency, period: filters?.period });
      if (options.deferFetches) {
        const d = deferred<Record<string, unknown>>();
        pendingFetches.push(d);
        return d.promise;
      }
      const marker = `fetch:${tab}:${String(args.currency)}:${fetches.length}`;
      const base = { tab, currency: args.currency, data_mode: mode, ...currentServerFields() };
      if (tab === 'connections') return { ...base, connections: makeConnections({ data_mode: mode }) };
      if (tab === 'accounts' || tab === 'allocation' || tab === 'real_estate' || tab === 'overview') {
        return { ...base, [TAB_DATA[tab].key]: tabPayload(tab, marker, filters?.period ?? 'TTM') };
      }
      return base;
    }
    return {};
  });

  const { unmount } = render(
    <App
      testBridge={makeBridge({ callServerTool })}
      initialState={{
        active_tab: c.tab,
        data_mode: 'live',
        currency: 'USD',
        [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'initial'),
        connections: makeConnections(),
      }}
    />,
  );
  return { callServerTool, fetches, pending, pendingFetches, unmount };
}

/** Calls the handler and waits for its server call; `done` settles when the handler returns. */
async function startMutation(c: MutationCase, h: Harness): Promise<{ done: Promise<unknown> }> {
  await waitFor(() => expect(stubs.props[c.tab]).toBeDefined());
  const before = h.pending.length;
  let result!: Promise<unknown>;
  act(() => {
    result = c.invoke(stubs.props[c.tab]);
  });
  await waitFor(() => expect(h.pending.length).toBe(before + 1));
  return { done: result };
}

/** Lets every queued response handler and the fetches it starts finish. */
async function settle(): Promise<void> {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

async function selectTab(name: RegExp): Promise<void> {
  await act(async () => {
    fireEvent.click(screen.getByRole('tab', { name }));
  });
}

describe.each(MUTATION_CASES)('App mutation guard: $label', (c) => {
  it('sends the expected request arguments and applies a current response without refetching', async () => {
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    const args = h.callServerTool.mock.calls.find(([n]) => n === c.tool)?.[1] as Record<string, unknown>;
    if (c.tool === 'app_save_profile_settings') {
      expect(args.section).toBe('allocation_targets');
      expect(args.payload).toMatchObject({
        targets: expect.any(Array),
        allocation_filters: { contribution_usd: 0, mode: 'cash_only' },
      });
    } else {
      expect(args.currency).toBe('USD');
    }
    if (c.tab === 'real_estate') expect(args.period).toBe('TTM');

    const fetchesBefore = h.fetches.length;
    const rawResponse = { [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'mutation') };
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await result;
    });
    await settle();
    assertHandlerReturn(c, resolved, rawResponse);
    expect(shownMarker(c.tab)).toBe('mutation');
    expect(h.fetches.length).toBe(fetchesBefore);
  });

  it('cancels an in-flight manual refresh before starting the mutation', async () => {
    const h = renderOn(c, { deferFetches: true });
    fireEvent.click(screen.getByRole('button', { name: /^Refresh .* data$/ }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /^Refreshing .* data$/ })).toHaveAttribute('aria-busy', 'true');
      expect(h.pendingFetches).toHaveLength(1);
    });

    const { done: result } = await startMutation(c, h);
    expect(screen.getByRole('button', { name: /^Refresh .* data$/ })).toHaveAttribute('aria-busy', 'false');

    const rawResponse = { [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'mutation') };
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      await result;
    });
    await act(async () => {
      h.pendingFetches[0].resolve({
        tab: c.tab,
        currency: 'USD',
        data_mode: 'live',
        ...currentServerFields(),
        [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'superseded-refresh'),
      });
    });
    await settle();
    expect(shownMarker(c.tab)).toBe('mutation');
    expect(screen.getByRole('button', { name: /^Refresh .* data$/ })).toHaveAttribute('aria-busy', 'false');
  });

  it('refetches the active tab when a current response omits its payload', async () => {
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    const before = fetchCount(h, c.tab, 'USD');
    const rawResponse: Record<string, unknown> = {};
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await result;
    });
    assertHandlerReturn(c, resolved, rawResponse);
    await waitFor(() => expect(fetchCount(h, c.tab, 'USD')).toBe(before + 1));
    expect(shownMarker(c.tab)).toMatch(/^fetch:/);
  });

  it('discards a response that resolves after a currency toggle and refetches in the new currency', async () => {
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    fireEvent.click(screen.getByRole('button', { name: /^EUR/ }));
    await waitFor(() => expect(fetchCount(h, c.tab, 'EUR')).toBe(1));

    const rawResponse = { [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'stale') };
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await result;
    });
    assertHandlerReturn(c, resolved, rawResponse);
    await waitFor(() => expect(fetchCount(h, c.tab, 'EUR')).toBe(2));
    expect(shownMarker(c.tab)).toMatch(/^fetch:.*:EUR:/);
  });

  it('discards a response superseded by a newer mutation and refetches the active tab', async () => {
    const h = renderOn(c);
    const { done: first } = await startMutation(c, h);
    const { done: second } = await startMutation(c, h);
    await act(async () => {
      h.pending[1].resolve({ [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'second') });
      await second;
    });
    await settle();
    expect(shownMarker(c.tab)).toBe('second');

    const before = fetchCount(h, c.tab, 'USD');
    const rawResponse = { [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'first') };
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await first;
    });
    assertHandlerReturn(c, resolved, rawResponse);
    await waitFor(() => expect(fetchCount(h, c.tab, 'USD')).toBe(before + 1));
    expect(shownMarker(c.tab)).toMatch(/^fetch:/);
  });

  it('drops a response that resolves after a data-mode switch without refetching', async () => {
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    await selectTab(/Connections/i);
    fireEvent.click(await screen.findByRole('button', { name: /Load Isolated Demo Data/i }));
    await screen.findByText('Demo Mode (Isolated)');
    await selectTab(c.tab === 'real_estate' ? /Real Estate/i : c.tab === 'accounts' ? /Accounts/i : /Allocation/i);
    await waitFor(() => expect(shownMarker(c.tab)).toMatch(/^fetch:/));
    const shown = shownMarker(c.tab);
    const before = h.fetches.length;

    const rawResponse = { [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'dropped') };
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await result;
    });
    await settle();
    assertHandlerReturn(c, resolved, rawResponse);
    expect(shownMarker(c.tab)).toBe(shown);
    expect(h.fetches.length).toBe(before);
  });

  it('drops a response that resolves after unmount without refetching', async () => {
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    const before = h.fetches.length;
    h.unmount();

    // Missing payload would trigger a fallback refetch if !mountedRef.current were omitted.
    const rawResponse: Record<string, unknown> = {};
    let resolved: unknown;
    await act(async () => {
      h.pending[0].resolve(rawResponse);
      resolved = await result;
    });
    await settle();
    assertHandlerReturn(c, resolved, rawResponse);
    expect(h.fetches.length).toBe(before);
  });
});

describe('App mutation guard: stale-response refetch targets', () => {
  const byLabel = (label: string): MutationCase => {
    const found = MUTATION_CASES.find((m) => m.label === label);
    if (!found) throw new Error(label);
    return found;
  };

  it.each([
    { label: 'handleUpdateAccount', switchTo: 'overview' as TabId, tabName: /Overview/i, refetch: true },
    { label: 'handleUpdateAccount', switchTo: 'allocation' as TabId, tabName: /Allocation/i, refetch: false },
    { label: 'handleSetTickerCategory', switchTo: 'allocation' as TabId, tabName: /Allocation/i, refetch: true },
    { label: 'handleSetTickerCategory', switchTo: 'overview' as TabId, tabName: /Overview/i, refetch: false },
    { label: 'handleSaveAllocationTargets', switchTo: 'accounts' as TabId, tabName: /Accounts/i, refetch: true },
    { label: 'handleRealEstateMutation', switchTo: 'overview' as TabId, tabName: /Overview/i, refetch: true },
    { label: 'handleRealEstateMutation', switchTo: 'accounts' as TabId, tabName: /Accounts/i, refetch: false },
  ])('$label stale after switching to $switchTo refetches it: $refetch', async ({ label, switchTo, tabName, refetch }) => {
    const c = byLabel(label);
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    await selectTab(tabName);
    await waitFor(() => expect(fetchCount(h, switchTo)).toBe(1));

    await act(async () => {
      h.pending[0].resolve({ [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'stale') });
      await result;
    });
    await settle();
    expect(fetchCount(h, switchTo)).toBe(refetch ? 2 : 1);
  });

  it('handleUpdateAccount treats a request currency that differs from the display currency as stale', async () => {
    const c = byLabel('handleUpdateAccount');
    const h = renderOn(c);
    await waitFor(() => expect(stubs.props.accounts).toBeDefined());
    let result!: Promise<unknown>;
    act(() => {
      result = (stubs.props.accounts.onUpdateAccount as Handler)({
        account_id: 'synthetic_acct_1',
        currency: 'EUR',
      });
    });
    await waitFor(() => expect(h.pending.length).toBe(1));
    expect(h.callServerTool.mock.calls.find(([n]) => n === c.tool)?.[1]).toMatchObject({ currency: 'EUR' });

    await act(async () => {
      h.pending[0].resolve({ accounts_overview: { marker: 'eur-edit' } });
      await result;
    });
    await waitFor(() => expect(fetchCount(h, 'accounts', 'USD')).toBe(1));
    expect(shownMarker('accounts')).toMatch(/^fetch:accounts:USD:/);
  });

  it('handleRealEstateMutation discards a response that resolves after a period change', async () => {
    const c = byLabel('handleRealEstateMutation');
    const h = renderOn(c);
    const { done: result } = await startMutation(c, h);
    // onDataUpdated changes the period without a fetch, so only the period check can mark
    // the in-flight response stale (a fetch would also advance the request sequence).
    act(() => {
      (stubs.props.real_estate.onDataUpdated as (re: unknown) => void)(tabPayload('real_estate', 'tab-update', '2025'));
    });
    await waitFor(() => expect(stubs.props.real_estate.period).toBe('2025'));
    expect(h.fetches.filter((f) => f.tab === 'real_estate').length).toBe(0);

    await act(async () => {
      h.pending[0].resolve({ real_estate: tabPayload('real_estate', 'stale', 'TTM') });
      await result;
    });
    await waitFor(() => expect(h.fetches.filter((f) => f.period === '2025').length).toBe(1));
    expect(shownMarker('real_estate')).toMatch(/^fetch:real_estate:/);
    expect(stubs.props.real_estate.period).toBe('2025');
  });
});

describe('App mutation guard: server tools unavailable', () => {
  it.each(MUTATION_CASES)('$label rejects with its own message and calls no tool', async (c) => {
    stubs.props = {};
    stubs.hostApp = null;
    stubs.capabilities = { serverTools: false };
    try {
      render(
        <App
          initialState={{
            active_tab: c.tab,
            data_mode: 'live',
            currency: 'USD',
            [TAB_DATA[c.tab].key]: tabPayload(c.tab, 'initial'),
            connections: makeConnections(),
          }}
        />,
      );
      // Wait for the host connection so the rejection comes from the server-tools half of the check.
      await screen.findByText('Refresh unavailable: host server tools disabled.');
      expect(stubs.props[c.tab]?.canEdit).toBe(false);
      await expect(c.invoke(stubs.props[c.tab])).rejects.toThrow(c.unavailable);
      const hostApp = stubs.hostApp as HostAppStub | null;
      expect(hostApp).not.toBeNull();
      const calls: unknown[][] = hostApp?.callServerTool.mock.calls ?? [];
      expect(calls.some(([req]) => (req as { name?: string }).name === c.tool)).toBe(false);
    } finally {
      stubs.capabilities = { serverTools: true };
    }
  });
});
