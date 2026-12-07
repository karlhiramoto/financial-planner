import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App, EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import {
  SyncStatusDrawer,
  deriveSyncTone,
  formatSyncDuration,
  isManualConnectorType,
  isManualOnlyResult,
  parseSyncResponse,
} from '../components/SyncStatusDrawer';
import { ConnectionsPayload, HostBridge, NetWorthSummary, SyncSessionState } from '../types';

const SAMPLE_NET_WORTH: NetWorthSummary = {
  as_of_date: '2026-12-01',
  display_currency: 'USD',
  fx_usd_per_eur: 1.12,
  fx_as_of: '2026-12-01',
  totals: {
    total_usd: 500000,
    total_eur: 446429,
    display_total: 500000,
    brokers_usd: 420000,
    cash_usd: 80000,
    primary_residence_net_usd: 0,
    rental_real_estate_net_usd: 0,
    total_debt_usd: 0,
  },
  tax_buckets_usd: { taxable: 420000 },
  dedup_excluded_accounts: [],
  stale_sources: [],
  history: [],
};

function makeConnections(overrides: Partial<ConnectionsPayload> = {}): ConnectionsPayload {
  return {
    data_mode: 'live',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      GLOBAL: { label: 'Global (No VPN)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain', expected_ip_countries: ['ES'] },
    },
    institutions: [
      {
        id: 'ibkr_us',
        name: 'Interactive Brokers US',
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
        accounts_count: 2,
        is_fresh_24h: false,
        has_credentials: true,
      },
      {
        id: 'schwab_us',
        name: 'Charles Schwab US',
        connector_type: 'schwab_api',
        country_group: 'US',
        require_vpn_match: true,
        enabled: true,
        sync_cadence_hours: 24,
        last_synced_at: '2026-12-01T18:00:00Z',
        last_sync_status: 'ok',
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: null,
        config: {},
        accounts_count: 1,
        is_fresh_24h: true,
        has_credentials: true,
      },
      {
        id: 'robinhood_us',
        name: 'Robinhood US',
        connector_type: 'robinhood_mcp',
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
        accounts_count: 0,
        is_fresh_24h: false,
        has_credentials: false,
      },
      {
        id: 'disabled_us',
        name: 'Disabled Broker',
        connector_type: 'ibkr_flex',
        country_group: 'US',
        require_vpn_match: true,
        enabled: false,
        sync_cadence_hours: 24,
        last_synced_at: null,
        last_sync_status: null,
        last_sync_error: null,
        consent_expires_at: null,
        portal_url: null,
        config: {},
        accounts_count: 0,
        is_fresh_24h: false,
        has_credentials: false,
      },
    ],
    institutions_by_country: {},
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

function makeBridge(
  toolImpl?: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>,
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
          net_worth: SAMPLE_NET_WORTH,
          connections: makeConnections(),
        };
      }
      return {};
    }),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
  };
}

function makeSession(overrides: Partial<SyncSessionState> = {}): SyncSessionState {
  return {
    id: 1,
    phase: 'completed',
    country: 'US',
    countryLabel: 'United States',
    force: false,
    ipPreflightEnabled: true,
    startedAtMs: 1000,
    finishedAtMs: 2500,
    targets: [],
    overallStatus: 'ok',
    detectedIpCountry: 'US',
    results: [],
    errorMessage: null,
    ...overrides,
  };
}

afterEach(() => {
  vi.useRealTimers();
});

