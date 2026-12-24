import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { NetWorthSummary, PortfolioPerformance } from '../types';

interface MockMcpAppInstance {
  ontoolinput?: (input: unknown) => void;
  ontoolresult?: (result: unknown) => void;
  onhostcontextchanged?: (ctx: unknown) => void;
  connect: ReturnType<typeof vi.fn>;
  close: ReturnType<typeof vi.fn>;
  getHostContext: ReturnType<typeof vi.fn>;
  getHostCapabilities: ReturnType<typeof vi.fn>;
  callServerTool: ReturnType<typeof vi.fn>;
  sendMessage: ReturnType<typeof vi.fn>;
  updateModelContext: ReturnType<typeof vi.fn>;
  openLink: ReturnType<typeof vi.fn>;
  requestDisplayMode: ReturnType<typeof vi.fn>;
  appCapabilities: unknown;
}

const mockState: {
  lastInstance: MockMcpAppInstance | null;
  connectImpl: () => Promise<void>;
  capabilities: Record<string, unknown>;
  hostContext: Record<string, unknown>;
  callServerToolImpl: (req: { name: string; arguments?: Record<string, unknown> }) => Promise<unknown>;
} = {
  lastInstance: null,
  connectImpl: async () => {},
  capabilities: { message: true, updateModelContext: true, openLinks: true, serverTools: true },
  hostContext: { theme: 'light' },
  callServerToolImpl: async () => ({ structuredContent: {} }),
};

vi.mock('@modelcontextprotocol/ext-apps', () => {
  class MockApp implements MockMcpAppInstance {
    ontoolinput?: (input: unknown) => void;
    ontoolresult?: (result: unknown) => void;
    onhostcontextchanged?: (ctx: unknown) => void;
    connect = vi.fn(() => mockState.connectImpl());
    close = vi.fn(async () => {});
    getHostContext = vi.fn(() => mockState.hostContext);
    getHostCapabilities = vi.fn(() => mockState.capabilities);
    callServerTool = vi.fn((req: { name: string; arguments?: Record<string, unknown> }) =>
      mockState.callServerToolImpl(req),
    );
    sendMessage = vi.fn(async () => ({}));
    updateModelContext = vi.fn(async () => ({}));
    openLink = vi.fn(async () => ({}));
    requestDisplayMode = vi.fn(async (req: { mode: string }) => ({ mode: req.mode }));

    constructor(
      _info: unknown,
      readonly appCapabilities: unknown,
    ) {
      mockState.lastInstance = this;
    }
  }
  return {
    App: MockApp,
    applyDocumentTheme: vi.fn(),
    applyHostStyleVariables: vi.fn(),
  };
});

