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
import { InlineSummaryCard } from '../components/InlineSummaryCard';
import { BACKUP_FILE, INSPECTION, makeConnections } from './fixtures';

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
    expect(await screen.findByText(/\+14\.20%/)).toBeInTheDocument();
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
    expect(await screen.findByText(/\+14\.20%/)).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  const CLIPPED_INLINE = {
    theme: 'light',
    displayMode: 'inline',
    availableDisplayModes: ['inline', 'fullscreen'],
    containerDimensions: { width: 700, maxHeight: 500 },
  };

  it('shows a summary card when clipped inline and the full dashboard once the host expands it via host-context-changed', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    render(<App />);
    const inst = mockState.lastInstance!;
    expect(await screen.findByTestId('inline-summary-card')).toHaveTextContent('$1,140,000');
    expect(screen.queryByRole('tablist')).not.toBeInTheDocument();

    // Hosts may refuse a mode the view never declared.
    expect(inst.appCapabilities).toEqual({ availableDisplayModes: ['inline', 'fullscreen'] });
    // Keep requestDisplayMode pending so this test genuinely proves onhostcontextchanged expands the view.
    inst.requestDisplayMode.mockImplementationOnce(() => new Promise(() => {}));
    const expandBtn = screen.getByRole('button', { name: 'Open dashboard' });
    expandBtn.focus();
    fireEvent.click(expandBtn);
    expect(inst.requestDisplayMode).toHaveBeenCalledWith({ mode: 'fullscreen' });
    expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();

    const change = { displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = { ...CLIPPED_INLINE, ...change };
    await act(async () => inst.onhostcontextchanged?.(change));
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();
    expect(document.getElementById('fp-tab-overview')).toHaveFocus();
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

  it('falls back to the full inline dashboard when the host refuses to expand (rejection or resolved inline) and resets decline after leaving inline', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');
    expect(document.querySelector('.fp-shell')).toHaveClass('fp-shell--inline');

    // Resolved refusal (`{ mode: 'inline' }`) must reveal the full dashboard inline.
    inst.requestDisplayMode.mockResolvedValueOnce({ mode: 'inline' });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    });
    expect(await screen.findByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

    // If the host later expands via host chrome and collapses back to clipped inline, the card returns.
    const wide = { ...CLIPPED_INLINE, displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = wide;
    await act(async () => inst.onhostcontextchanged?.(wide));
    expect(document.querySelector('.fp-shell')).not.toHaveClass('fp-shell--inline');
    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.(CLIPPED_INLINE));
    expect(await screen.findByTestId('inline-summary-card')).toBeInTheDocument();

    // Rejected requestDisplayMode also falls back cleanly.
    inst.requestDisplayMode.mockRejectedValueOnce(new Error('denied'));
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    });
    expect(await screen.findByRole('tablist')).toBeInTheDocument();
  });

  it('reveals the full dashboard directly when requestDisplayMode resolves fullscreen without host-context-changed and deduplicates rapid double-clicks', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    let resolveExpand!: (res: { mode: string }) => void;
    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');

    inst.requestDisplayMode.mockImplementationOnce(
      () =>
        new Promise<{ mode: string }>((res) => {
          resolveExpand = res;
        }),
    );
    const expandBtn = screen.getByRole('button', { name: 'Open dashboard' });
    act(() => {
      fireEvent.click(expandBtn);
      fireEvent.click(expandBtn);
    });
    expect(inst.requestDisplayMode).toHaveBeenCalledTimes(1);
    expect(expandBtn).toBeDisabled();
    expect(expandBtn).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      resolveExpand({ mode: 'fullscreen' });
    });
    expect(await screen.findByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();
  });

  it('clears stale previous-mode netWorth on Demo <-> Live switches and formats lean EUR totals even when fx_rates_usd is empty', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    mockState.callServerToolImpl = async (req) => ({
      structuredContent:
        req.arguments?.tab === 'analyst'
          ? { data_mode: 'demo', analyst: SAMPLE_ANALYST }
          : { data_mode: 'live', net_worth: { ...SAMPLE_NW, totals: { ...SAMPLE_NW.totals, total_usd: 2500000 } } },
    });
    render(<App />);
    const inst = mockState.lastInstance!;
    expect(await screen.findByTestId('inline-summary-card')).toHaveTextContent('$2,500,000');

    // Switch to Demo Mode on a non-overview lean payload with empty fx_rates_usd: must show Demo EUR total using fx_usd_per_eur=1.25 (not live $2.5M or 1.10 fallback) and Demo Mode badge.
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'analyst',
          currency: 'EUR',
          data_mode: 'demo',
          server_api_version: 17,
          totals: { total_usd: 1000000 },
          fx_usd_per_eur: 1.25,
          fx_rates_usd: {},
        },
      });
    });
    const card = screen.getByTestId('inline-summary-card');
    expect(card).toHaveTextContent('Demo Mode');
    expect(card).toHaveTextContent('€800,000');
    expect(card).not.toHaveTextContent('$2,500,000');

    // Non-finite total_usd falls back cleanly to ready message instead of "$NaN".
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'analyst',
          currency: 'USD',
          data_mode: 'demo',
          server_api_version: 17,
          totals: { total_usd: Number.NaN },
          fx_usd_per_eur: 1.25,
          fx_rates_usd: {},
        },
      });
    });
    expect(card).toHaveTextContent('Analyst is ready to open.');
    expect(card).not.toHaveTextContent('NaN');

    // Non-finite total_usd in the SAME mode after netWorth was loaded must also clear stale netWorth.
    mockState.callServerToolImpl = async () => ({
      structuredContent: {
        data_mode: 'demo',
        net_worth: { ...SAMPLE_NW, totals: { ...SAMPLE_NW.totals, total_usd: 3333000 } },
      },
    });
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'demo',
          net_worth: { ...SAMPLE_NW, totals: { ...SAMPLE_NW.totals, total_usd: 3333000 } },
        },
      });
    });
    expect(card).toHaveTextContent('$3,333,000');
    mockState.callServerToolImpl = async () => ({ structuredContent: { data_mode: 'demo', analyst: SAMPLE_ANALYST } });
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'analyst',
          currency: 'USD',
          data_mode: 'demo',
          totals: { total_usd: Number.NaN },
        },
      });
    });
    expect(card).toHaveTextContent('Analyst is ready to open.');
    expect(card).not.toHaveTextContent('$3,333,000');

    // Live (lean $2.5M on Connections) -> Demo -> Live (Connections payload without net_worth) ABA round-trip:
    // clearModeScopedState must drop leanHeadline so the old Live $2.5M never resurrects after returning to Live.
    const liveConns = makeConnections({ data_mode: 'live' });
    const demoConns = makeConnections({ data_mode: 'demo' });
    mockState.callServerToolImpl = async () => ({
      structuredContent: { tab: 'connections', data_mode: 'live', connections: liveConns },
    });
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          totals: { total_usd: 2500000 },
          fx_usd_per_eur: 1.14,
        },
      });
    });
    expect(card).toHaveTextContent('$2,500,000');

    // Switch live -> demo via non-lean payload (never overwrites leanHeadline with a demo value).
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'demo',
          connections: demoConns,
        },
      });
    });
    expect(card).toHaveTextContent('Connections is ready to open.');
    expect(card).not.toHaveTextContent('$2,500,000');

    // Switch demo -> live via non-lean Connections payload (no net_worth): old Live $2.5M must stay cleared.
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: liveConns,
        },
      });
    });
    expect(card).toHaveTextContent('Connections is ready to open.');
    expect(card).not.toHaveTextContent('$2,500,000');
  });

  it('keeps dashboard expanded across theme-only host updates and ignores stale requestDisplayMode settlements', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');

    // Expand via requestDisplayMode without updating mockState.hostContext (matching real ext-apps SDK).
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    });
    expect(await screen.findByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

    // A theme-only host-context-changed notification must NOT re-collapse to the inline card.
    mockState.hostContext = { ...CLIPPED_INLINE, theme: 'dark' };
    await act(async () => inst.onhostcontextchanged?.({ theme: 'dark' }));
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

    // Partial host-context-changed notifications omitting `displayMode` (e.g. capability or
    // containerDimensions updates) must ALSO preserve the requestDisplayMode-granted fullscreen state.
    mockState.hostContext = { ...CLIPPED_INLINE, availableDisplayModes: ['inline', 'fullscreen'] };
    await act(async () => inst.onhostcontextchanged?.({ availableDisplayModes: ['inline', 'fullscreen'] }));
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

    mockState.hostContext = { ...CLIPPED_INLINE, containerDimensions: { width: 520, maxHeight: 900 } };
    await act(async () => inst.onhostcontextchanged?.({ containerDimensions: { width: 520, maxHeight: 900 } }));
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

    // Collapse back to inline via host chrome.
    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
    expect(await screen.findByTestId('inline-summary-card')).toBeInTheDocument();

    // Late fullscreen resolution after host already expanded then collapsed must NOT clobber collapsed state.
    let resolveStaleExpand!: (res: { mode: string }) => void;
    inst.requestDisplayMode.mockImplementationOnce(
      () =>
        new Promise<{ mode: string }>((res) => {
          resolveStaleExpand = res;
        }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    const wide = { ...CLIPPED_INLINE, displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = wide;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'fullscreen', containerDimensions: wide.containerDimensions }));
    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
    await act(async () => resolveStaleExpand({ mode: 'fullscreen' }));
    expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();

    // Late refusal (`{ mode: 'inline' }`) or rejection after host already expanded AND collapsed back
    // to inline must NOT set expandDeclined or blow open the full dashboard over the collapsed card.
    for (const staleOutcome of ['inline', 'reject'] as const) {
      let settleStale!: () => void;
      inst.requestDisplayMode.mockImplementationOnce(
        () =>
          new Promise<{ mode: string }>((res, rej) => {
            settleStale = () => (staleOutcome === 'inline' ? res({ mode: 'inline' }) : rej(new Error('late deny')));
          }),
      );
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
      mockState.hostContext = wide;
      await act(async () => inst.onhostcontextchanged?.({ displayMode: 'fullscreen', containerDimensions: wide.containerDimensions }));
      mockState.hostContext = CLIPPED_INLINE;
      await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
      await act(async () => settleStale());
      expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();
      expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
    }

    // Late rejection after host already expanded must NOT poison expandDeclined for a later collapse.
    let rejectStaleExpand!: (err: Error) => void;
    inst.requestDisplayMode.mockImplementationOnce(
      () =>
        new Promise<{ mode: string }>((_res, rej) => {
          rejectStaleExpand = rej;
        }),
    );
    fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    mockState.hostContext = wide;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'fullscreen', containerDimensions: wide.containerDimensions }));
    await act(async () => rejectStaleExpand(new Error('stale failure')));
    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
    expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();

    // Redundant full-context snapshot with unchanged `displayMode: 'inline'` while requestDisplayMode
    // is in flight must NOT invalidate layoutSeqRef (neither dropping a grant nor stranding on refusal/error).
    for (const outcome of ['fullscreen', 'inline', 'reject'] as const) {
      let settle!: () => void;
      inst.requestDisplayMode.mockImplementationOnce(
        () =>
          new Promise<{ mode: string }>((res, rej) => {
            settle = () => {
              if (outcome === 'fullscreen') res({ mode: 'fullscreen' });
              else if (outcome === 'inline') res({ mode: 'inline' });
              else rej(new Error('denied'));
            };
          }),
      );
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
      const sameInline = { ...CLIPPED_INLINE, containerDimensions: { width: 680, maxHeight: 500 } };
      mockState.hostContext = sameInline;
      await act(async () => inst.onhostcontextchanged?.(sameInline));
      await act(async () => settle());
      expect(screen.getByRole('tablist')).toBeInTheDocument();
      expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();

      // Reset cleanly back to clipped inline via fullscreen -> inline transition for the next iteration.
      mockState.hostContext = wide;
      await act(async () => inst.onhostcontextchanged?.({ displayMode: 'fullscreen', containerDimensions: wide.containerDimensions }));
      mockState.hostContext = CLIPPED_INLINE;
      await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
      expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();
    }
  });

  it('closes an open SettingsDialog when collapsing to InlineSummaryCard so the inline card never becomes inert', async () => {
    const wide = { ...CLIPPED_INLINE, displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = wide;
    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalled());

    const dialog = document.querySelector('dialog.fp-settings-dialog') as HTMLDialogElement;
    expect(dialog).not.toBeNull();
    fireEvent.click(screen.getByTestId('open-settings-btn'));
    expect(dialog.hasAttribute('open')).toBe(true);

    // Host collapses panel to clipped inline: SettingsDialog must close immediately.
    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
    expect(screen.getByTestId('inline-summary-card')).toBeInTheDocument();
    expect(dialog.hasAttribute('open')).toBe(false);

    // Clicking Open dashboard re-opens the dashboard cleanly with Settings still closed.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    });
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(dialog.hasAttribute('open')).toBe(false);
  });

  it('clears leanHeadline on full backup restore so stale pre-restore totals never reappear on the inline card', async () => {
    const wide = { ...CLIPPED_INLINE, displayMode: 'fullscreen', containerDimensions: { width: 480, height: 900 } };
    mockState.hostContext = CLIPPED_INLINE;
    const conns = makeConnections({ data_mode: 'live', backups: [BACKUP_FILE] });
    mockState.callServerToolImpl = async (req) => {
      if (req.name === 'app_inspect_backup') return { structuredContent: INSPECTION };
      if (req.name === 'app_import_backup') {
        return {
          structuredContent: {
            ...INSPECTION,
            status: 'imported',
            import_mode: 'full',
            pre_import_backup_path: '/tmp/fp/backups/pre-import.zip',
            migrations_applied: [],
            from_schema_version: 8,
            to_schema_version: 8,
            legacy_sessions_scrubbed: 0,
            imported_summary: { institutions: 0, accounts: 0 },
            conflicts: [],
            credentials_imported: 0,
            credentials_skipped_existing: 0,
            encrypted_credentials_skipped: false,
            backups: [BACKUP_FILE],
          },
        };
      }
      return { structuredContent: { tab: 'connections', data_mode: 'live', connections: conns } };
    };
    render(<App />);
    const inst = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');

    // Deliver a lean Connections payload with a $1,140,000 headline (no net_worth object).
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          totals: { total_usd: 1140000 },
          fx_usd_per_eur: 1.14,
        },
      });
    });
    expect(screen.getByTestId('inline-summary-card')).toHaveTextContent('$1,140,000');

    // Expand to Connections, run a Full Backup Restore, and collapse back to inline card.
    mockState.hostContext = wide;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'fullscreen', containerDimensions: wide.containerDimensions }));
    fireEvent.click(await screen.findByRole('button', { name: 'Inspect' }));
    await screen.findByLabelText('Backup Inspection Preview');
    fireEvent.click(screen.getByRole('button', { name: /Restore Full Backup/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm & Restore Database/i }));
    await waitFor(() => {
      expect(screen.queryByLabelText('Backup Inspection Preview')).not.toBeInTheDocument();
    });

    mockState.hostContext = CLIPPED_INLINE;
    await act(async () => inst.onhostcontextchanged?.({ displayMode: 'inline', containerDimensions: CLIPPED_INLINE.containerDimensions }));
    const card = screen.getByTestId('inline-summary-card');
    expect(card).toHaveTextContent('Connections is ready to open.');
    expect(card).not.toHaveTextContent('$1,140,000');
  });

  it('safely ignores in-flight requestDisplayMode resolve and reject after unmount', async () => {
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      for (const outcome of ['resolve', 'reject'] as const) {
        mockState.hostContext = CLIPPED_INLINE;
        let settle!: (ok: boolean) => void;
        const { unmount } = render(<App />);
        const inst = mockState.lastInstance!;
        await screen.findByTestId('inline-summary-card');
        inst.requestDisplayMode.mockImplementationOnce(
          () =>
            new Promise<{ mode: string }>((res, rej) => {
              settle = (ok) => (ok ? res({ mode: 'fullscreen' }) : rej(new Error('late error')));
            }),
        );
        fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
        unmount();
        await act(async () => settle(outcome === 'resolve'));
      }
      expect(errorSpy).not.toHaveBeenCalled();
    } finally {
      errorSpy.mockRestore();
    }
  });

  it('bumps dataModeResetSeq on host-pushed data_mode changes so mounted child cards reset', async () => {
    const connWithUpdate = makeConnections({
      plugin_update: {
        current_version: '1.0.0',
        running_version: '1.0.0',
        install_mode: 'release_managed',
        can_self_update: true,
        auto_check_updates: false,
        ui_bundle_present: true,
        last_checked_at: '2026-12-20T00:00:00Z',
        latest_version: '1.1.0',
        latest_tag: 'v1.1.0',
        update_available: true,
        release_url: null,
        release_notes: '',
        published_at: null,
        pending_restart_version: null,
        should_auto_check: false,
      },
    });
    mockState.callServerToolImpl = async () => ({
      structuredContent: { active_tab: 'connections', data_mode: 'live', connections: connWithUpdate },
    });
    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalled());
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: { active_tab: 'connections', data_mode: 'live', connections: connWithUpdate },
      });
    });
    fireEvent.click(await screen.findByRole('button', { name: /Install Update \(v1\.1\.0\)/i }));
    expect(screen.getByTestId('confirm-plugin-update-panel')).toBeInTheDocument();

    // Host-pushed mode switch keeps ConnectionsTab mounted but must bump dataModeResetSeq, closing the confirm panel.
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: { active_tab: 'connections', data_mode: 'demo', connections: connWithUpdate },
      });
    });
    expect(screen.queryByTestId('confirm-plugin-update-panel')).not.toBeInTheDocument();
  });

  it('hides inline Retry when serverTools are disabled, recovers on Retry when enabled, and handles malformed InlineSummaryCard props', async () => {
    // 1) serverTools disabled -> alert renders, Retry button hidden.
    mockState.hostContext = CLIPPED_INLINE;
    mockState.capabilities = { message: false, updateModelContext: false, openLinks: false, serverTools: false };
    const first = render(<App />);
    const inst1 = mockState.lastInstance!;
    await screen.findByTestId('inline-summary-card');
    await act(async () => {
      inst1.ontoolresult?.({
        structuredContent: {
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          // Incomplete payload triggers errorBanner with retryAction; card must still hide Retry because serverTools=false.
          summary: 'incomplete',
        },
      });
    });
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Retry/i })).not.toBeInTheDocument();
    first.unmount();

    // 2) serverTools enabled -> Retry recovers cleanly.
    mockState.capabilities = { message: true, updateModelContext: true, openLinks: true, serverTools: true };
    let attempt = 0;
    mockState.callServerToolImpl = async () => {
      attempt += 1;
      if (attempt === 1) throw new Error('temporary ledger busy');
      return { structuredContent: { data_mode: 'live', net_worth: SAMPLE_NW } };
    };
    const second = render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent(/temporary ledger busy/);
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Retry loading Overview/i }));
    });
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(screen.getByTestId('inline-summary-card')).toHaveTextContent('$1,140,000');
    second.unmount();

    // 3) Direct InlineSummaryCard unit checks for non-finite and missing totals.
    for (const badNw of [
      { fx_usd_per_eur: 1.1, totals: { total_usd: Number.POSITIVE_INFINITY } },
      { fx_usd_per_eur: 1.1, totals: { total_usd: Number.NaN } },
      { fx_usd_per_eur: 1.1 } as unknown as Parameters<typeof InlineSummaryCard>[0]['netWorth'],
    ]) {
      const view = render(
        <InlineSummaryCard
          netWorth={badNw}
          currency="USD"
          tabLabel="Overview"
          isDemo={false}
          error={null}
          onExpand={() => {}}
        />,
      );
      expect(screen.getByTestId('inline-summary-card')).toHaveTextContent('Overview is ready to open.');
      expect(screen.getByTestId('inline-summary-card')).not.toHaveTextContent(/NaN|Infinity/);
      view.unmount();
    }
  });

  it('surfaces inline error alerts with retry and evaluates server_api_version on lean payloads', async () => {
    mockState.hostContext = CLIPPED_INLINE;
    mockState.callServerToolImpl = async () => {
      throw new Error('temporary ledger busy');
    };
    render(<App />);
    const inst = mockState.lastInstance!;
    const card = await screen.findByTestId('inline-summary-card');
    expect(card).toHaveTextContent('Overview is ready to open.');
    expect(await screen.findByRole('alert')).toHaveTextContent(/temporary ledger busy/);
    expect(screen.getByRole('button', { name: /Retry loading Overview/i })).toBeInTheDocument();

    // Stale server_api_version on a lean payload must still trigger the restart banner once expanded.
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          lean: true,
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          server_api_version: 1,
          totals: { total_usd: 1000 },
          fx_usd_per_eur: 1.1,
        },
      });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Open dashboard' }));
    });
    expect(await screen.findByText(/MCP Server Restart Required/i)).toBeInTheDocument();
  });

  it.each([
    ['inline without maxHeight (Antigravity pane)', { ...CLIPPED_INLINE, containerDimensions: undefined }],
    ['inline with fixed height only (no maxHeight)', { ...CLIPPED_INLINE, containerDimensions: { width: 700, height: 500 } }],
    ['inline with zero maxHeight', { ...CLIPPED_INLINE, containerDimensions: { width: 700, maxHeight: 0 } }],
    ['inline with negative maxHeight', { ...CLIPPED_INLINE, containerDimensions: { width: 700, maxHeight: -10 } }],
    ['inline with NaN maxHeight', { ...CLIPPED_INLINE, containerDimensions: { width: 700, maxHeight: Number.NaN } }],
    ['inline with Infinity maxHeight', { ...CLIPPED_INLINE, containerDimensions: { width: 700, maxHeight: Number.POSITIVE_INFINITY } }],
    ['fullscreen even with maxHeight', { ...CLIPPED_INLINE, displayMode: 'fullscreen' }],
    ['no expandable mode', { ...CLIPPED_INLINE, availableDisplayModes: ['inline'] }],
  ])('always shows the full dashboard: %s', async (_name, ctx) => {
    mockState.hostContext = ctx;
    render(<App />);
    await waitFor(() => expect(mockState.lastInstance!.callServerTool).toHaveBeenCalled());
    expect(screen.getByRole('tablist')).toBeInTheDocument();
    expect(screen.queryByTestId('inline-summary-card')).not.toBeInTheDocument();
  });

  it('commits authoritative host ontoolresult tax_residency_pack without locking in-flight Recalculate drafts', async () => {
    const makeTlh = (pack: string) => ({
      as_of_date: '2026-06-15',
      tax_residency_pack: pack,
      fx_usd_per_eur: 1.1,
      min_loss_usd: 500,
      min_loss_pct: 5,
      summary: {
        total_taxable_lots: 0,
        harvestable_lots_count: 0,
        clean_harvestable_count: 0,
        wash_sale_blocked_count: 0,
        total_harvestable_loss_usd: 0,
        clean_harvestable_loss_usd: 0,
        estimated_tax_savings_usd: 0,
      },
      opportunities: [],
      warnings: [],
      read_only_notice: 'Read-only.',
      advisory_disclaimer: 'Not tax advice.',
    });
    const makePlan = (pack: string) => ({
      tax_year: 2026,
      tax_residency_pack: pack,
      fx_usd_per_eur: 1.1,
      ytd_summary: {
        realized_st_gain_usd: 0,
        realized_lt_gain_usd: 0,
        dividends_usd: 0,
        interest_usd: 0,
        taxes_withheld_usd: 0,
        ingested_tax_forms: [],
      },
      gain_harvest_candidates: [],
      roth_conversion_plan: {
        requested_conversion_usd: 0,
        tax_deferred_balance_usd: 0,
        current_age: 40,
        rmd_start_age: 73,
        years_until_rmd: 33,
        estimated_conversion_tax_usd: 0,
        projected_annual_schedule: [],
      },
      asset_location_audit: [],
      cross_border_watchpoints: [],
      advisory_disclaimer: 'Not tax advice.',
    });

    let rejectTax!: (err: Error) => void;
    mockState.callServerToolImpl = async (req) => {
      if (req.arguments?.tab === 'tax') {
        return new Promise((_res, rej) => {
          rejectTax = rej;
        });
      }
      return {
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
        },
      };
    };

    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalled());

    // Host pushes a tlh-only tool_result when taxFiltersRef & committedTaxFiltersRef are both ''
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'tax',
          currency: 'USD',
          data_mode: 'live',
          tlh: makeTlh('US'),
        },
      });
    });
    expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');

    // Start an in-flight Recalculate with draft 'ES'
    fireEvent.change(screen.getByLabelText(/Tax Residency Pack/i), { target: { value: 'ES' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() => expect(typeof rejectTax).toBe('function'));

    // Unrelated host tool_result carrying both tlh & tax_plan ('US') MUST NOT commit the in-flight 'ES' draft
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'tax',
          currency: 'USD',
          data_mode: 'live',
          tlh: makeTlh('US'),
          tax_plan: makePlan('US'),
        },
      });
    });

    // Superseded in-flight rejection must immediately roll back the stranded 'ES' draft to 'US'
    // (never leaving 'ES' displayed over 'US' data, and never surfacing a stale error banner).
    await act(async () => {
      rejectTax(new Error('Stale superseded RPC'));
    });
    expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');

    // A fresh non-superseded failing Recalculate must also roll back to authoritative 'US'.
    mockState.callServerToolImpl = async (req) => {
      if (req.arguments?.tab === 'tax') {
        throw new Error('Tax RPC failed');
      }
      return {
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
        },
      };
    };
    fireEvent.change(screen.getByLabelText(/Tax Residency Pack/i), { target: { value: 'ES' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() => {
      expect(screen.getAllByRole('alert').some((el) => /Tax RPC failed/.test(el.textContent ?? ''))).toBe(true);
      expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');
    });
  });

  it('rolls back to live committedTaxFiltersRef (not stale pre-await prev) when host ontoolresult supersedes after tab-away', async () => {
    let rejectTax!: (err: Error) => void;
    mockState.callServerToolImpl = async (req) => {
      if (req.arguments?.tab === 'tax') {
        return new Promise((_res, rej) => {
          rejectTax = rej;
        });
      }
      return {
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
        },
      };
    };

    render(<App />);
    const inst = mockState.lastInstance!;
    await waitFor(() => expect(inst.callServerTool).toHaveBeenCalled());

    // Render TaxTab with empty tax_residency_pack so both refs start at '' while the form is mounted
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'tax',
          currency: 'USD',
          data_mode: 'live',
          tlh: {
            as_of_date: '2026-06-15',
            tax_residency_pack: '',
            fx_usd_per_eur: 1.1,
            min_loss_usd: 500,
            min_loss_pct: 5,
            summary: {
              total_taxable_lots: 0,
              harvestable_lots_count: 0,
              clean_harvestable_count: 0,
              wash_sale_blocked_count: 0,
              total_harvestable_loss_usd: 0,
              clean_harvestable_loss_usd: 0,
              estimated_tax_savings_usd: 0,
            },
            opportunities: [],
            warnings: [],
            read_only_notice: 'Read-only.',
            advisory_disclaimer: 'Not tax advice.',
          },
          tax_plan: {
            tax_year: 2026,
            tax_residency_pack: '',
            fx_usd_per_eur: 1.1,
            ytd_summary: {
              realized_st_gain_usd: 0,
              realized_lt_gain_usd: 0,
              dividends_usd: 0,
              interest_usd: 0,
              taxes_withheld_usd: 0,
              ingested_tax_forms: [],
            },
            gain_harvest_candidates: [],
            roth_conversion_plan: {
              requested_conversion_usd: 0,
              tax_deferred_balance_usd: 0,
              current_age: 40,
              rmd_start_age: 73,
              years_until_rmd: 33,
              estimated_conversion_tax_usd: 0,
              projected_annual_schedule: [],
            },
            asset_location_audit: [],
            cross_border_watchpoints: [],
            advisory_disclaimer: 'Not tax advice.',
          },
        },
      });
    });
    // Start Recalculate from empty committedTaxFiltersRef ('') with draft 'ES'
    fireEvent.change(screen.getByLabelText(/Tax Residency Pack/i), { target: { value: 'ES' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() => expect(typeof rejectTax).toBe('function'));

    // Switch away to Overview, then host delivers authoritative 'US' tax data
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    });
    await act(async () => {
      inst.ontoolresult?.({
        structuredContent: {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
          tlh: {
            as_of_date: '2026-06-15',
            tax_residency_pack: 'US',
            fx_usd_per_eur: 1.1,
            min_loss_usd: 500,
            min_loss_pct: 5,
            summary: {
              total_taxable_lots: 0,
              harvestable_lots_count: 0,
              clean_harvestable_count: 0,
              wash_sale_blocked_count: 0,
              total_harvestable_loss_usd: 0,
              clean_harvestable_loss_usd: 0,
              estimated_tax_savings_usd: 0,
            },
            opportunities: [],
            warnings: [],
            read_only_notice: 'Read-only.',
            advisory_disclaimer: 'Not tax advice.',
          },
          tax_plan: {
            tax_year: 2026,
            tax_residency_pack: 'US',
            fx_usd_per_eur: 1.1,
            ytd_summary: {
              realized_st_gain_usd: 0,
              realized_lt_gain_usd: 0,
              dividends_usd: 0,
              interest_usd: 0,
              taxes_withheld_usd: 0,
              ingested_tax_forms: [],
            },
            gain_harvest_candidates: [],
            roth_conversion_plan: {
              requested_conversion_usd: 0,
              tax_deferred_balance_usd: 0,
              current_age: 40,
              rmd_start_age: 73,
              years_until_rmd: 33,
              estimated_conversion_tax_usd: 0,
              projected_annual_schedule: [],
            },
            asset_location_audit: [],
            cross_border_watchpoints: [],
            advisory_disclaimer: 'Not tax advice.',
          },
        },
      });
    });

    await act(async () => {
      rejectTax(new Error('Superseded after tab-away'));
    });

    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    });
    expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');
  });
});
