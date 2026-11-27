import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App, extractStructured } from '../App';
import { ConnectionsPayload, HostBridge, NetWorthSummary, PortfolioPerformance, RebalancingPlan } from '../types';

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
  dedup_excluded_accounts: ['Demo Shadow Copy'],
  stale_sources: [],
  history: [
    {
      as_of_date: '2026-09-30',
      fx_usd_per_eur: 1.12,
      brokers_usd: 720000,
      cash_usd: 75000,
      primary_residence_net_usd: 195000,
      rental_real_estate_net_usd: 105000,
      total_debt_usd: 305000,
      total_usd: 1095000,
      total_eur: 977679,
      source: 'demo',
    },
  ],
};

const EMPTY_NW: NetWorthSummary = {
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
  history: [],
};

const SAMPLE_REBAL: RebalancingPlan = {
  read_only_notice: 'Read-only rebalancing plan. No trades have been placed or drafted.',
  mode: 'cash_only',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  total_value_usd: 100000,
  contribution_usd: 10000,
  post_trade_total_usd: 110000,
  target_sum_pct: 100,
  drift_alerts: ['S&P 500: 60.0% vs target 50.0% (drift +10.0%)'],
  concentration_alerts: [],
  residual_drift_notes: ['US Fixed Income: $1,500 overweight remains in taxable accounts.'],
  currency_exposure_pct: { USD: 100 },
  categories: [
    {
      category: 'S&P 500',
      current_value_usd: 60000,
      current_pct: 60,
      target_pct: 50,
      drift_abs_pct: 10,
      drift_rel_pct: 20,
      drift_breached: true,
      action: 'Hold',
      trade_amount_usd: 0,
      preferred_ticker: 'VOO',
      estimated_shares: null,
      post_trade_value_usd: 60000,
      post_trade_pct: 54.55,
      tax_note: '',
    },
    {
      category: 'International Equity',
      current_value_usd: 40000,
      current_pct: 40,
      target_pct: 50,
      drift_abs_pct: -10,
      drift_rel_pct: -20,
      drift_breached: true,
      action: 'Buy',
      trade_amount_usd: 10000,
      preferred_ticker: 'VEA',
      estimated_shares: 185.19,
      post_trade_value_usd: 50000,
      post_trade_pct: 45.45,
      tax_note: 'Deploy new cash (zero tax drag)',
    },
  ],
};

