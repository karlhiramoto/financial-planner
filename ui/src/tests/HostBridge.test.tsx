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
}

const mockState: {
  lastInstance: MockMcpAppInstance | null;
  connectImpl: () => Promise<void>;
  capabilities: Record<string, unknown>;
  callServerToolImpl: (req: { name: string; arguments?: Record<string, unknown> }) => Promise<unknown>;
} = {
  lastInstance: null,
  connectImpl: async () => {},
  capabilities: { message: true, updateModelContext: true, openLinks: true, serverTools: true },
  callServerToolImpl: async () => ({ structuredContent: {} }),
};

vi.mock('@modelcontextprotocol/ext-apps', () => {
  class MockApp implements MockMcpAppInstance {
    ontoolinput?: (input: unknown) => void;
    ontoolresult?: (result: unknown) => void;
    onhostcontextchanged?: (ctx: unknown) => void;
    connect = vi.fn(() => mockState.connectImpl());
    close = vi.fn(async () => {});
    getHostContext = vi.fn(() => ({ theme: 'light' }));
    getHostCapabilities = vi.fn(() => mockState.capabilities);
    callServerTool = vi.fn((req: { name: string; arguments?: Record<string, unknown> }) =>
      mockState.callServerToolImpl(req),
    );
    sendMessage = vi.fn(async () => ({}));
    updateModelContext = vi.fn(async () => ({}));
    openLink = vi.fn(async () => ({}));

    constructor() {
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
});