describe('SyncStatusDrawer pure helpers', () => {
  it('throws on incomplete sync_sources payloads missing results and treats unknown statuses as errors', () => {
    expect(() => parseSyncResponse({})).toThrow(/incomplete sync response.*missing results/i);
    expect(() => parseSyncResponse({ overall_status: 'ok', results: 'not-an-array' })).toThrow(
      /incomplete sync response/i,
    );

    const parsed = parseSyncResponse({
      overall_status: 'partial',
      detected_ip_country: ' es ',
      results: [
        'ignore-me',
        {
          institution_id: 'ibkr_us',
          status: 'ok',
          accounts_updated: 2,
          holdings_updated: '14',
          transactions_added: -5,
          documents_ingested: Number.NaN,
          warnings: ['  Rate limit soon  ', ''],
          error: '   ',
          synced_at: '2026-12-01T20:00:00Z',
        },
        {
          institution_id: 'bad_status_with_err',
          status: 'weird_value',
          error: 'Timeout contacting upstream',
        },
        {
          institution_id: 'unknown_status_no_err',
          status: 'rate_limited',
          error: null,
        },
        {
          institution_id: '',
          status: '',
          error: null,
        },
      ],
    });

    expect(parsed.overallStatus).toBe('partial');
    expect(parsed.detectedIpCountry).toBe('ES');
    expect(parsed.results).toEqual([
      {
        institution_id: 'ibkr_us',
        status: 'ok',
        accounts_updated: 2,
        holdings_updated: 14,
        transactions_added: 0,
        documents_ingested: 0,
        warnings: ['Rate limit soon'],
        error: null,
        synced_at: '2026-12-01T20:00:00Z',
      },
      {
        institution_id: 'bad_status_with_err',
        status: 'error',
        accounts_updated: 0,
        holdings_updated: 0,
        transactions_added: 0,
        documents_ingested: 0,
        warnings: [],
        error: 'Timeout contacting upstream',
        synced_at: '',
      },
      {
        institution_id: 'unknown_status_no_err',
        status: 'error',
        accounts_updated: 0,
        holdings_updated: 0,
        transactions_added: 0,
        documents_ingested: 0,
        warnings: [],
        error: 'Unrecognized sync status: "rate_limited".',
        synced_at: '',
      },
      {
        institution_id: 'unknown',
        status: 'error',
        accounts_updated: 0,
        holdings_updated: 0,
        transactions_added: 0,
        documents_ingested: 0,
        warnings: [],
        error: 'Missing sync status in server response.',
        synced_at: '',
      },
    ]);

    const inferredBlocked = parseSyncResponse({
      results: [{ institution_id: 'us_bank', status: 'vpn_mismatch', error: 'IP mismatch' }],
    });
    expect(inferredBlocked.overallStatus).toBe('blocked_vpn');
    expect(inferredBlocked.detectedIpCountry).toBeNull();
  });

  it('derives accurate visual tones across all sync outcomes', () => {
    expect(deriveSyncTone(makeSession({ phase: 'running' }))).toBe('running');
    expect(deriveSyncTone(makeSession({ phase: 'error', errorMessage: 'boom' }))).toBe('danger');
    expect(deriveSyncTone(makeSession({ overallStatus: 'blocked_vpn' }))).toBe('danger');
    expect(
      deriveSyncTone(
        makeSession({
          overallStatus: 'partial',
          results: [
            {
              institution_id: 'a',
              status: 'error',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: 'fail',
              synced_at: '',
            },
          ],
        }),
      ),
    ).toBe('danger');
    expect(
      deriveSyncTone(
        makeSession({
          overallStatus: 'partial',
          results: [
            {
              institution_id: 'a',
              status: 'ok',
              accounts_updated: 1,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: null,
              synced_at: '',
            },
            {
              institution_id: 'b',
              status: 'error',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: 'fail',
              synced_at: '',
            },
          ],
        }),
      ),
    ).toBe('warn');
    expect(
      deriveSyncTone(
        makeSession({
          overallStatus: 'ok',
          results: [
            {
              institution_id: 'a',
              status: 'needs_consent',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: ['Authorize again'],
              error: null,
              synced_at: '',
            },
          ],
        }),
      ),
    ).toBe('warn');
    expect(deriveSyncTone(makeSession({ overallStatus: 'ok', results: [] }))).toBe('warn');
    expect(
      deriveSyncTone(
        makeSession({
          overallStatus: 'ok',
          results: [
            {
              institution_id: 'a',
              status: 'skipped_fresh',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: ['Fresh'],
              error: null,
              synced_at: '',
            },
          ],
        }),
      ),
    ).toBe('info');
    expect(
      deriveSyncTone(
        makeSession({
          overallStatus: 'ok',
          results: [
            {
              institution_id: 'a',
              status: 'ok',
              accounts_updated: 1,
              holdings_updated: 5,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: null,
              synced_at: '',
            },
          ],
        }),
      ),
    ).toBe('ok');
  });

  it('distinguishes manual/no-driver connectors from real auth errors in isManualOnlyResult and deriveSyncTone', () => {
    expect(isManualConnectorType('browser_fallback')).toBe(true);
    expect(isManualConnectorType('manual')).toBe(true);
    expect(isManualConnectorType('sheets_bootstrap')).toBe(true);
    expect(isManualConnectorType('gdrive_folder')).toBe(true);
    expect(isManualConnectorType('ibkr_flex')).toBe(false);

    const manualNoDriver = {
      institution_id: 'trowe',
      status: 'needs_consent' as const,
      accounts_updated: 0,
      holdings_updated: 0,
      transactions_added: 0,
      documents_ingested: 0,
      warnings: [
        "Connector driver 'browser_fallback' is not yet active in this phase or requires statement/browser sync.",
      ],
      error: null,
      synced_at: '',
    };
    const manualWithRealError = {
      ...manualNoDriver,
      error: 'OAuth token revoked',
    };
    const realAuthNeeded = {
      institution_id: 'rh',
      status: 'needs_consent' as const,
      accounts_updated: 0,
      holdings_updated: 0,
      transactions_added: 0,
      documents_ingested: 0,
      warnings: ['Authorize Robinhood OAuth'],
      error: null,
      synced_at: '',
    };
    const syncedOk = {
      institution_id: 'ibkr',
      status: 'ok' as const,
      accounts_updated: 1,
      holdings_updated: 2,
      transactions_added: 0,
      documents_ingested: 0,
      warnings: [],
      error: null,
      synced_at: '',
    };
    const skippedFresh = {
      institution_id: 'schwab',
      status: 'skipped_fresh' as const,
      accounts_updated: 0,
      holdings_updated: 0,
      transactions_added: 0,
      documents_ingested: 0,
      warnings: ['Fresh'],
      error: null,
      synced_at: '',
    };

    // Warning regex fallback works even when connectorType is absent
    expect(isManualOnlyResult(manualNoDriver, null)).toBe(true);
    // Non-empty error prevents misclassifying a future driver's auth failure as neutral Manual
    expect(isManualOnlyResult(manualWithRealError, 'gdrive_folder')).toBe(false);
    expect(isManualOnlyResult(realAuthNeeded, 'robinhood_mcp')).toBe(false);

    // Mixed tone matrix
    expect(deriveSyncTone(makeSession({ results: [syncedOk, manualNoDriver] }))).toBe('ok');
    expect(deriveSyncTone(makeSession({ results: [skippedFresh, manualNoDriver] }))).toBe('info');
    expect(deriveSyncTone(makeSession({ results: [manualNoDriver, realAuthNeeded] }))).toBe('warn');
    expect(
      deriveSyncTone(makeSession({ results: [manualWithRealError] }), { trowe: 'gdrive_folder' }),
    ).toBe('warn');
  });

  it('formats live and completed sync durations cleanly including the 59.95s rounding boundary', () => {
    expect(formatSyncDuration(-50, true)).toBe('0s');
    expect(formatSyncDuration(4200, true)).toBe('4s');
    expect(formatSyncDuration(65_000, true)).toBe('1m 05s');
    expect(formatSyncDuration(40, false)).toBe('<0.1s');
    expect(formatSyncDuration(2340, false)).toBe('2.3s');
    expect(formatSyncDuration(59_940, false)).toBe('59.9s');
    expect(formatSyncDuration(59_960, false)).toBe('1m 00s');
    expect(formatSyncDuration(125_000, false)).toBe('2m 05s');
  });
});