import { App, EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';

const SAMPLE_NW: NetWorthSummary = {
  as_of_date: '2026-11-27',
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  totals: {
    total_usd: 1140000,
    total_eur: 1000000,
    display_total: 1140000,
    brokers_usd: 750000,
    cash_usd: 80000,
    primary_residence_net_usd: 200000,
    rental_real_estate_net_usd: 110000,
    total_debt_usd: 300000,
  },
  tax_buckets_usd: { taxable: 500000, tax_free: 250000 },
  dedup_excluded_accounts: [],
  stale_sources: [],
  history: [],
};

const SAMPLE_ANALYST: PortfolioPerformance = {
  timeframe: '1Y',
  currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  start_date: '2025-11-27',
  end_date: '2026-11-27',
  data_points: 5,
  series_frequency: 'quarterly',
  risk_free_rate_pct: 4.0,
  metrics: {
    twr_pct: 14.5,
    xirr_pct: 14.2,
    cagr_pct: 14.5,
    volatility_pct: 11.2,
    sharpe_ratio: 0.94,
    sortino_ratio: 1.48,
    max_drawdown_pct: -4.2,
    drawdown_detail: null,
  },
  benchmarks: [],
  available_benchmarks: ['^GSPC', '^NDX', '60/40'],
  growth_series: [],
  underwater_series: [],
  correlation_matrix: {},
  xray: {
    total_investable_usd: 750000,
    total_investable_eur: 657895,
    holdings_count: 6,
    weighted_expense_ratio_bps: 6.4,
    estimated_annual_fee_usd: 480,
    weighted_dividend_yield_pct: 2.15,
    estimated_annual_dividends_usd: 16125,
    currency_breakdown: [],
    geography_breakdown: [],
    sector_breakdown: [],
    asset_category_breakdown: [],
    concentration_alerts: [],
    top_holdings: [],
  },
  warnings: [],
  advisory_disclaimer: 'Analytical planning estimates only.',
};

describe('McpApp Host Bridge Payload & Lifecycle Guards', () => {
  beforeEach(() => {
    mockState.lastInstance = null;
    mockState.connectImpl = async () => {};
    mockState.capabilities = { message: true, updateModelContext: true, openLinks: true, serverTools: true };
    mockState.hostContext = { theme: 'light' };
    mockState.callServerToolImpl = async () => ({ structuredContent: { net_worth: SAMPLE_NW } });
  });

  it('flags incomplete ontoolresult payloads (e.g., stale Phase-1 server on analyst tab) and recovers via Retry', async () => {
    let resolveConnect!: () => void;
    mockState.connectImpl = () =>
      new Promise<void>((res) => {
        resolveConnect = res;
      });
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'app_get_dashboard_state' && req.arguments?.tab === 'analyst') {
        return { structuredContent: { tab: 'analyst', currency: 'USD', analyst: SAMPLE_ANALYST } };
      }
      return { structuredContent: { net_worth: SAMPLE_NW } };
    };

    render(<App />);
    const inst = mockState.lastInstance!;
    expect(inst).not.toBeNull();

    await act(async () => {
      resolveConnect();
    });
    await waitFor(() => {
      expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    });

    // Simulate open_financial_dashboard(tab="analyst") from a stale server missing `analyst`
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'analyst',
          currency: 'USD',
          data_mode: 'demo',
          net_worth: SAMPLE_NW,
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Unable to load Analyst data/i);
      expect(screen.getByRole('alert')).toHaveTextContent(/missing analyst/i);
    });
    expect(screen.queryByText(/Loading Portfolio Analyst/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Retry loading Analyst/i }));
    await waitFor(() => {
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
      expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    });
  });

  it('auto-fetches state without showing an error when prose-only ontoolresult arrives after connect with serverTools enabled', async () => {
    let resolveFallback!: (val: unknown) => void;
    let firstCall = true;
    const eurNw: NetWorthSummary = {
      ...SAMPLE_NW,
      display_currency: 'EUR',
      totals: { ...SAMPLE_NW.totals, total_usd: 1368000, total_eur: 1200000, display_total: 1200000 },
    };
    mockState.callServerToolImpl = async () => {
      if (firstCall) {
        firstCall = false;
        return new Promise((res) => {
          resolveFallback = res;
        });
      }
      return { structuredContent: { tab: 'overview', currency: 'EUR', net_worth: eurNw } };
    };

    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(inst.callServerTool).toHaveBeenCalledTimes(1);
    });

    // Prose-only ontoolresult arrives right after connect() before currency was initialized:
    // must recover via app_get_dashboard_state WITHOUT forcing default 'USD' (omits currency)
    act(() => {
      inst.ontoolresult?.({
        content: [{ type: 'text', text: 'Financial Planner opened on overview.' }],
      });
    });

    await waitFor(() => {
      expect(screen.getByText('€1,200,000')).toBeInTheDocument();
    });
    expect(inst.callServerTool).toHaveBeenLastCalledWith({
      name: 'app_get_dashboard_state',
      arguments: { tab: 'overview', filters: {} },
    });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // Resolving the superseded initial fallback later must not clobber the recovered EUR state
    await act(async () => {
      resolveFallback({ structuredContent: { tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW } });
    });
    expect(screen.getByText('€1,200,000')).toBeInTheDocument();
  });

  it('preserves unrelated action error banners across ontoolinput and complete ontoolresult, and allows dismissal', async () => {
    const emptyNw: NetWorthSummary = {
      ...SAMPLE_NW,
      totals: {
        total_usd: 0,
        total_eur: 0,
        display_total: 0,
        brokers_usd: 0,
        cash_usd: 0,
        primary_residence_net_usd: 0,
        rental_real_estate_net_usd: 0,
        total_debt_usd: 0,
      },
    };
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'load_demo_data') {
        return { isError: true, content: [{ type: 'text', text: 'Demo storage full' }] };
      }
      return { structuredContent: { tab: 'overview', currency: 'USD', data_mode: 'live', net_worth: emptyNw } };
    };

    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not load demo dataset: Demo storage full/i);
    });

    // Subsequent ontoolinput and complete ontoolresult must NOT erase the action failure banner
    act(() => {
      inst.ontoolinput?.({});
      inst.ontoolresult?.({
        structuredContent: { active_tab: 'overview', currency: 'USD', data_mode: 'live', net_worth: emptyNw },
      });
    });

    expect(screen.getByRole('alert')).toHaveTextContent(/Could not load demo dataset: Demo storage full/i);

    fireEvent.click(screen.getByRole('button', { name: /Dismiss error/i }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('hides tab-scoped payload errors when switching tabs under serverTools === false', async () => {
    mockState.capabilities = { serverTools: false };
    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(inst.connect).toHaveBeenCalledTimes(1);
    });

    // Host sends incomplete analyst tab payload (overview has net_worth, analyst is missing)
    act(() => {
      inst.ontoolresult?.({
        structuredContent: { active_tab: 'analyst', currency: 'USD', net_worth: SAMPLE_NW },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/missing analyst/i);
    });

    // Switching to Overview hides Analyst's payload alert and shows Overview cleanly
    fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByText('$1,140,000')).toBeInTheDocument();

    // Switching back to Analyst restores its payload alert
    fireEvent.click(screen.getByRole('tab', { name: /Analyst/i }));
    expect(screen.getByRole('alert')).toHaveTextContent(/missing analyst/i);
  });

  it('flags prose-only ontoolresult after connect instead of hanging on Loading', async () => {
    mockState.capabilities = { serverTools: false };
    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(inst.connect).toHaveBeenCalledTimes(1);
    });

    act(() => {
      inst.ontoolresult?.({
        content: [{ type: 'text', text: 'Financial Planner opened on overview.' }],
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Unable to load Overview data/i);
      expect(screen.getByRole('alert')).toHaveTextContent(/missing net_worth/i);
    });
    expect(screen.queryByText(/Loading Net Worth overview/i)).not.toBeInTheDocument();
    // serverTools === false hides Retry button
    expect(screen.queryByRole('button', { name: /Retry/i })).not.toBeInTheDocument();
  });

  it('recovers automatically via connect() fallback when prose-only ontoolresult arrives before connect resolves', async () => {
    let resolveConnect!: () => void;
    mockState.connectImpl = () =>
      new Promise<void>((res) => {
        resolveConnect = res;
      });
    mockState.callServerToolImpl = async () => ({
      structuredContent: { tab: 'overview', currency: 'USD', net_worth: SAMPLE_NW },
    });

    render(<App />);
    const inst = mockState.lastInstance!;

    // Empty structuredContent arrives before connect() finishes
    act(() => {
      inst.ontoolresult?.({
        content: [{ type: 'text', text: 'Financial Planner opened on overview.' }],
      });
    });

    await act(async () => {
      resolveConnect();
    });

    await waitFor(() => {
      expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('labels connect() fallback tool failures accurately and ignores stale fallback rejections after ontoolresult', async () => {
    // 1. Direct fallback tool failure shows Overview load error (NOT "Host connection failed")
    mockState.callServerToolImpl = async () => ({
      isError: true,
      content: [{ type: 'text', text: 'Ledger locked' }],
    });

    const { unmount } = render(<App />);
    await waitFor(() => {
      const alert = screen.getByRole('alert');
      expect(alert).toHaveTextContent(/Unable to load Overview data: Ledger locked/i);
      expect(alert).not.toHaveTextContent(/Host connection failed/i);
    });
    expect(screen.getByRole('button', { name: /Retry loading Overview/i })).toBeInTheDocument();
    unmount();

    // 2. Stale fallback rejection arriving AFTER ontoolresult must not clobber healthy state
    let rejectFallback!: (err: Error) => void;
    mockState.callServerToolImpl = () =>
      new Promise((_resolve, reject) => {
        rejectFallback = reject;
      });

    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(inst.callServerTool).toHaveBeenCalledTimes(1);
    });

    act(() => {
      inst.ontoolresult?.({
        structuredContent: { active_tab: 'analyst', currency: 'USD', analyst: SAMPLE_ANALYST },
      });
    });

    await waitFor(() => {
      expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    });

    await act(async () => {
      rejectFallback(new Error('Aborted fallback'));
    });

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
  });

  it('shows Host connection failed without Retry when mcpApp.connect() itself rejects', async () => {
    mockState.connectImpl = async () => {
      throw new Error('Bridge timeout');
    };

    render(<App />);

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Host connection failed: Bridge timeout/i);
    });
    expect(screen.queryByRole('button', { name: /Retry/i })).not.toBeInTheDocument();
    expect(screen.queryByText(/Loading Net Worth overview/i)).not.toBeInTheDocument();
  });

  it('marks header Refresh aria-disabled with accessible description when serverTools capability is false', async () => {
    mockState.capabilities = { serverTools: false };
    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(inst.connect).toHaveBeenCalledTimes(1);
    });

    const refreshBtn = screen.getByRole('button', { name: /Refresh Overview data/i });
    expect(refreshBtn).toHaveAttribute('aria-disabled', 'true');
    expect(refreshBtn).toHaveAccessibleDescription(/Refresh unavailable: host server tools disabled/i);
    fireEvent.click(refreshBtn);
    expect(inst.callServerTool).not.toHaveBeenCalled();
  });

  it('detects legacy pre-v2 open_financial_dashboard ontoolresult, resets dismissal after current payload, and preserves missing-tool banner across tool_result without server_app_tools', async () => {
    let mode: 'legacy' | 'current' | 'legacy_again' = 'legacy';
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'app_get_dashboard_state') {
        const tab = req.arguments?.tab ?? 'overview';
        const base: Record<string, unknown> = {
          tab,
          currency: 'USD',
          profile: { base_currency: 'USD' },
        };
        if (mode === 'current') {
          base.server_api_version = EXPECTED_SERVER_API_VERSION;
          base.server_app_tools = [...REQUIRED_APP_TOOLS];
        }
        if (tab === 'analyst') {
          base.analyst = SAMPLE_ANALYST;
        } else {
          base.net_worth = SAMPLE_NW;
        }
        return { structuredContent: base };
      }
      return { structuredContent: {} };
    };

    render(<App />);
    const inst = mockState.lastInstance!;

    await waitFor(() => {
      expect(screen.getByTestId('stale-server-banner')).toHaveTextContent(/MCP Server Restart Required/i);
    });

    // Dismissing hides notice and switching tabs does not re-pop it
    fireEvent.click(screen.getByRole('button', { name: /Dismiss server restart notice/i }));
    expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /Analyst/i }));
    await waitFor(() => {
      expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    });
    expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();

    // Receiving a current v2 payload resets dismissal state, so a subsequent legacy ontoolresult re-shows banner!
    mode = 'current';
    fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    await waitFor(() => {
      expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    });
    expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();

    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
          rebalancing: { categories: [] },
          connections: { institutions: [] },
        },
      });
    });
    await waitFor(() => {
      expect(screen.getByTestId('stale-server-banner')).toHaveTextContent(
        new RegExp(`predates dashboard API v${EXPECTED_SERVER_API_VERSION}`, 'i'),
      );
    });

    // A runtime missing-tool failure is NOT cleared by an open_financial_dashboard tool_result lacking server_app_tools,
    // and IS cleared once app_get_dashboard_state returns server_app_tools containing that tool.
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'app_get_dashboard_state' && mode === 'legacy_again') {
        throw new Error('MCP error -32601: Method not found');
      }
      return {
        structuredContent: {
          tab: 'overview',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: SAMPLE_NW,
        },
      };
    };
    mode = 'legacy_again';
    fireEvent.click(screen.getByRole('button', { name: /Refresh Overview data/i }));
    await waitFor(() => {
      expect(screen.getByTestId('stale-server-banner')).toHaveTextContent(/Tool "app_get_dashboard_state"/i);
    });

    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          net_worth: SAMPLE_NW,
        },
      });
    });
    // Still present because tool_result lacked server_app_tools confirmation!
    expect(screen.getByTestId('stale-server-banner')).toHaveTextContent(/Tool "app_get_dashboard_state"/i);

    mode = 'current';
    fireEvent.click(screen.getByRole('button', { name: /Re-check MCP server status/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('stale-server-banner')).not.toBeInTheDocument();
    });
  });

  it('resets spendingFilters window to 90D and clears stale category when a fresh ontoolresult arrives', async () => {
    const sampleSpending = {
      start_date: '2026-01-01',
      end_date: '2026-04-01',
      months_covered: 3.0,
      display_currency: 'USD',
      fx_usd_per_eur: 1.14,
      fx_as_of: '2026-04-01',
      include_pending: false,
      summary: {
        total_income_usd: 5000,
        total_income_eur: 4385,
        total_spend_usd: 2000,
        total_spend_eur: 1754,
        net_savings_usd: 3000,
        monthly_burn_usd: 667,
        monthly_burn_eur: 585,
        monthly_income_usd: 1667,
        savings_rate_pct: 60,
        internal_transfers_excluded_count: 0,
        internal_transfers_excluded_usd: 0,
        recurring_monthly_usd: 0,
      },
      by_category: [
        { category: 'Groceries', total_usd: 500, total_eur: 438, monthly_avg_usd: 167, share_pct: 25, tx_count: 2 },
      ],
      by_currency: [],
      monthly_trend: [],
      recurring_charges: [],
      category_rules: [],
      transactions: [],
      transactions_total_count: 0,
      available_categories: ['Groceries', 'Transfer'],
      warnings: [],
      advisory_disclaimer: 'test',
    };
    mockState.callServerToolImpl = async (req) => ({
      structuredContent: {
        tab: req.arguments?.tab ?? 'overview',
        currency: 'USD',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        net_worth: SAMPLE_NW,
        spending: sampleSpending,
      },
    });

    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByRole('button', { name: /Refresh Overview data/i });
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'spending',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          spending: sampleSpending,
        },
      });
    });

    const btn12M = await screen.findByRole('button', { name: '12M' });
    fireEvent.click(btn12M);
    fireEvent.change(screen.getByLabelText('Filter by Category'), { target: { value: 'Transfer' } });
    await waitFor(() => {
      expect(btn12M.className).toContain('fp-btn--primary');
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('Transfer');
    });

    // Fresh open_financial_dashboard tool_result arrives -> window resets to 90D and category clears to ''
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'spending',
          currency: 'USD',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          spending: { ...sampleSpending, active_category_filter: null },
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('button', { name: '90D' }).className).toContain('fp-btn--primary');
      expect(btn12M.className).not.toContain('fp-btn--primary');
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('');
    });
  });

  it('disables country sync buttons when host serverTools capability is false and clears in-flight sync on host ontoolresult data_mode switch', async () => {
    const sampleConnections = {
      data_mode: 'live' as const,
      imports_dir: '/tmp/imports',
      ip_preflight_enabled: true,
      country_groups: {
        US: { label: 'United States', expected_ip_countries: ['US'] },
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
          last_sync_status: 'pending',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          accounts_count: 1,
          is_fresh_24h: false,
          has_credentials: true,
        },
      ],
      institutions_by_country: {},
      gdrive_folders: [],
      gdrive_standalone_oauth_configured: false,
      recent_documents: [],
    };

    // Case 1: serverTools=false disables Sync buttons with clear explanatory title
    mockState.capabilities = { message: false, updateModelContext: false, openLinks: false, serverTools: false };
    const { unmount } = render(<App />);
    const instDisabled = mockState.lastInstance!;
    await waitFor(() => expect(instDisabled.connect).toHaveBeenCalledTimes(1));
    act(() => {
      instDisabled.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          connections: sampleConnections,
        },
      });
    });
    const disabledSyncBtn = await screen.findByRole('button', { name: /Sync US \(United States\)/i });
    expect(disabledSyncBtn).toBeDisabled();
    expect(disabledSyncBtn).toHaveAttribute('title', expect.stringMatching(/server tools are not connected/i));
    const disabledRowSyncBtn = screen.getByRole('button', { name: 'Sync IBKR US' });
    expect(disabledRowSyncBtn).toBeDisabled();
    expect(disabledRowSyncBtn).toHaveAttribute('title', expect.stringMatching(/server tools are not connected/i));
    unmount();

    // Case 2: Host-pushed ontoolresult changing data_mode mid-sync clears drawer and drops stale result
    mockState.capabilities = { message: true, updateModelContext: true, openLinks: true, serverTools: true };
    let resolveSync!: (value: unknown) => void;
    const syncPromise = new Promise<unknown>((resolve) => {
      resolveSync = resolve;
    });
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'sync_sources') return syncPromise;
      return {
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: sampleConnections,
        },
      };
    };

    render(<App />);
    const instActive = mockState.lastInstance!;
    await waitFor(() => expect(instActive.connect).toHaveBeenCalledTimes(1));
    act(() => {
      instActive.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          connections: sampleConnections,
        },
      });
    });

    const liveSyncBtn = await screen.findByRole('button', { name: /Sync US \(United States\)/i });
    fireEvent.click(liveSyncBtn);
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');

    // Host switches mode to demo mid-sync via ontoolresult
    act(() => {
      instActive.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          connections: { ...sampleConnections, data_mode: 'demo' },
        },
      });
    });
    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();

    // Stale live sync resolution must be ignored
    await act(async () => {
      resolveSync({
        structuredContent: {
          overall_status: 'ok',
          detected_ip_country: 'US',
          results: [
            {
              institution_id: 'ibkr_us',
              status: 'ok',
              accounts_updated: 1,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: null,
              synced_at: '2026-12-01T20:00:00Z',
            },
          ],
        },
      });
      await Promise.resolve();
    });
    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
  });

  it('keeps SyncStatusDrawer mounted across Spending filter/currency edits and refreshes Spending with live filters, then clears both drawer and filters on host mode switch', async () => {
    const sampleConnections = {
      data_mode: 'live' as const,
      imports_dir: '/tmp/imports',
      ip_preflight_enabled: false,
      country_groups: {
        US: { label: 'United States', expected_ip_countries: ['US'] },
      },
      institutions: [
        {
          id: 'ibkr_us',
          name: 'IBKR US',
          connector_type: 'ibkr_flex',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'pending',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          accounts_count: 1,
          is_fresh_24h: false,
          has_credentials: true,
        },
      ],
      institutions_by_country: {},
      gdrive_folders: [],
      gdrive_standalone_oauth_configured: false,
      recent_documents: [],
    };
    const sampleSpending = {
      start_date: '2026-01-01',
      end_date: '2026-04-01',
      months_covered: 3.0,
      display_currency: 'USD' as const,
      fx_usd_per_eur: 1.14,
      fx_as_of: '2026-04-01',
      include_pending: false,
      summary: {
        total_income_usd: 5000,
        total_income_eur: 4385,
        total_spend_usd: 2000,
        total_spend_eur: 1754,
        net_savings_usd: 3000,
        monthly_burn_usd: 667,
        monthly_burn_eur: 585,
        monthly_income_usd: 1667,
        savings_rate_pct: 60,
        internal_transfers_excluded_count: 0,
        internal_transfers_excluded_usd: 0,
        recurring_monthly_usd: 0,
      },
      by_category: [
        { category: 'Groceries', total_usd: 500, total_eur: 438, monthly_avg_usd: 167, share_pct: 25, tx_count: 2 },
      ],
      by_currency: [],
      monthly_trend: [],
      recurring_charges: [],
      category_rules: [],
      transactions: [],
      transactions_total_count: 0,
      available_categories: ['Groceries', 'Transfer'],
      warnings: [],
      advisory_disclaimer: 'test',
    };

    const syncResolvers: Array<(value: unknown) => void> = [];
    const dashboardCalls: Array<Record<string, unknown>> = [];
    mockState.capabilities = { message: true, updateModelContext: true, openLinks: true, serverTools: true };
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'sync_sources') {
        return new Promise<unknown>((resolve) => {
          syncResolvers.push(resolve);
        });
      }
      if (req.name === 'app_get_dashboard_state') {
        const args = (req.arguments ?? {}) as Record<string, unknown>;
        dashboardCalls.push(args);
        const f = (args.filters ?? {}) as Record<string, unknown>;
        const tab = String(args.tab ?? 'connections');
        return {
          structuredContent: {
            tab,
            currency: args.currency ?? 'USD',
            data_mode: 'live',
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            ...(tab === 'connections' ? { connections: sampleConnections } : {}),
            ...(tab === 'spending'
              ? {
                  spending: {
                    ...sampleSpending,
                    display_currency: args.currency === 'EUR' ? 'EUR' : 'USD',
                    active_category_filter: typeof f.category === 'string' ? f.category : null,
                  },
                }
              : {}),
          },
        };
      }
      return { structuredContent: {} };
    };

    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.connect).toHaveBeenCalledTimes(1));
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: sampleConnections,
        },
      });
    });

    // 1. Start sync on Connections, switch to Spending, change window=12M, category=Transfer, currency=EUR
    fireEvent.click(await screen.findByRole('button', { name: /Sync US \(United States\)/i }));
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');

    fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
    const btn12M = await screen.findByRole('button', { name: '12M' });
    fireEvent.click(btn12M);
    await waitFor(() => {
      expect(btn12M.className).toContain('fp-btn--primary');
      expect(screen.getByLabelText('Filter by Category')).not.toBeDisabled();
    });
    fireEvent.change(screen.getByLabelText('Filter by Category'), { target: { value: 'Transfer' } });
    await waitFor(() => {
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('Transfer');
      expect(screen.getByLabelText('Filter by Category')).not.toBeDisabled();
    });
    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /EUR/i }).className).toContain('fp-btn--primary');
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('Transfer');
    });
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');

    // Resolve sync -> drawer transitions to completed and refreshes Spending with live 12M + Transfer + EUR
    const callsBeforeSyncDone = dashboardCalls.length;
    await act(async () => {
      syncResolvers[0]?.({
        structuredContent: {
          overall_status: 'ok',
          detected_ip_country: 'US',
          results: [
            {
              institution_id: 'ibkr_us',
              status: 'ok',
              accounts_updated: 1,
              holdings_updated: 0,
              transactions_added: 2,
              documents_ingested: 0,
              warnings: [],
              error: null,
              synced_at: '2026-12-01T20:00:00Z',
            },
          ],
        },
      });
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
      expect(dashboardCalls.length).toBeGreaterThan(callsBeforeSyncDone);
    });
    expect(dashboardCalls[dashboardCalls.length - 1]).toEqual(
      expect.objectContaining({
        tab: 'spending',
        currency: 'EUR',
        filters: expect.objectContaining({ window: '12M', include_pending: false, category: 'Transfer' }),
      }),
    );

    // 2. Start a second sync, switch back to Spending with Transfer active, then receive host data_mode=demo ontoolresult
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    fireEvent.click(await screen.findByRole('button', { name: /Sync US \(United States\)/i }));
    fireEvent.click(screen.getByRole('tab', { name: /Spending/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('Transfer');
    });

    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'spending',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          spending: { ...sampleSpending, active_category_filter: null },
        },
      });
    });

    await waitFor(() => {
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: '90D' }).className).toContain('fp-btn--primary');
      expect((screen.getByLabelText('Filter by Category') as HTMLSelectElement).value).toBe('');
    });

    // Stale live sync resolution must stay ignored
    await act(async () => {
      syncResolvers[1]?.({ structuredContent: { overall_status: 'ok', results: [] } });
      await Promise.resolve();
    });
    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
  });

  it('gates Overview institution jump & Accounts editing when serverTools === false and clears stale accountsOverview/focus on host ontoolresult', async () => {
    const sampleAccounts = {
      as_of_date: '2026-12-05',
      display_currency: 'USD' as const,
      fx_usd_per_eur: 1.14,
      fx_as_of: '2026-12-05',
      fx_warnings: [],
      totals: {
        brokers_usd: 750000,
        brokers_eur: 657894.74,
        broker_holdings_usd: 745000,
        broker_cash_usd: 5000,
        banks_gross_cash_usd: 80000,
        banks_gross_cash_eur: 70175.44,
        credit_card_debt_usd: 0,
        standalone_loan_debt_usd: 0,
        net_cash_usd: 80000,
        net_cash_eur: 70175.44,
        accounts_count: 1,
        broker_accounts_count: 1,
        bank_accounts_count: 0,
        debt_accounts_count: 0,
        holdings_count: 0,
        unique_tickers_count: 0,
        zero_balance_accounts_count: 0,
        dedup_excluded_count: 0,
      },
      broker_institutions: [
        {
          institution_id: 'demo_ibkr',
          name: 'Demo Global Broker',
          connector_type: 'ibkr_flex',
          country_group: 'US',
          last_synced_at: '2026-12-05T10:00:00Z',
          last_sync_status: 'ok',
          is_fresh_24h: true,
          accounts_count: 1,
          holdings_count: 0,
          cash_usd: 5000,
          holdings_usd: 745000,
          total_usd: 750000,
          total_eur: 657894.74,
          share_of_brokers_pct: 100,
          currencies: { USD: 750000 },
          accounts: [
            {
              id: 'demo_ibkr_taxable',
              institution_id: 'demo_ibkr',
              institution_name: 'Demo Global Broker',
              country_group: 'US',
              external_id: 'U***1234',
              account_suffix: '...1234',
              name: 'Live Secret Account',
              display_name: null,
              effective_name: 'Live Secret Account',
              account_type: 'taxable',
              tax_bucket: 'taxable',
              account_group: 'broker' as const,
              account_type_locked: false,
              institution_locked: false,
              currency: 'USD',
              cash_balance_local: 5000,
              cash_balance_usd: 5000,
              cash_balance_eur: 4385.96,
              holdings_value_usd: 745000,
              holdings_value_eur: 653508.77,
              holdings_count: 0,
              total_value_usd: 750000,
              total_value_eur: 657894.74,
              portfolio_share_pct: 100,
              balance_as_of: '2026-12-05',
              holdings_as_of: null,
              dedup_group: null,
              is_dedup_primary: true,
              include_in_net_worth: true,
              active: true,
              excluded_from_net_worth_reason: null,
              holdings: [],
            },
          ],
        },
      ],
      bank_institutions: [],
      available_institutions: [
        { id: 'demo_ibkr', name: 'Demo Global Broker', connector_type: 'ibkr_flex', country_group: 'US' },
      ],
      needs_review_documents_count: 0,
    };

    const nwWithSummary: NetWorthSummary = {
      ...SAMPLE_NW,
      institution_summary: [
        {
          institution_id: 'demo_ibkr',
          name: 'Demo Global Broker',
          country_group: 'US',
          kind: 'broker',
          brokers_usd: 750000,
          cash_usd: 0,
          debt_usd: 0,
          total_usd: 750000,
          accounts_count: 1,
          holdings_count: 0,
          is_fresh_24h: true,
          last_synced_at: '2026-12-05T10:00:00Z',
        },
      ],
    };

    // Case 1: serverTools === false disables Overview institution jump when accountsOverview is absent,
    // and disables Edit button on AccountsTab when accountsOverview is pushed via ontoolresult.
    mockState.capabilities = { message: false, updateModelContext: false, openLinks: false, serverTools: false };
    const { unmount } = render(<App />);
    const instDisabled = mockState.lastInstance!;
    await waitFor(() => expect(instDisabled.connect).toHaveBeenCalledTimes(1));

    act(() => {
      instDisabled.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          net_worth: nwWithSummary,
        },
      });
    });

    const ovInstBtn = await screen.findByRole('button', { name: /Demo Global Broker/i });
    expect(ovInstBtn).toBeDisabled();
    expect(screen.queryByText(/Click an institution to inspect accounts/i)).not.toBeInTheDocument();

    act(() => {
      instDisabled.ontoolresult?.({
        structuredContent: {
          active_tab: 'accounts',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          accounts_overview: sampleAccounts,
        },
      });
    });

    const editBtn = await screen.findByRole('button', { name: /Edit account Live Secret Account/i });
    expect(editBtn).toBeDisabled();
    unmount();

    // Case 2: Host ontoolresult switching live -> demo clears stale accountsOverview and clears stale Overview focus
    mockState.capabilities = { message: true, updateModelContext: true, openLinks: true, serverTools: true };
    mockState.callServerToolImpl = async (req) => ({
      structuredContent: {
        tab: req.arguments?.tab ?? 'overview',
        currency: 'USD',
        data_mode: 'live',
        server_api_version: EXPECTED_SERVER_API_VERSION,
        server_app_tools: [...REQUIRED_APP_TOOLS],
        net_worth: nwWithSummary,
        accounts_overview: sampleAccounts,
      },
    });

    render(<App />);
    const instActive = mockState.lastInstance!;
    await waitFor(() => expect(instActive.connect).toHaveBeenCalledTimes(1));

    // Click Demo Global Broker on Overview -> focuses demo_ibkr on Accounts
    fireEvent.click(await screen.findByRole('button', { name: /Demo Global Broker/i }));
    await waitFor(() => {
      expect((screen.getByLabelText(/Filter by Institution/i) as HTMLSelectElement).value).toBe('demo_ibkr');
    });

    // Fresh open_financial_dashboard({ tab: 'accounts' }) ontoolresult clears stale focus filter
    act(() => {
      instActive.ontoolresult?.({
        structuredContent: {
          active_tab: 'accounts',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          accounts_overview: sampleAccounts,
        },
      });
    });
    await waitFor(() => {
      expect((screen.getByLabelText(/Filter by Institution/i) as HTMLSelectElement).value).toBe('');
    });

    // Host ontoolresult switching data_mode to 'demo' without accounts_overview clears live accountsOverview cleanly:
    // switching to Accounts tab with a failing demo fetch MUST NOT leak 'Live Secret Account'!
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'app_get_dashboard_state' && req.arguments?.tab === 'accounts') {
        throw new Error('Demo accounts unavailable');
      }
      return {
        structuredContent: {
          tab: req.arguments?.tab ?? 'overview',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: nwWithSummary,
        },
      };
    };

    act(() => {
      instActive.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: nwWithSummary,
        },
      });
    });

    fireEvent.click(screen.getByRole('tab', { name: 'Accounts' }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Unable to load Accounts data: Demo accounts unavailable/i);
    });
    expect(screen.queryByText('Live Secret Account')).not.toBeInTheDocument();
  });

  it('remounts PlanningTab via key={dataMode} and clears prior-mode drawdown/SWR state on host ontoolresult mode flip without leaving Planning', async () => {
    const liveDrawdown = {
      inputs: {
        fx_usd_per_eur: 1.14,
        retirement_age: 55,
        life_expectancy: 92,
        annual_spend: 75000,
        annual_spend_currency: 'USD',
        strategy: 'guardrails',
        runs: 2000,
        fx_stress_pct: 0,
      },
      summary: {
        success_probability_pct: 91.5,
        median_ending_balance_usd: 2100000,
        p10_ending_balance_usd: 450000,
        p90_ending_balance_usd: 4800000,
        starting_portfolio_at_retirement_usd: 1850000,
        initial_withdrawal_rate_pct: 3.6,
        fx_usd_per_eur_stressed: 1.14,
        mortgage_payoff_events: [],
      },
      safe_withdrawal_guide: {
        mode: 'target_success',
        spend_currency: 'USD',
        tiers: [
          {
            label: 'Balanced',
            target_success_pct: 90,
            achievable: true,
            safe_annual_spend_usd: 88888,
            safe_annual_spend_in_spend_ccy: 88888,
            safe_initial_withdrawal_usd: 78888,
            safe_initial_withdrawal_rate_pct: 4.26,
            achieved_success_pct: 90.2,
          },
        ],
      },
      trajectories: [
        { year: 2037, age: 55, p10_usd: 1500000, p25_usd: 1700000, p50_usd: 1850000, p75_usd: 2000000, p90_usd: 2200000 },
        { year: 2074, age: 92, p10_usd: 450000, p25_usd: 1200000, p50_usd: 2100000, p75_usd: 3500000, p90_usd: 4800000 },
      ],
      cashflow_bridge: [],
      historical_stress: [],
      warnings: [],
      advisory_disclaimer: 'Estimate only.',
    };
    const liveAcc = {
      inputs: { monthly_surplus_usd: 3500, horizon_years: 10, extra_mortgage_usd: 0 },
      summary: {
        current_investable_usd: 750000,
        monthly_surplus_usd: 3500,
        annual_spend_usd: 75000,
        rental_offset_annual_usd: 10000,
        fi_target_usd: 1625000,
        coast_fi_target_usd: 700000,
        years_to_fi: 9.0,
        fi_age: 53,
        emergency_fund_target_usd: 37500,
        emergency_fund_current_usd: 50000,
        emergency_fund_gap_usd: 0,
      },
      waterfall: [],
      mortgage_vs_invest: {
        target_mortgage_id: null,
        property_name: null,
        mortgage_apr_pct: null,
        extra_monthly_usd: 0,
        interest_saved_usd: 0,
        months_shaved: 0,
        projected_invest_value_usd: 0,
        net_invest_advantage_usd: 0,
        recommendation: '',
      },
      diversification_schedule: [],
      trajectory: [],
      warnings: [],
      advisory_disclaimer: 'Estimate only.',
    };

    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.connect).toHaveBeenCalledTimes(1));

    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'planning',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: SAMPLE_NW,
          accumulation: liveAcc,
          drawdown: liveDrawdown,
        },
      });
    });

    // Switch to Retirement Drawdown & leave an unsaved local edit while staying mounted on Planning
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(/\$88,888\/yr/);
    fireEvent.change(screen.getByLabelText(/^Annual Spend:/i), { target: { value: '99999' } });

    // Host ontoolresult flips live -> demo WITH new demo planning payload while staying mounted on Planning:
    // key={dataMode} remounts PlanningTab (resetting activeMode to Accumulation & dropping unsaved '99999')
    // and clearModeScopedState drops prior-mode drawdown/SWR tiers cleanly.
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'planning',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: SAMPLE_NW,
          accumulation: liveAcc,
          drawdown: {
            ...liveDrawdown,
            inputs: { ...liveDrawdown.inputs, annual_spend: 60000 },
            safe_withdrawal_guide: {
              ...liveDrawdown.safe_withdrawal_guide,
              tiers: [
                {
                  ...liveDrawdown.safe_withdrawal_guide.tiers[0],
                  safe_annual_spend_usd: 64000,
                  safe_annual_spend_in_spend_ccy: 64000,
                },
              ],
            },
          },
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Working Years Accumulation/i })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
    });
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(60000);
    expect(screen.queryByText(/\$88,888\/yr/)).not.toBeInTheDocument();
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(/\$64,000\/yr/);

    // Flipping demo -> live WITHOUT planning payload clears previous demo drawdown so $64,000 never leaks
    act(() => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'planning',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: SAMPLE_NW,
        },
      });
    });
    expect(screen.queryByText(/\$64,000\/yr/)).not.toBeInTheDocument();
  });

  it('loads the requested tab in the requested currency after a lean result, without an error', async () => {
    mockState.callServerToolImpl = async (req) => ({
      structuredContent: {
        tab: req.arguments?.tab,
        currency: req.arguments?.currency,
        ...(req.arguments?.tab === 'analyst' ? { analyst: SAMPLE_ANALYST } : { net_worth: SAMPLE_NW }),
      },
    });
    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalledTimes(1));

    act(() => {
      inst.ontoolresult?.({
        structuredContent: { lean: true, active_tab: 'analyst', currency: 'EUR', data_mode: 'live', totals: {} },
      });
    });

    await waitFor(() =>
      expect(inst.callServerTool).toHaveBeenLastCalledWith({
        name: 'app_get_dashboard_state',
        arguments: expect.objectContaining({ tab: 'analyst', currency: 'EUR' }),
      }),
    );
    expect(screen.getByRole('tab', { name: 'Analyst' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('keeps the tab and currency of a lean result that arrives before connect() resolves', async () => {
    let resolveConnect!: () => void;
    mockState.connectImpl = () =>
      new Promise<void>((res) => {
        resolveConnect = res;
      });
    mockState.callServerToolImpl = async () => ({ structuredContent: { analyst: SAMPLE_ANALYST } });
    render(<App />);
    const inst = mockState.lastInstance!;
    act(() => {
      inst.ontoolresult?.({ structuredContent: { lean: true, active_tab: 'analyst', currency: 'EUR' } });
    });
    await act(async () => resolveConnect());
    await waitFor(() =>
      expect(inst.callServerTool).toHaveBeenCalledWith({
        name: 'app_get_dashboard_state',
        arguments: { tab: 'analyst', filters: {}, currency: 'EUR' },
      }),
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  const CLIPPED_INLINE = {
    theme: 'light',
    displayMode: 'inline',
    availableDisplayModes: ['inline', 'fullscreen'],
    containerDimensions: { width: 700, maxHeight: 500 },
  };

  it('shows a summary card when clipped inline and the full dashboard once the host expands it', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    render(<App />);
    const inst = mockState.lastInstance!;
    expect(await screen.findByTestId('inline-summary-card')).toHaveTextContent('$1,140,000');
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();

    // Hosts may refuse a mode the view never declared.
    expect(inst.appCapabilities).toEqual({ availableDisplayModes: ['inline', 'fullscreen'] });
    fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    expect(inst.requestDisplayMode).toHaveBeenCalledWith({ mode: 'fullscreen' });

    const change = { displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = { ...CLIPPED_INLINE, ...change };
    await act(async () => inst.onhostcontextchanged?.(change));
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();
  });

  it('shows the lean totals on the card when the opened tab carries no net worth', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    mockState.callServerToolImpl = async () => ({ structuredContent: { analyst: SAMPLE_ANALYST } });
    render(<App />);
    await screen.findByTestId('inline-summary-card');
    await act(async () =>
      mockState.lastInstance!.ontoolresult?.({
        structuredContent: {
          lean: true, active_tab: 'analyst', currency: 'USD', data_mode: 'live',
          totals: SAMPLE_NW.totals, fx_usd_per_eur: 1.14,
        },
      }),
    );
    expect(screen.getByTestId('inline-summary-card')).toHaveTextContent('$1,140,000');
  });

  it('keeps tab state mounted while the host collapses the view to the card', async () => {
    const wide = { ...CLIPPED_INLINE, displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = wide;
    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalled());
    const panel = screen.getByRole('tabpanel');
    for (const ctx of [CLIPPED_INLINE, wide]) {
      mockState.hostContext = ctx;
      await act(async () => inst.onhostcontextchanged?.(ctx));
      expect(screen.queryAllByTestId('inline-summary-card')).toHaveLength(ctx === wide ? 0 : 1);
    }
    expect(screen.getByRole('tabpanel')).toBe(panel);
  });

  it('falls back to the full inline dashboard when the host refuses to expand', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');
    inst.requestDisplayMode.mockRejectedValueOnce(new Error('denied'));
    fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    expect(await screen.findByRole('tablist')).toBeInTheDocument();
  });

  it.each([
    ['inline without maxHeight (Antigravity pane)', { ...CLIPPED_INLINE, containerDimensions: undefined }],
    ['no expandable mode', { ...CLIPPED_INLINE, availableDisplayModes: ['inline'] }],
  ])('always shows the full dashboard: %s', async (_name, ctx) => {
    mockState.hostContext = ctx;
    render(<App />);
    await waitFor(() => expect(mockState.lastInstance!.callServerTool).toHaveBeenCalled());
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();
  });
});