const SAMPLE_CONNECTIONS: ConnectionsPayload = {
  data_mode: 'demo',
  imports_dir: '/tmp/imports',
  ip_preflight_enabled: true,
  country_groups: {
    GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
    US: { label: 'United States', expected_ip_countries: ['US'] },
  },
  institutions: [
    {
      id: 'demo_ibkr',
      name: 'Demo Global Broker',
      connector_type: 'ibkr_flex',
      country_group: 'US',
      require_vpn_match: true,
      enabled: true,
      sync_cadence_hours: 24,
      last_synced_at: '2026-11-27T12:00:00Z',
      last_sync_status: 'vpn_mismatch',
      last_sync_error: 'VPN pre-flight blocked: connect US VPN.',
      consent_expires_at: new Date(Date.now() + 7 * 86400_000).toISOString(),
      portal_url: 'https://portal.example.com',
      is_fresh_24h: false,
      has_credentials: true,
    },
  ],
  institutions_by_country: {},
  gdrive_folders: [
    {
      folder_id: 'DEMO_FOLDER_RENTALS',
      label: 'Demo Rental Owner Statements',
      recursive: true,
      parser_hint: 'appfolio_pdf',
      enabled: true,
      last_synced_at: '2026-11-27T12:00:00Z',
    },
  ],
  gdrive_standalone_oauth_configured: false,
  recent_documents: [],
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
    drawdown_detail: {
      max_drawdown_pct: -4.2,
      peak_date: '2026-03-31',
      trough_date: '2026-06-30',
      recovery_date: '2026-09-30',
      recovery_days: 183,
    },
  },
  benchmarks: [
    {
      symbol: '^GSPC',
      label: 'S&P 500',
      available: true,
      total_return_pct: 12.0,
      cagr_pct: 12.0,
      volatility_pct: 13.5,
      sharpe_ratio: 0.62,
      max_drawdown_pct: -6.1,
      beta: 0.82,
      alpha_ann_pct: 3.9,
      correlation: 0.91,
      excess_return_pct: 2.5,
      note: null,
    },
  ],
  available_benchmarks: ['^GSPC', '^NDX', 'VT', 'VGK', 'AGG', '60/40'],
  growth_series: [
    { date: '2025-11-27', portfolio: 10000, '^GSPC': 10000 },
    { date: '2026-11-27', portfolio: 11450, '^GSPC': 11200 },
  ],
  underwater_series: [
    { date: '2025-11-27', drawdown_pct: 0 },
    { date: '2026-06-30', drawdown_pct: -4.2 },
    { date: '2026-11-27', drawdown_pct: 0 },
  ],
  correlation_matrix: { Portfolio: { Portfolio: 1, '^GSPC': 0.91 } },
  xray: {
    total_investable_usd: 750000,
    total_investable_eur: 657895,
    holdings_count: 6,
    weighted_expense_ratio_bps: 6.4,
    estimated_annual_fee_usd: 480,
    weighted_dividend_yield_pct: 2.15,
    estimated_annual_dividends_usd: 16125,
    currency_breakdown: [
      { name: 'USD', value_usd: 650000, weight_pct: 86.7 },
      { name: 'EUR', value_usd: 100000, weight_pct: 13.3 },
    ],
    geography_breakdown: [{ name: 'US', value_usd: 550000, weight_pct: 73.3 }],
    sector_breakdown: [{ name: 'Broad', value_usd: 500000, weight_pct: 66.7 }],
    asset_category_breakdown: [{ name: 'S&P 500', value_usd: 300000, weight_pct: 40.0 }],
    concentration_alerts: [
      {
        ticker: 'ACME',
        name: 'Acme Tech Corp',
        value_usd: 118250,
        weight_pct: 15.8,
        limit_pct: 10.0,
        note: 'Single-stock weight exceeds 10% threshold.',
      },
    ],
    top_holdings: [
      {
        ticker: 'VOO',
        name: 'Vanguard S&P 500 ETF',
        category: 'S&P 500',
        currency: 'USD',
        quantity: 560,
        value_usd: 313600,
        weight_pct: 41.8,
        unrealized_gain_usd: 92400,
        unrealized_gain_pct: 41.8,
        expense_ratio_bps: 3.0,
        dividend_yield_pct: 1.3,
        geography: 'US',
        sector: 'Broad',
      },
    ],
  },
  warnings: [],
  advisory_disclaimer: 'Analytical planning estimates only.',
};

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({
      net_worth: SAMPLE_NW,
      rebalancing: SAMPLE_REBAL,
      connections: SAMPLE_CONNECTIONS,
      analyst: SAMPLE_ANALYST,
    })),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
    ...overrides,
  };
}