describe('Sticky bottom SyncStatusDrawer integration in App', () => {
  it('shows immediate target preview + ticking elapsed timer, persists across tab switch, renders full per-institution report, and refreshes active tab', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: false });
    vi.setSystemTime(new Date('2026-12-01T20:00:00Z'));

    let resolveSync!: (value: Record<string, unknown>) => void;
    const syncPromise = new Promise<Record<string, unknown>>((resolve) => {
      resolveSync = resolve;
    });
    const overviewLoads: number[] = [];

    const bridge = makeBridge(async (name, args) => {
      if (name === 'sync_sources') {
        expect(args).toEqual({ country: 'US', force: false });
        return syncPromise;
      }
      if (name === 'app_get_dashboard_state') {
        if (args.tab === 'overview') {
          overviewLoads.push(Date.now());
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            net_worth: {
              ...SAMPLE_NET_WORTH,
              totals: {
                ...SAMPLE_NET_WORTH.totals,
                total_usd: overviewLoads.length > 1 ? 525000 : 500000,
                display_total: overviewLoads.length > 1 ? 525000 : 500000,
              },
            },
          };
        }
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makeConnections(),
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
          data_mode: 'live',
          connections: makeConnections(),
        }}
      />,
    );

    const syncUsBtn = screen.getByRole('button', { name: /Sync US \(United States\)/i });
    fireEvent.click(syncUsBtn);

    // Immediate running drawer with instant preview of enabled targets (excluding disabled_us)
    const drawer = screen.getByTestId('sync-status-drawer');
    expect(drawer).toHaveAttribute('data-sync-phase', 'running');
    // Outer drawer section must NOT set aria-busy so live-region updates are never suppressed by NVDA/JAWS
    expect(drawer).not.toHaveAttribute('aria-busy');
    expect(syncUsBtn).toBeDisabled();
    expect(syncUsBtn).toHaveAttribute('aria-busy', 'true');
    expect(within(drawer).getByText(/Syncing US \(United States\)/i)).toBeInTheDocument();
    expect(within(drawer).getByText('3 enabled sources')).toBeInTheDocument();
    expect(within(drawer).getByText('VPN pre-flight')).toBeInTheDocument();
    expect(within(drawer).getByTestId('sync-duration')).toHaveTextContent('0s');
    expect(within(drawer).queryByRole('button', { name: 'Dismiss sync status' })).not.toBeInTheDocument();

    const body = within(drawer).getByTestId('sync-drawer-body');
    expect(body).toHaveAttribute('aria-busy', 'true');
    expect(within(body).getByText('Interactive Brokers US')).toBeInTheDocument();
    expect(within(body).getByText('Syncing…')).toBeInTheDocument();
    expect(within(body).getByText('Charles Schwab US')).toBeInTheDocument();
    expect(within(body).getByText('Fresh (<24h) · will skip')).toBeInTheDocument();
    expect(within(body).getByText('Robinhood US')).toBeInTheDocument();
    expect(within(body).getByText('Needs setup')).toBeInTheDocument();
    expect(within(body).queryByText('Disabled Broker')).not.toBeInTheDocument();

    // Advance timer by 3 seconds while sync is still running
    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(within(drawer).getByTestId('sync-duration')).toHaveTextContent('3s');

    // Switch to Overview tab mid-sync — drawer stays visible and mounted!
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    });
    expect(screen.getByRole('tab', { name: /Overview/i })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');
    expect(overviewLoads.length).toBe(1);

    // Resolve sync_sources while user is on Overview tab
    await act(async () => {
      vi.advanceTimersByTime(500);
      resolveSync({
        scope_type: 'country',
        scope_value: 'US',
        detected_ip_country: 'US',
        overall_status: 'ok',
        results: [
          {
            institution_id: 'ibkr_us',
            status: 'ok',
            accounts_updated: 2,
            holdings_updated: 18,
            transactions_added: 5,
            documents_ingested: 0,
            warnings: [],
            error: null,
            synced_at: '2026-12-01T20:00:03Z',
          },
          {
            institution_id: 'schwab_us',
            status: 'skipped_fresh',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: ['Synced within last 24h; pass force=True to refresh.'],
            error: null,
            synced_at: '2026-12-01T18:00:00Z',
          },
          {
            institution_id: 'robinhood_us',
            status: 'needs_consent',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: ['Authorize Robinhood OAuth before syncing.'],
            error: null,
            synced_at: '2026-12-01T20:00:03Z',
          },
        ],
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    const completedDrawer = screen.getByTestId('sync-status-drawer');
    expect(completedDrawer).toHaveAttribute('data-sync-phase', 'completed');
    expect(completedDrawer).toHaveAttribute('data-sync-tone', 'warn');
    expect(within(completedDrawer).getByTestId('sync-drawer-body')).not.toHaveAttribute('aria-busy');
    expect(within(completedDrawer).getByTestId('sync-detected-ip')).toHaveTextContent('IP: US');
    expect(within(completedDrawer).getByTestId('sync-duration')).toHaveTextContent('3.5s');
    expect(within(completedDrawer).getByText(/Sync US — action needed/i)).toBeInTheDocument();
    expect(within(completedDrawer).getByText(/1 synced · 1 skipped \(<24h\) · 1 needs auth/i)).toBeInTheDocument();
    expect(within(completedDrawer).getByText(/Updated: 2 accounts · 18 holdings · 5 transactions/i)).toBeInTheDocument();

    const ibkrRow = within(completedDrawer).getByTestId('sync-result-ibkr_us');
    expect(within(ibkrRow).getByText('Interactive Brokers US')).toBeInTheDocument();
    expect(within(ibkrRow).getByText('Synced')).toBeInTheDocument();
    expect(within(ibkrRow).getByText('2 accts · 18 holdings · 5 txns')).toBeInTheDocument();

    const schwabRow = within(completedDrawer).getByTestId('sync-result-schwab_us');
    expect(within(schwabRow).getByText('Skipped (<24h)')).toBeInTheDocument();
    expect(within(schwabRow).getByText(/Synced within last 24h/i)).toBeInTheDocument();

    const rhRow = within(completedDrawer).getByTestId('sync-result-robinhood_us');
    expect(within(rhRow).getByText('Needs Auth')).toBeInTheDocument();
    expect(within(rhRow).getByText(/Authorize Robinhood OAuth/i)).toBeInTheDocument();

    // Active Overview tab was automatically refreshed after sync completion
    expect(overviewLoads.length).toBe(2);
    expect(screen.getByText('$525,000')).toBeInTheDocument();

    // Collapse & Expand drawer details
    const toggleBtn = within(completedDrawer).getByRole('button', { name: 'Collapse sync details' });
    expect(toggleBtn).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(toggleBtn);
    expect(within(completedDrawer).queryByTestId('sync-drawer-body')).not.toBeInTheDocument();
    const expandBtn = within(completedDrawer).getByRole('button', { name: 'Expand sync details' });
    expect(expandBtn).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(expandBtn);
    expect(within(completedDrawer).getByTestId('sync-drawer-body')).toBeInTheDocument();

    // Dismiss restores focus to Header Refresh button because Connections button is unmounted
    const dismissBtn = within(completedDrawer).getByRole('button', { name: 'Dismiss sync status' });
    await act(async () => {
      fireEvent.click(dismissBtn);
      await Promise.resolve();
    });
    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /Refresh Overview data/i }));
  });

  it('surfaces VPN block and transport error states with role="alert" and Escape dismiss restores trigger focus', async () => {
    let callCount = 0;
    const bridge = makeBridge(async (name) => {
      if (name === 'sync_sources') {
        callCount += 1;
        if (callCount === 1) {
          return {
            scope_type: 'country',
            scope_value: 'US',
            detected_ip_country: 'DE',
            overall_status: 'blocked_vpn',
            results: [
              {
                institution_id: 'ibkr_us',
                status: 'vpn_mismatch',
                accounts_updated: 0,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: [],
                error: "VPN pre-flight blocked 'Interactive Brokers US': detected IP country 'DE'.",
                synced_at: '2026-12-01T20:00:00Z',
              },
            ],
          };
        }
        throw new Error('Upstream network timeout');
      }
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makeConnections(),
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
          data_mode: 'live',
          connections: makeConnections(),
        }}
      />,
    );

    const forceBox = screen.getByLabelText(/Force refresh/i);
    fireEvent.click(forceBox);
    const syncUsBtn = screen.getByRole('button', { name: /Sync US \(United States\)/i });
    fireEvent.click(syncUsBtn);

    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });

    const drawer = screen.getByTestId('sync-status-drawer');
    expect(drawer).toHaveAttribute('data-sync-tone', 'danger');
    expect(within(drawer).getByRole('alert')).toHaveTextContent(/Sync US blocked by VPN/i);
    expect(within(drawer).getByTestId('sync-detected-ip')).toHaveTextContent('IP: DE');
    expect(within(drawer).getByText('Force')).toBeInTheDocument();
    expect(within(drawer).getByText('VPN Blocked')).toBeInTheDocument();
    expect(within(drawer).getByText(/detected IP country 'DE'/i)).toBeInTheDocument();

    // Pressing Escape inside the drawer dismisses and restores focus to Sync US button
    fireEvent.keyDown(drawer, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    });
    expect(document.activeElement).toBe(syncUsBtn);

    // Second sync throws a transport exception
    fireEvent.click(syncUsBtn);
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'error');
    });
    const errDrawer = screen.getByTestId('sync-status-drawer');
    expect(within(errDrawer).getByRole('alert')).toHaveTextContent(/Sync US failed/i);
    expect(within(errDrawer).getByTestId('sync-error-detail')).toHaveTextContent('Upstream network timeout');
  });

  it('clears the sync drawer and ignores stale in-flight completions when switching between Live and Demo mode', async () => {
    let resolveLiveSync!: (value: Record<string, unknown>) => void;
    const liveSyncPromise = new Promise<Record<string, unknown>>((resolve) => {
      resolveLiveSync = resolve;
    });

    const bridge = makeBridge(async (name) => {
      if (name === 'sync_sources') {
        return liveSyncPromise;
      }
      if (name === 'load_demo_data') {
        return { status: 'ok', data_mode: 'demo' };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          data_mode: 'demo',
          connections: makeConnections({ data_mode: 'demo' }),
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
          data_mode: 'live',
          connections: makeConnections({ data_mode: 'live' }),
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Sync US \(United States\)/i }));
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');

    // Switch to Demo while Live sync is still in flight
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    });

    // While the prior Live sync request is still pending on the server, Sync buttons remain gated
    // with a visible status hint to prevent overlapping concurrent sync_sources calls.
    const syncUsWhilePending = screen.getByRole('button', { name: /Sync US \(United States\)/i });
    expect(syncUsWhilePending).toBeDisabled();
    expect(syncUsWhilePending).toHaveAttribute('title', expect.stringMatching(/previous sync request/i));
    expect(screen.getByText(/Waiting for the previous sync request to finish/i)).toBeInTheDocument();

    // Late resolution from the old Live sync must be ignored, and settling re-enables Sync buttons
    await act(async () => {
      resolveLiveSync({
        overall_status: 'ok',
        detected_ip_country: 'US',
        results: [
          {
            institution_id: 'ibkr_us',
            status: 'ok',
            accounts_updated: 1,
            holdings_updated: 1,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: [],
            error: null,
            synced_at: '2026-12-01T20:00:00Z',
          },
        ],
      });
      await Promise.resolve();
    });

    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    expect(screen.queryByText(/Waiting for the previous sync request to finish/i)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Sync US \(United States\)/i })).not.toBeDisabled();
  });

  it('clears pending sync gate cleanly when a stale in-flight sync rejects after switching data modes', async () => {
    let rejectDemoSync!: (reason?: unknown) => void;
    const demoSyncPromise = new Promise<Record<string, unknown>>((_, reject) => {
      rejectDemoSync = reject;
    });

    const bridge = makeBridge(async (name) => {
      if (name === 'sync_sources') return demoSyncPromise;
      if (name === 'switch_data_mode') return { status: 'ok', data_mode: 'live' };
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          data_mode: 'live',
          connections: makeConnections({ data_mode: 'live' }),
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
          data_mode: 'demo',
          connections: makeConnections({ data_mode: 'demo' }),
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Sync US \(United States\)/i }));
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');

    // Switch back to Live mid-sync
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live Ledger/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    });
    expect(screen.getByRole('button', { name: /Sync US \(United States\)/i })).toBeDisabled();

    // Reject the stale Demo sync -> drawer stays hidden and Sync buttons unlock cleanly
    await act(async () => {
      rejectDemoSync(new Error('Cancelled demo sync'));
      await Promise.resolve();
    });

    expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Sync US \(United States\)/i })).not.toBeDisabled();
  });

  it('shows clear feedback when all enabled sources are skipped (<24h) or when a group has zero enabled sources', async () => {
    const bridge = makeBridge(async (name, args) => {
      if (name === 'sync_sources') {
        if (args.country === 'ES') {
          return {
            overall_status: 'ok',
            detected_ip_country: null,
            results: [],
          };
        }
        return {
          overall_status: 'ok',
          detected_ip_country: 'US',
          results: [
            {
              institution_id: 'schwab_us',
              status: 'skipped_fresh',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: ['Synced within last 24h; pass force=True to refresh.'],
              error: null,
              synced_at: '2026-12-01T18:00:00Z',
            },
          ],
        };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: makeConnections(),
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
          data_mode: 'live',
          connections: makeConnections(),
        }}
      />,
    );

    // Sync ES (0 enabled sources)
    fireEvent.click(screen.getByRole('button', { name: /Sync ES \(Spain\)/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });
    expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-tone', 'warn');
    expect(screen.getByText(/Sync ES — no enabled sources/i)).toBeInTheDocument();
    expect(screen.getByText(/No enabled institutions matched country group ES\./i)).toBeInTheDocument();

    // Sync US (all skipped fresh <24h)
    fireEvent.click(screen.getByRole('button', { name: /Sync US \(United States\)/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-tone', 'info');
    });
    expect(screen.getByText(/Sync US — all sources fresh \(<24h\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Check .*Force refresh \(<24h\).* on the Connections tab/i)).toBeInTheDocument();
  });

  it('handles incomplete sync payloads (still refreshing active tab), duplicate institution IDs, Escape propagation, stable error alert across collapse, rapid double-click guard, and post-sync tab refresh failure', async () => {
    const consoleErrorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    try {
      let syncCalls = 0;
      let dashboardStateCalls = 0;
      let resolveFirstSync!: (value: Record<string, unknown>) => void;
      const firstSyncPromise = new Promise<Record<string, unknown>>((resolve) => {
        resolveFirstSync = resolve;
      });
      let failTabRefresh = false;

      const bridge = makeBridge(async (name) => {
        if (name === 'sync_sources') {
          syncCalls += 1;
          if (syncCalls === 1) return firstSyncPromise;
          if (syncCalls === 2) return {};
          return {
            overall_status: 'ok',
            detected_ip_country: 'US',
            results: [
              {
                institution_id: '',
                status: 'ok',
                accounts_updated: 1,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: [],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
              {
                institution_id: '',
                status: 'ok',
                accounts_updated: 2,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: [],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
            ],
          };
        }
        if (name === 'app_get_dashboard_state') {
          dashboardStateCalls += 1;
          if (failTabRefresh) {
            throw new Error('Ledger temporarily locked');
          }
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            connections: makeConnections(),
          };
        }
        return {};
      });

      const connectionsSameLabel = makeConnections({
        country_groups: {
          US: { label: 'US', expected_ip_countries: ['US'] },
        },
      });

      const outerKeyDown = vi.fn();
      render(
        <div onKeyDown={outerKeyDown}>
          <App
            testBridge={bridge}
            initialState={{
              active_tab: 'connections',
              currency: 'USD',
              data_mode: 'live',
              connections: connectionsSameLabel,
            }}
          />
        </div>,
      );

      const syncUsBtn = screen.getByRole('button', { name: /Sync US \(US\)/i });
      // Rapid double-click must only trigger one sync_sources call
      fireEvent.click(syncUsBtn);
      fireEvent.click(syncUsBtn);
      expect(syncCalls).toBe(1);

      const drawer = screen.getByTestId('sync-status-drawer');
      // Avoid redundant "Syncing US (US)" when label equals code
      expect(within(drawer).getByText('Syncing US')).toBeInTheDocument();
      // Scrollable details body is keyboard-focusable and carries aria-busy while running
      const body = within(drawer).getByTestId('sync-drawer-body');
      expect(body).toHaveAttribute('tabindex', '0');
      expect(body).toHaveAttribute('aria-busy', 'true');

      // Pressing Escape while running + expanded collapses body and stops propagation
      fireEvent.keyDown(drawer, { key: 'Escape' });
      expect(within(drawer).queryByTestId('sync-drawer-body')).not.toBeInTheDocument();
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'running');
      expect(outerKeyDown).not.toHaveBeenCalled();

      // Pressing Escape while running + ALREADY collapsed must bubble to outer handlers
      fireEvent.keyDown(drawer, { key: 'Escape' });
      expect(outerKeyDown).toHaveBeenCalledTimes(1);

      // Resolve first sync while post-sync tab refresh rejects
      failTabRefresh = true;
      await act(async () => {
        resolveFirstSync({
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
        });
        await Promise.resolve();
      });

      await waitFor(() => {
        expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
      });
      // Completed drawer remains visible while top payload error banner surfaces refresh failure
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-tone', 'ok');
      expect(screen.getByRole('alert')).toHaveTextContent(/Ledger temporarily locked/i);

      // Second sync returns empty `{}` (prose-only/malformed) -> error state AND still refreshes active tab
      failTabRefresh = false;
      const callsBeforeIncomplete = dashboardStateCalls;
      fireEvent.click(syncUsBtn);
      await waitFor(() => {
        expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'error');
      });
      await waitFor(() => {
        expect(dashboardStateCalls).toBe(callsBeforeIncomplete + 1);
      });

      const errDrawer = screen.getByTestId('sync-status-drawer');
      const alertNode = within(errDrawer).getByRole('alert');
      const alertTextWhenExpanded = alertNode.textContent;
      expect(alertNode).toHaveTextContent(/Sync US failed/i);
      expect(alertNode).toHaveTextContent(/incomplete sync response.*missing results/i);
      expect(within(errDrawer).getByTestId('sync-error-detail')).toHaveTextContent(
        /incomplete sync response.*missing results/i,
      );
      expect(errDrawer).not.toHaveTextContent(/no enabled sources/i);
      expect(within(errDrawer).queryByTestId('sync-error-collapsed')).not.toBeInTheDocument();

      // Collapsing error drawer keeps role="alert" text 100% invariant while showing visual preview outside live region
      fireEvent.click(within(errDrawer).getByRole('button', { name: 'Collapse sync details' }));
      expect(within(errDrawer).getByRole('alert').textContent).toBe(alertTextWhenExpanded);
      const collapsedErr = within(errDrawer).getByTestId('sync-error-collapsed');
      expect(collapsedErr).toHaveAttribute('aria-hidden', 'true');
      expect(collapsedErr).toHaveTextContent(/incomplete sync response.*missing results/i);

      // Third sync returns duplicate missing institution_ids -> renders cleanly with zero React key errors
      fireEvent.click(syncUsBtn);
      await waitFor(() => {
        expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
      });
      expect(within(screen.getByTestId('sync-status-drawer')).getAllByTestId('sync-result-unknown')).toHaveLength(2);
      expect(consoleErrorSpy).not.toHaveBeenCalled();
    } finally {
      consoleErrorSpy.mockRestore();
    }
  });

  it('labels browser_fallback, manual, sheets_bootstrap, and gdrive_folder sources as Manual rather than Syncing or Needs Auth', async () => {
    let resolveSync!: (value: Record<string, unknown>) => void;
    const syncPromise = new Promise<Record<string, unknown>>((resolve) => {
      resolveSync = resolve;
    });

    const manualConnections = makeConnections({
      institutions: [
        {
          id: 'trowe_401k',
          name: 'T. Rowe Price 401k',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'pending',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://www.troweprice.com',
          config: {},
          accounts_count: 1,
          is_fresh_24h: false,
          has_credentials: true,
        },
        {
          id: 'manual_pension',
          name: 'Manual Pension',
          connector_type: 'manual',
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
        {
          id: 'sheets_legacy',
          name: 'Legacy Sheets Bootstrap',
          connector_type: 'sheets_bootstrap',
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
        {
          id: 'gdrive_docs',
          name: 'Drive Statement Archive',
          connector_type: 'gdrive_folder',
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
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    });

    const bridge = makeBridge(async (name) => {
      if (name === 'sync_sources') return syncPromise;
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          connections: manualConnections,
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
          data_mode: 'live',
          connections: manualConnections,
        }}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Sync US \(United States\)/i }));

    // Running preview labels manual/portal/Drive connectors honestly instead of "Syncing…" or "Needs setup"
    const drawer = screen.getByTestId('sync-status-drawer');
    const body = within(drawer).getByTestId('sync-drawer-body');
    expect(within(body).getByText('Manual / portal download')).toBeInTheDocument();
    expect(within(body).getAllByText('Manual import')).toHaveLength(2);
    expect(within(body).getByText('Drive statement sync')).toBeInTheDocument();
    expect(within(body).queryByText('Syncing…')).not.toBeInTheDocument();
    expect(within(body).queryByText('Needs setup')).not.toBeInTheDocument();

    await act(async () => {
      resolveSync({
        overall_status: 'ok',
        detected_ip_country: null,
        results: [
          {
            institution_id: 'trowe_401k',
            status: 'needs_consent',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: [
              "Connector driver 'browser_fallback' is not yet active in this phase or requires statement/browser sync.",
            ],
            error: null,
            synced_at: '2026-12-01T20:00:00Z',
          },
          {
            institution_id: 'manual_pension',
            status: 'needs_consent',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: [
              "Connector driver 'manual' is not yet active in this phase or requires statement/browser sync.",
            ],
            error: null,
            synced_at: '2026-12-01T20:00:00Z',
          },
          {
            institution_id: 'sheets_legacy',
            status: 'needs_consent',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: [
              "Connector driver 'sheets_bootstrap' is not yet active in this phase or requires statement/browser sync.",
            ],
            error: null,
            synced_at: '2026-12-01T20:00:00Z',
          },
          {
            institution_id: 'gdrive_docs',
            status: 'needs_consent',
            accounts_updated: 0,
            holdings_updated: 0,
            transactions_added: 0,
            documents_ingested: 0,
            warnings: [
              "Connector driver 'gdrive_folder' is not yet active in this phase or requires statement/browser sync.",
            ],
            error: null,
            synced_at: '2026-12-01T20:00:00Z',
          },
        ],
      });
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });

    const completed = screen.getByTestId('sync-status-drawer');
    expect(completed).toHaveAttribute('data-sync-tone', 'info');
    expect(within(completed).getByText(/Sync US — manual \/ portal sources only/i)).toBeInTheDocument();
    expect(within(completed).getByText('4 manual')).toBeInTheDocument();
    expect(within(completed).queryByText('Needs Auth')).not.toBeInTheDocument();
    expect(within(completed).getAllByText('Manual')).toHaveLength(4);
  });

  it('triggers guided Browser Sync in chat from both SyncStatusDrawer and ConnectionsTab for browser_fallback institutions', async () => {
    const sendMessage = vi.fn().mockResolvedValue(undefined);
    const connections = {
      ...makeConnections(),
      imports_dir: 'C:\\Users\\example\\imports',
      institutions: [
        {
          id: 'ally_bank',
          name: 'Ally Bank',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: true,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://secure.ally.com',
          config_json: '{}',
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
        {
          id: 'manual_pension',
          name: 'Manual Pension',
          connector_type: 'manual',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config_json: '{}',
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
        {
          id: 'disabled_portal',
          name: 'Disabled Portal',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: false,
          enabled: false,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://example.com',
          config_json: '{}',
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    };
    const bridge: HostBridge = {
      ...makeBridge(async (name) => {
        if (name === 'sync_sources') {
          return {
            scope_type: 'country',
            scope_value: 'US',
            detected_ip_country: 'US',
            overall_status: 'ok',
            results: [
              {
                institution_id: 'ally_bank',
                status: 'needs_consent',
                accounts_updated: 0,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: [
                  "Connector driver 'browser_fallback' is not yet active in this phase or requires statement/browser sync.",
                ],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
              {
                institution_id: 'manual_pension',
                status: 'needs_consent',
                accounts_updated: 0,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: [
                  "Connector driver 'manual' is not yet active in this phase or requires statement/browser sync.",
                ],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
            ],
          };
        }
        if (name === 'app_get_dashboard_state') {
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            net_worth: SAMPLE_NET_WORTH,
            connections,
          };
        }
        return {};
      }),
      canMessage: true,
      sendMessage,
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections,
        }}
      />,
    );

    // Table row: enabled browser_fallback has active Browser Sync button; disabled one is disabled; manual has none
    const allyTableBtn = within(screen.getByRole('table')).getByRole('button', {
      name: 'Browser Sync for Ally Bank',
    });
    expect(allyTableBtn).toBeEnabled();
    const disabledTableBtn = within(screen.getByRole('table')).getByRole('button', {
      name: 'Browser Sync for Disabled Portal',
    });
    expect(disabledTableBtn).toBeDisabled();
    expect(
      within(screen.getByRole('table')).queryByRole('button', { name: 'Browser Sync for Manual Pension' }),
    ).not.toBeInTheDocument();

    fireEvent.click(allyTableBtn);
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledTimes(1);
    });
    const prompt = sendMessage.mock.calls[0][0] as string;
    expect(prompt).toContain('"Ally Bank"');
    expect(prompt).toContain('institution_id: ally_bank');
    expect(prompt).toContain('https://secure.ally.com/');
    expect(prompt).toContain('Verify my VPN matches US');
    expect(prompt).toContain('C:\\Users\\example\\imports\\manual\\ally_bank\\');
    expect(prompt).toContain('ingest_documents(source="browser_download")');
    expect(screen.getByText(/Requested guided browser sync for Ally Bank in chat/i)).toBeInTheDocument();

    // Sync US -> SyncStatusDrawer also renders Browser Sync only on browser_fallback rows
    fireEvent.click(screen.getByRole('button', { name: /Sync US/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });

    const drawer = screen.getByTestId('sync-status-drawer');
    const drawerAllyBtn = within(drawer).getByRole('button', { name: 'Browser Sync for Ally Bank' });
    expect(
      within(drawer).queryByRole('button', { name: 'Browser Sync for Manual Pension' }),
    ).not.toBeInTheDocument();

    fireEvent.click(drawerAllyBtn);
    await waitFor(() => {
      expect(sendMessage).toHaveBeenCalledTimes(2);
    });
    expect(sendMessage.mock.calls[1][0]).toBe(prompt);
    expect(within(drawer).getByTestId('sync-drawer-browser-notice')).toHaveTextContent(
      /Requested guided browser sync for Ally Bank in chat/i,
    );
  });

  it('hides Browser Sync buttons when bridge.canMessage is false and surfaces drawer sendMessage errors', async () => {
    const connections = {
      ...makeConnections(),
      institutions: [
        {
          id: 'ally_bank',
          name: 'Ally Bank',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://secure.ally.com',
          config_json: '{}',
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    };

    const syncUsResult = {
      scope_type: 'country',
      scope_value: 'US',
      detected_ip_country: 'US',
      overall_status: 'ok',
      results: [
        {
          institution_id: 'ally_bank',
          status: 'needs_consent',
          accounts_updated: 0,
          holdings_updated: 0,
          transactions_added: 0,
          documents_ingested: 0,
          warnings: [
            "Connector driver 'browser_fallback' is not yet active in this phase or requires statement/browser sync.",
          ],
          error: null,
          synced_at: '2026-12-01T20:00:00Z',
        },
      ],
    };

    const makeTestBridge = (canMessage: boolean, sendMessageMock?: HostBridge['sendMessage']): HostBridge => ({
      ...makeBridge(async (name) => {
        if (name === 'sync_sources') return syncUsResult;
        if (name === 'app_get_dashboard_state') {
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            net_worth: SAMPLE_NET_WORTH,
            connections,
          };
        }
        return {};
      }),
      canMessage,
      ...(sendMessageMock ? { sendMessage: sendMessageMock } : {}),
    });

    const { unmount } = render(
      <App
        testBridge={makeTestBridge(false)}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections,
        }}
      />,
    );
    expect(screen.queryByRole('button', { name: 'Browser Sync for Ally Bank' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Sync US/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });
    expect(
      within(screen.getByTestId('sync-status-drawer')).queryByRole('button', {
        name: 'Browser Sync for Ally Bank',
      }),
    ).not.toBeInTheDocument();
    unmount();

    const failingBridge = makeTestBridge(
      true,
      vi.fn().mockRejectedValue(new Error('chat bridge disconnected')),
    );
    render(
      <App
        testBridge={failingBridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections,
        }}
      />,
    );

    // Table button failure -> ConnectionsTab inline alert
    fireEvent.click(
      within(screen.getByRole('table')).getByRole('button', { name: 'Browser Sync for Ally Bank' }),
    );
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Could not trigger browser sync: chat bridge disconnected/i,
      );
    });

    // Drawer button failure -> App.tsx action error banner
    fireEvent.click(screen.getByRole('button', { name: /Sync US/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });
    fireEvent.click(
      within(screen.getByTestId('sync-status-drawer')).getByRole('button', {
        name: 'Browser Sync for Ally Bank',
      }),
    );
    await waitFor(() => {
      const alerts = screen.getAllByRole('alert').map((el) => el.textContent || '');
      expect(
        alerts.some((text) =>
          /Could not trigger browser sync for Ally Bank: chat bridge disconnected/i.test(text),
        ),
      ).toBe(true);
    });
  });

  it('guards Browser Sync against disabled drawer rows, supports vpn_mismatch/skipped_fresh/ok, prevents double-clicks, and drops late live->demo feedback', async () => {
    let allyEnabled = true;
    let currentMode: 'live' | 'demo' = 'live';
    let resolveSend!: () => void;
    const sendMessage = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveSend = resolve;
        }),
    );

    const buildConnections = (mode: 'live' | 'demo' = 'live') => ({
      ...makeConnections({ data_mode: mode }),
      institutions: [
        {
          id: 'ally_vpn',
          name: 'Ally VPN',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: true,
          enabled: allyEnabled,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: null,
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://secure.ally.com',
          config_json: '{}',
          accounts_count: 0,
          is_fresh_24h: false,
          has_credentials: false,
        },
        {
          id: 'fresh_portal',
          name: 'Fresh Portal',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: '2026-12-01T19:00:00Z',
          last_sync_status: 'ok',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://portal.example.com',
          config_json: '{}',
          accounts_count: 1,
          is_fresh_24h: true,
          has_credentials: false,
        },
        {
          id: 'ok_portal',
          name: 'OK Portal',
          connector_type: 'browser_fallback',
          country_group: 'US',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: '2026-12-01T20:00:00Z',
          last_sync_status: 'ok',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: 'https://ok.example.com',
          config_json: '{}',
          accounts_count: 1,
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    });

    const bridge: HostBridge = {
      ...makeBridge(async (name, args) => {
        if (name === 'sync_sources') {
          return {
            scope_type: 'country',
            scope_value: 'US',
            detected_ip_country: 'ES',
            overall_status: 'partial',
            results: [
              {
                institution_id: 'ally_vpn',
                status: 'vpn_mismatch',
                accounts_updated: 0,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: ['Detected IP ES does not match US.'],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
              {
                institution_id: 'fresh_portal',
                status: 'skipped_fresh',
                accounts_updated: 0,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 0,
                warnings: ['Synced within 24h.'],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
              {
                institution_id: 'ok_portal',
                status: 'ok',
                accounts_updated: 1,
                holdings_updated: 0,
                transactions_added: 0,
                documents_ingested: 1,
                warnings: [],
                error: null,
                synced_at: '2026-12-01T20:00:00Z',
              },
            ],
          };
        }
        if (name === 'app_toggle_institution') {
          if (args.institution_id === 'ally_vpn') {
            allyEnabled = Boolean(args.enabled);
          }
          return { status: 'updated' };
        }
        if (name === 'load_demo_data') {
          currentMode = 'demo';
          return { status: 'ok', data_mode: 'demo' };
        }
        if (name === 'app_get_dashboard_state') {
          return {
            server_api_version: EXPECTED_SERVER_API_VERSION,
            server_app_tools: [...REQUIRED_APP_TOOLS],
            data_mode: currentMode,
            net_worth: SAMPLE_NET_WORTH,
            connections: buildConnections(currentMode),
          };
        }
        return {};
      }),
      canMessage: true,
      sendMessage,
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: buildConnections('live'),
        }}
      />,
    );

    // 1. Sync US -> browser_fallback rows with vpn_mismatch, skipped_fresh, and ok all show Browser Sync
    fireEvent.click(screen.getByRole('button', { name: /Sync US/i }));
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });
    const drawer = screen.getByTestId('sync-status-drawer');
    expect(within(drawer).getByRole('button', { name: 'Browser Sync for Ally VPN' })).toBeInTheDocument();
    expect(within(drawer).getByRole('button', { name: 'Browser Sync for Fresh Portal' })).toBeInTheDocument();
    expect(within(drawer).getByRole('button', { name: 'Browser Sync for OK Portal' })).toBeInTheDocument();

    // 2. Double-clicking Browser Sync while pending only calls sendMessage once and marks button busy
    const drawerVpnBtn = within(drawer).getByRole('button', { name: 'Browser Sync for Ally VPN' });
    fireEvent.click(drawerVpnBtn);
    fireEvent.click(drawerVpnBtn);
    expect(sendMessage).toHaveBeenCalledTimes(1);
    expect(drawerVpnBtn).toHaveAttribute('aria-busy', 'true');
    expect(drawerVpnBtn).toHaveAttribute('aria-disabled', 'true');
    await act(async () => {
      resolveSend();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(within(drawer).getByTestId('sync-drawer-browser-notice')).toHaveTextContent(
        /Requested guided browser sync for Ally VPN in chat/i,
      );
    });

    // 3. Disabling Ally VPN in the table hides its Browser Sync button in the open drawer (no silent no-op)
    const allyRow = within(screen.getByRole('table')).getByText('Ally VPN').closest('tr')!;
    fireEvent.click(within(allyRow).getByRole('button', { name: 'Disable' }));
    await waitFor(() => {
      expect(
        within(screen.getByTestId('sync-status-drawer')).queryByRole('button', {
          name: 'Browser Sync for Ally VPN',
        }),
      ).not.toBeInTheDocument();
    });

    // 4. Starting Browser Sync from the table in Live mode and switching to Demo before it resolves drops late feedback
    fireEvent.click(
      within(screen.getByRole('table')).getByRole('button', { name: 'Browser Sync for Fresh Portal' }),
    );
    expect(sendMessage).toHaveBeenCalledTimes(2);
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText(/DEMO MODE/i)).toBeInTheDocument();
    });
    await act(async () => {
      resolveSend();
      await Promise.resolve();
    });
    expect(screen.queryByText(/Requested guided browser sync for Fresh Portal in chat/i)).not.toBeInTheDocument();
  });

  it('renders auto-triggered market_data_global result and fallback warnings inside a country sync response', () => {
    const session: SyncSessionState = {
      id: 42,
      country: 'US',
      countryLabel: 'United States',
      force: true,
      phase: 'completed',
      ipPreflightEnabled: true,
      startedAtMs: 1_000,
      finishedAtMs: 2_500,
      targets: [
        {
          institution_id: 'robinhood',
          name: 'Robinhood',
          connector_type: 'robinhood_mcp',
          require_vpn_match: true,
          is_fresh_24h: false,
          has_credentials: true,
        },
      ],
      overallStatus: 'ok',
      detectedIpCountry: 'US',
      results: [
        {
          institution_id: 'robinhood',
          status: 'ok',
          accounts_updated: 3,
          holdings_updated: 1,
          transactions_added: 168,
          documents_ingested: 0,
          warnings: [],
          error: null,
          synced_at: '2026-12-07T09:48:00Z',
        },
        {
          institution_id: 'market_data_global',
          status: 'ok',
          accounts_updated: 0,
          holdings_updated: 1,
          transactions_added: 0,
          documents_ingested: 0,
          warnings: ['VTWO missing market price (Yahoo quote unavailable); fell back to last known price 111.4400 USD from 2026-12-07.'],
          error: null,
          synced_at: '2026-12-07T09:48:01Z',
        },
      ],
      errorMessage: null,
    };

    render(
      <SyncStatusDrawer
        session={session}
        expanded={true}
        institutionNames={{
          robinhood: 'Robinhood',
          market_data_global: 'Daily Market Prices, FX & Benchmarks',
        }}
        institutionConnectors={{
          robinhood: 'robinhood_mcp',
          market_data_global: 'market_data',
        }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );

    const drawer = screen.getByTestId('sync-status-drawer');
    expect(drawer).toHaveAttribute('data-sync-tone', 'ok');
    expect(within(drawer).getByText('Daily Market Prices, FX & Benchmarks')).toBeInTheDocument();
    expect(within(drawer).getByText(/fell back to last known price 111\.4400 USD/i)).toBeInTheDocument();
  });
});