describe('Financial Planner MCP App', () => {
  it('throws cleanly when MCP tool result returns isError: true', () => {
    expect(() =>
      extractStructured({
        isError: true,
        content: [{ type: 'text', text: 'Invalid Drive folder ID' }],
      }),
    ).toThrow('Invalid Drive folder ID');
  });

  it('renders Net Worth KPIs and switches USD to EUR formatting', async () => {
    const bridge = makeBridge();
    render(<App testBridge={bridge} initialState={{ net_worth: SAMPLE_NW, currency: 'USD', data_mode: 'demo' }} />);

    expect(screen.getByText('$1,140,000')).toBeInTheDocument();
    expect(screen.getByText(/Read-Only/i)).toBeInTheDocument();
    expect(screen.getByText(/Discuss in Chat/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /EUR/i }));
    await waitFor(() => {
      expect(screen.getByText('€1,000,000')).toBeInTheDocument();
    });
  });

  it('shows empty onboarding state and loads isolated demo dataset', async () => {
    const bridge = makeBridge();
    render(<App testBridge={bridge} initialState={{ net_worth: EMPTY_NW, currency: 'USD', data_mode: 'live' }} />);

    expect(screen.getByText(/Welcome to Financial Planner/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Dataset/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('load_demo_data', { reset: true });
    });
  });

  it('hides chat-only action buttons when hostCapabilities.message is absent (global view)', async () => {
    const bridge = makeBridge({ canMessage: false, canUpdateContext: false });
    render(<App testBridge={bridge} initialState={{ net_worth: SAMPLE_NW, connections: SAMPLE_CONNECTIONS }} />);

    expect(screen.queryByText(/Discuss in Chat/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByText(/Linked Google Drive Statement Folders/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Sync Drive Statements/i)).not.toBeInTheDocument();
  });

  it('displays Allocation drift checklist, estimated shares, residual notes, and chat handoff', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'allocation', net_worth: SAMPLE_NW, rebalancing: SAMPLE_REBAL }}
      />,
    );

    expect(screen.getByText(/No Orders Placed/i)).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'International Equity' })).toBeInTheDocument();
    expect(screen.getByText('185.19')).toBeInTheDocument();
    expect(screen.getByText(/overweight remains in taxable accounts/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
  });

  it('surfaces errors in Connections tab instead of false success when server rejects input', async () => {
    const bridge = makeBridge({
      callServerTool: vi.fn(async (name) => {
        if (name === 'app_add_gdrive_folder') {
          throw new Error('Invalid Google Drive folder URL or ID');
        }
        return { connections: SAMPLE_CONNECTIONS };
      }),
    });

    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'connections', connections: SAMPLE_CONNECTIONS }}
      />,
    );

    // Displays last_sync_error and expiring consent badge (<14d)
    expect(screen.getByText(/VPN pre-flight blocked/i)).toBeInTheDocument();
    expect(screen.getByText(/Consent: \d+d left/i)).toBeInTheDocument();

    const input = screen.getByLabelText(/Google Drive folder URL or ID/i);
    fireEvent.change(input, { target: { value: 'bad-id!' } });
    fireEvent.click(screen.getByRole('button', { name: /Link Folder/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Invalid Google Drive folder URL or ID/i);
    });
    // Input preserved on failure
    expect((input as HTMLInputElement).value).toBe('bad-id!');
  });

  it('renders AnalystTab metrics, benchmarks, X-Ray, filter changes, and chat handoff', async () => {
    const bridge = makeBridge();
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'analyst', currency: 'USD', analyst: SAMPLE_ANALYST }}
      />,
    );

    expect(screen.getByText(/Portfolio Analyst & Benchmarks/i)).toBeInTheDocument();
    expect(screen.getByText('6.4 bps / 2.15%')).toBeInTheDocument();
    expect(screen.getByText(/Single-Stock Concentration Alert/i)).toBeInTheDocument();
    expect(screen.getByText('Port. Beta')).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'Vanguard S&P 500 ETF' })).toBeInTheDocument();

    // Switch timeframe to 3Y
    fireEvent.click(screen.getByRole('button', { name: '3Y' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({ timeframe: '3Y' }),
        }),
      );
    });

    // Toggle 60/40 benchmark
    fireEvent.click(screen.getByRole('button', { name: '60/40' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith(
        'app_get_dashboard_state',
        expect.objectContaining({
          tab: 'analyst',
          filters: expect.objectContaining({ benchmarks: expect.arrayContaining(['60/40']) }),
        }),
      );
    });

    // Chat handoff button
    fireEvent.click(screen.getByRole('button', { name: /Discuss Analysis in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
  });

  it('surfaces inline error when AnalystTab chat handoff fails', async () => {
    const bridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat pane unavailable');
      }),
    });
    render(
      <App
        testBridge={bridge}
        initialState={{ active_tab: 'analyst', currency: 'USD', analyst: SAMPLE_ANALYST }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Analysis in Chat/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Chat pane unavailable/i);
    });
  });
});
