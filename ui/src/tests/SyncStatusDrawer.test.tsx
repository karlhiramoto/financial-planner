import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App, EXPECTED_SERVER_API_VERSION, REQUIRED_APP_TOOLS } from '../App';
import { getRowSyncMode } from '../components/ConnectionsTab';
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
    // Country sync in flight must also gate automated row Sync buttons (without marking row aria-busy)
    const tableDuringCountry = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    const ibkrRowDuringCountry = within(tableDuringCountry).getByRole('button', {
      name: 'Sync Interactive Brokers US',
    });
    expect(ibkrRowDuringCountry).toBeDisabled();
    expect(ibkrRowDuringCountry).not.toHaveAttribute('aria-busy');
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
    const ibkrWhilePending = within(
      screen.getByRole('table', { name: 'Linked Financial Institutions' }),
    ).getByRole('button', { name: 'Sync Interactive Brokers US' });
    expect(ibkrWhilePending).toBeDisabled();
    expect(ibkrWhilePending).not.toHaveAttribute('aria-busy');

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
          connections: connsWithDisabledEs,
        };
      }
      return {};
    });

    const baseConns = makeConnections();
    const connsWithDisabledEs = {
      ...baseConns,
      institutions: [
        ...baseConns.institutions,
        {
          ...baseConns.institutions[0],
          id: 'disabled_es_bank',
          name: 'Disabled ES Bank',
          country_group: 'ES',
          enabled: false,
        },
      ],
    };

    render(
      <App
        testBridge={bridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: connsWithDisabledEs,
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
          portal_url: ' https://secure.ally.com ',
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
    expect(prompt.startsWith('/browser')).toBe(false);
    expect(prompt).toContain('external browser window by default');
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

  it('opens inline copyable browser sync helper in global view (canMessage=false), hides drawer Browser Sync, and surfaces drawer sendMessage errors', async () => {
    const connections = {
      ...makeConnections(),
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
          portal_url: ' https://secure.ally.com ',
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

    const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const writeTextMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: writeTextMock },
    });

    try {
      const globalBridge = makeTestBridge(false);
      const { unmount } = render(
        <App
          testBridge={globalBridge}
          initialState={{
            active_tab: 'connections',
            currency: 'USD',
            connections,
          }}
        />,
      );
      // In global view (canMessage=false), the table row renders Browser Sync and opens the inline browser sync helper
      const tableBrowserBtn = within(screen.getByRole('table')).getByRole('button', {
        name: 'Browser Sync for Ally Bank',
      });
      fireEvent.click(tableBrowserBtn);

      const helper = screen.getByTestId('sync-helper-panel');
      expect(helper).toHaveTextContent(/Verify US VPN first/i);
      const cmdBox = within(helper).getByLabelText('Browser sync command') as HTMLTextAreaElement;
      expect(cmdBox.value.startsWith('/browser')).toBe(false);
      expect(cmdBox.value).toContain('external browser window by default');
      expect(cmdBox.value).toContain('institution_id: ally_bank');

      fireEvent.click(within(helper).getByRole('button', { name: /Copy Browser Sync Command/i }));
      await waitFor(() => {
        expect(within(helper).getByRole('status')).toHaveTextContent(/Copied Browser sync command to clipboard/i);
      });
      expect(writeTextMock).toHaveBeenCalledWith(cmdBox.value);

      // Sandbox clipboard rejection falls back cleanly to manual copy guidance
      writeTextMock.mockRejectedValueOnce(new Error('Clipboard blocked'));
      fireEvent.click(within(helper).getByRole('button', { name: /Copy Browser Sync Command/i }));
      await waitFor(() => {
        expect(within(helper).getByRole('status')).toHaveTextContent(/Clipboard restricted in sandbox/i);
      });

      fireEvent.click(within(helper).getByRole('button', { name: /Open Portal/i }));
      expect(globalBridge.openLink).toHaveBeenCalledWith('https://secure.ally.com');

      // Escape closes helper and restores focus to row button
      fireEvent.keyDown(helper, { key: 'Escape' });
      await waitFor(() => {
        expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();
      });
      expect(document.activeElement).toBe(tableBrowserBtn);

      // SyncStatusDrawer still hides Browser Sync when canMessage=false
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

      // canOpenLinks=false hides Open Portal in helper, and undefined navigator.clipboard falls back cleanly
      delete (navigator as { clipboard?: unknown }).clipboard;
      const noLinkBridge: HostBridge = { ...makeTestBridge(false), canOpenLinks: false };
      const { unmount: unmountNoLink } = render(
        <App
          testBridge={noLinkBridge}
          initialState={{
            active_tab: 'connections',
            currency: 'USD',
            connections,
          }}
        />,
      );
      fireEvent.click(
        within(screen.getByRole('table', { name: 'Linked Financial Institutions' })).getByRole('button', {
          name: 'Browser Sync for Ally Bank',
        }),
      );
      const noLinkHelper = screen.getByTestId('sync-helper-panel');
      expect(within(noLinkHelper).queryByRole('button', { name: /Open Portal/i })).not.toBeInTheDocument();
      fireEvent.click(within(noLinkHelper).getByRole('button', { name: /Copy Browser Sync Command/i }));
      await waitFor(() => {
        expect(within(noLinkHelper).getByRole('status')).toHaveTextContent(/Clipboard restricted in sandbox/i);
      });
      unmountNoLink();
    } finally {
      if (originalClipboard) {
        Object.defineProperty(navigator, 'clipboard', originalClipboard);
      } else {
        delete (navigator as { clipboard?: unknown }).clipboard;
      }
    }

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
          portal_url: ' https://secure.ally.com ',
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
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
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

  it('syncs an individual automated institution row via sync_sources(institution_ids), honors Force, gates concurrent syncs, and restores focus', async () => {
    let resolveFirstSync!: (value: Record<string, unknown>) => void;
    const syncCalls: Array<Record<string, unknown>> = [];

    const bridge = makeBridge(async (name, args) => {
      if (name === 'sync_sources') {
        syncCalls.push(args);
        if (syncCalls.length === 1) {
          return new Promise<Record<string, unknown>>((resolve) => {
            resolveFirstSync = resolve;
          });
        }
        return {
          scope_type: 'institution',
          scope_value: 'schwab_us',
          detected_ip_country: 'US',
          overall_status: 'ok',
          results: [
            {
              institution_id: 'schwab_us',
              status: 'ok',
              accounts_updated: 1,
              holdings_updated: 4,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: null,
              synced_at: '2026-12-01T20:05:00Z',
            },
          ],
        };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: EXPECTED_SERVER_API_VERSION,
          server_app_tools: [...REQUIRED_APP_TOOLS],
          net_worth: SAMPLE_NET_WORTH,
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

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    const ibkrBtn = within(table).getByRole('button', { name: 'Sync Interactive Brokers US' });
    const schwabBtn = within(table).getByRole('button', { name: 'Sync Charles Schwab US' });
    const disabledBtn = within(table).getByRole('button', { name: 'Sync Disabled Broker' });
    const syncUsBtn = screen.getByRole('button', { name: /Sync US \(United States\)/i });

    expect(ibkrBtn).toBeEnabled();
    expect(schwabBtn).toBeEnabled();
    expect(disabledBtn).toBeDisabled();

    fireEvent.click(ibkrBtn);
    // Rapid second click while in-flight is ignored by pendingSyncCountRef guard
    fireEvent.click(ibkrBtn);
    expect(syncCalls).toEqual([{ institution_ids: ['ibkr_us'], force: false }]);

    const drawer = screen.getByTestId('sync-status-drawer');
    expect(drawer).toHaveAttribute('data-sync-phase', 'running');
    expect(within(drawer).getByText('Syncing Interactive Brokers US')).toBeInTheDocument();
    expect(within(drawer).getByText('US · ibkr_flex')).toBeInTheDocument();
    expect(ibkrBtn).toBeDisabled();
    expect(ibkrBtn).toHaveAttribute('aria-busy', 'true');
    expect(schwabBtn).toBeDisabled();
    expect(syncUsBtn).toBeDisabled();
    expect(syncUsBtn).not.toHaveAttribute('aria-busy');
    expect(syncUsBtn).toHaveTextContent('Sync US (United States)');
    expect(syncUsBtn).toHaveAttribute('title', 'Waiting for the current sync request to finish.');
    expect(screen.queryByText(/Waiting for the previous sync request to finish/i)).not.toBeInTheDocument();

    await act(async () => {
      resolveFirstSync({
        scope_type: 'institution',
        scope_value: 'ibkr_us',
        detected_ip_country: 'US',
        overall_status: 'ok',
        results: [
          {
            institution_id: 'ibkr_us',
            status: 'ok',
            accounts_updated: 2,
            holdings_updated: 10,
            transactions_added: 1,
            documents_ingested: 0,
            warnings: [],
            error: null,
            synced_at: '2026-12-01T20:01:00Z',
          },
        ],
      });
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(drawer).toHaveAttribute('data-sync-phase', 'completed');
    expect(drawer).toHaveAttribute('data-sync-tone', 'ok');
    expect(within(drawer).getByText('Sync Interactive Brokers US complete')).toBeInTheDocument();
    expect(ibkrBtn).toBeEnabled();
    expect(schwabBtn).toBeEnabled();

    fireEvent.click(within(drawer).getByRole('button', { name: 'Dismiss sync status' }));
    await waitFor(() => {
      expect(screen.queryByTestId('sync-status-drawer')).not.toBeInTheDocument();
    });
    expect(document.activeElement).toBe(ibkrBtn);

    // Force refresh checkbox applies to per-row Sync as well
    fireEvent.click(screen.getByLabelText(/Force refresh/i));
    fireEvent.click(schwabBtn);
    await waitFor(() => {
      expect(screen.getByTestId('sync-status-drawer')).toHaveAttribute('data-sync-phase', 'completed');
    });
    expect(syncCalls[1]).toEqual({ institution_ids: ['schwab_us'], force: true });
    expect(within(screen.getByTestId('sync-status-drawer')).getByText('Force')).toBeInTheDocument();
  });

  it('supports gdrive_folder row Sync (with double-click guard and global helper) and omits Sync on manual/sheets_bootstrap/teller rows', async () => {
    let resolveDriveMsg!: () => void;
    const sendMessage = vi.fn<(text: string) => Promise<void>>(
      () =>
        new Promise<void>((resolve) => {
          resolveDriveMsg = resolve;
        }),
    );

    const mixedConnections = makeConnections({
      institutions: [
        {
          id: 'statement_imports',
          name: 'Statement Imports (Drive / Local)',
          connector_type: 'gdrive_folder',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'pending',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          is_fresh_24h: false,
          has_credentials: false,
        },
        {
          id: 'manual_acct',
          name: 'Manual Account',
          connector_type: 'manual',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'ok',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          is_fresh_24h: true,
          has_credentials: true,
        },
        {
          id: 'sheets_legacy',
          name: 'Sheets Bootstrap',
          connector_type: 'sheets_bootstrap',
          country_group: 'GLOBAL',
          require_vpn_match: false,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'ok',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          is_fresh_24h: true,
          has_credentials: true,
        },
        {
          id: 'legacy_teller',
          name: 'Legacy Teller Bank',
          connector_type: 'teller',
          country_group: 'US',
          require_vpn_match: true,
          enabled: true,
          sync_cadence_hours: 24,
          last_synced_at: null,
          last_sync_status: 'error',
          last_sync_error: null,
          consent_expires_at: null,
          portal_url: null,
          config: {},
          is_fresh_24h: false,
          has_credentials: false,
        },
      ],
    });

    const { unmount } = render(
      <App
        testBridge={{ ...makeBridge(), canMessage: true, sendMessage }}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: mixedConnections,
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    expect(within(table).queryByRole('button', { name: /Sync Manual Account/i })).not.toBeInTheDocument();
    expect(within(table).queryByRole('button', { name: /Sync Sheets Bootstrap/i })).not.toBeInTheDocument();
    expect(within(table).queryByRole('button', { name: /Sync Legacy Teller Bank/i })).not.toBeInTheDocument();

    const driveRowBtn = within(table).getByRole('button', { name: 'Sync Statement Imports (Drive / Local)' });
    fireEvent.click(driveRowBtn);
    fireEvent.click(driveRowBtn);
    expect(sendMessage).toHaveBeenCalledTimes(1);
    expect(sendMessage.mock.calls[0][0]).toContain('gdrive readonly');
    expect(driveRowBtn).toHaveAttribute('aria-busy', 'true');
    expect(driveRowBtn).toHaveAttribute('aria-disabled', 'true');

    await act(async () => {
      resolveDriveMsg();
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(screen.getByText(/Requested Google Drive statement sync in chat/i)).toBeInTheDocument();
    });
    unmount();

    // Global mode (canMessage=false): clicking gdrive_folder Sync opens inline copyable Drive command helper
    render(
      <App
        testBridge={{ ...makeBridge(), canMessage: false }}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: mixedConnections,
        }}
      />,
    );
    const globalDriveBtn = within(
      screen.getByRole('table', { name: 'Linked Financial Institutions' }),
    ).getByRole('button', { name: 'Sync Statement Imports (Drive / Local)' });
    fireEvent.click(globalDriveBtn);
    const helper = screen.getByTestId('sync-helper-panel');
    expect((within(helper).getByLabelText('Google Drive sync command') as HTMLTextAreaElement).value).toContain(
      'gdrive readonly',
    );
    fireEvent.click(within(helper).getByRole('button', { name: /Close sync command helper/i }));
    await waitFor(() => {
      expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();
    });
  });

  it('normalizes connector_type in getRowSyncMode, auto-closes sync helper on disable/delete/mode-switch, guards Drive chat errors/mode-switch, and renders institution drawer headlines', async () => {
    // 1. getRowSyncMode handles case & whitespace normalization
    expect(getRowSyncMode(' Browser_Fallback ')).toBe('browser');
    expect(getRowSyncMode('GDRIVE_FOLDER')).toBe('gdrive');
    expect(getRowSyncMode(' MANUAL ')).toBe('none');
    expect(getRowSyncMode('Sheets_Bootstrap')).toBe('none');
    expect(getRowSyncMode('TELLER')).toBe('none');
    expect(getRowSyncMode(' IBKR_FLEX ')).toBe('automated');

    // 2. SyncStatusDrawer institution-scope headlines & empty states
    const { rerender, unmount: unmountDrawer } = render(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'ibkr_us',
          institutionName: 'IBKR US',
          phase: 'running',
          targets: [],
          results: [],
        })}
        expanded={true}
        institutionNames={{ ibkr_us: 'IBKR US' }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('Syncing IBKR US')).toBeInTheDocument();
    expect(screen.getByText('Checking enabled source…')).toBeInTheDocument();
    expect(screen.getByText('No enabled institution matched IBKR US.')).toBeInTheDocument();

    rerender(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'schwab_us',
          institutionName: 'Charles Schwab US',
          results: [
            {
              institution_id: 'schwab_us',
              status: 'skipped_fresh',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: ['Fresh'],
              error: null,
              synced_at: '2026-12-01T20:00:00Z',
            },
          ],
        })}
        expanded={true}
        institutionNames={{ schwab_us: 'Charles Schwab US' }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('Sync Charles Schwab US — fresh (<24h)')).toBeInTheDocument();

    rerender(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'ally_bank',
          institutionName: 'Ally Bank',
          results: [
            {
              institution_id: 'ally_bank',
              status: 'needs_consent',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: ["Connector driver 'browser_fallback' is not yet active in this phase."],
              error: null,
              synced_at: '',
            },
          ],
        })}
        expanded={true}
        institutionNames={{ ally_bank: 'Ally Bank' }}
        institutionConnectors={{ ally_bank: 'browser_fallback' }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('Sync Ally Bank — manual / portal source')).toBeInTheDocument();

    rerender(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'ibkr_us',
          institutionName: null,
          overallStatus: 'blocked_vpn',
          results: [
            {
              institution_id: 'ibkr_us',
              status: 'vpn_mismatch',
              accounts_updated: 0,
              holdings_updated: 0,
              transactions_added: 0,
              documents_ingested: 0,
              warnings: [],
              error: 'VPN mismatch',
              synced_at: '',
            },
          ],
        })}
        expanded={true}
        institutionNames={{}}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('Sync ibkr_us blocked by VPN')).toBeInTheDocument();

    rerender(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'ibkr_us',
          institutionName: 'IBKR US',
          phase: 'error',
          errorMessage: 'Connection refused',
          results: [],
        })}
        expanded={true}
        institutionNames={{ ibkr_us: 'IBKR US' }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('Sync IBKR US failed')).toBeInTheDocument();
    expect(screen.getByTestId('sync-error-detail')).toHaveTextContent('Connection refused');

    rerender(
      <SyncStatusDrawer
        session={makeSession({
          scopeType: 'institution',
          institutionId: 'ibkr_us',
          institutionName: 'IBKR US',
          results: [],
        })}
        expanded={true}
        institutionNames={{ ibkr_us: 'IBKR US' }}
        onToggleExpanded={vi.fn()}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText('No enabled institution matched IBKR US.')).toBeInTheDocument();
    unmountDrawer();

    // 3. Auto-close sync-helper-panel on disable, delete, and Live<->Demo mode switch (canMessage=false)
    let allyEnabled = true;
    let portalDeleted = false;
    let currentMode: 'live' | 'demo' = 'live';
    const buildHelperConnections = (mode: 'live' | 'demo') =>
      makeConnections({
        data_mode: mode,
        institutions: [
          ...(portalDeleted
            ? []
            : [
                {
                  id: 'ally_bank',
                  name: 'Ally Bank',
                  connector_type: 'browser_fallback',
                  country_group: 'US',
                  require_vpn_match: false,
                  enabled: allyEnabled,
                  sync_cadence_hours: 24,
                  last_synced_at: null,
                  last_sync_status: null,
                  last_sync_error: null,
                  consent_expires_at: null,
                  portal_url: 'https://user:secret@bad.example.com',
                  config: {},
                  is_fresh_24h: false,
                  has_credentials: false,
                },
              ]),
          {
            id: 'drive_global',
            name: 'Drive Statements',
            connector_type: 'gdrive_folder',
            country_group: 'GLOBAL',
            require_vpn_match: false,
            enabled: true,
            sync_cadence_hours: 24,
            last_synced_at: null,
            last_sync_status: null,
            last_sync_error: null,
            consent_expires_at: null,
            portal_url: null,
            config: {},
            is_fresh_24h: false,
            has_credentials: false,
          },
        ],
      });

    const helperBridge: HostBridge = {
      ...makeBridge(async (name, args) => {
        if (name === 'app_toggle_institution' && args.institution_id === 'ally_bank') {
          allyEnabled = Boolean(args.enabled);
          return { status: 'updated' };
        }
        if (name === 'app_delete_institution' && args.institution_id === 'ally_bank') {
          portalDeleted = true;
          return { status: 'deleted', deleted_accounts: 0 };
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
            connections: buildHelperConnections(currentMode),
          };
        }
        return {};
      }),
      canMessage: false,
    };

    const { unmount } = render(
      <App
        testBridge={helperBridge}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: buildHelperConnections('live'),
        }}
      />,
    );

    const helperTable = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    fireEvent.click(within(helperTable).getByRole('button', { name: 'Browser Sync for Ally Bank' }));
    const openHelper = screen.getByTestId('sync-helper-panel');
    // Embedded-credential portal_url is suppressed from both prompt and Open Portal button, and require_vpn_match=false hides VPN badge
    expect(openHelper).not.toHaveTextContent(/Verify .* VPN first/i);
    expect(within(openHelper).queryByRole('button', { name: /Open Portal/i })).not.toBeInTheDocument();
    expect((within(openHelper).getByLabelText('Browser sync command') as HTMLTextAreaElement).value).not.toContain(
      'user:secret',
    );

    // Disable institution -> helper auto-closes
    const allyRow = within(helperTable).getByText('Ally Bank').closest('tr')!;
    fireEvent.click(within(allyRow).getByRole('button', { name: 'Disable' }));
    await waitFor(() => {
      expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();
    });

    // Re-enable -> open helper -> click Delete -> helper closes cleanly
    fireEvent.click(within(allyRow).getByRole('button', { name: 'Enable' }));
    await waitFor(() => {
      expect(within(helperTable).getByRole('button', { name: 'Browser Sync for Ally Bank' })).toBeEnabled();
    });
    fireEvent.click(within(helperTable).getByRole('button', { name: 'Browser Sync for Ally Bank' }));
    expect(screen.getByTestId('sync-helper-panel')).toBeInTheDocument();
    fireEvent.click(within(helperTable).getByRole('button', { name: 'Delete Ally Bank' }));
    expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();

    // Open gdrive helper -> Copy Sync Command with mocked clipboard -> switch Live -> Demo -> helper auto-closes
    const origClip = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const gdriveWriteMock = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: gdriveWriteMock },
    });
    try {
      fireEvent.click(within(helperTable).getByRole('button', { name: 'Sync Drive Statements' }));
      expect(screen.getByTestId('sync-helper-panel')).toBeInTheDocument();
      fireEvent.click(within(screen.getByTestId('sync-helper-panel')).getByRole('button', { name: 'Copy Sync Command' }));
      await waitFor(() => {
        expect(within(screen.getByTestId('sync-helper-panel')).getByRole('status')).toHaveTextContent(
          /Copied Drive sync command to clipboard/i,
        );
      });
    } finally {
      if (origClip) {
        Object.defineProperty(navigator, 'clipboard', origClip);
      } else {
        delete (navigator as { clipboard?: unknown }).clipboard;
      }
    }
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
      expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();
    });
    unmount();

    // 3b. Permissions Policy clipboardPolicyBlocked, execCommand('copy') fallback, and stale async clipboard cancellation
    const origClip2 = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    const origPermPolicy = Object.getOwnPropertyDescriptor(document, 'permissionsPolicy');
    const origExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    let resolveDeferredCopy!: () => void;
    let rejectDeferredCopy!: (err: Error) => void;
    const policyWriteMock = vi.fn(
      () =>
        new Promise<void>((resolve, reject) => {
          resolveDeferredCopy = resolve;
          rejectDeferredCopy = reject;
        }),
    );
    const allowsFeatureMock = vi.fn((feature: string) => feature !== 'clipboard-write');
    const execCommandMock = vi.fn(() => true);

    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: policyWriteMock },
    });
    Object.defineProperty(document, 'permissionsPolicy', {
      configurable: true,
      value: { allowsFeature: allowsFeatureMock },
    });
    Object.defineProperty(document, 'execCommand', {
      configurable: true,
      value: execCommandMock,
    });

    try {
      const { unmount: unmountPolicy } = render(
        <App
          testBridge={helperBridge}
          initialState={{
            active_tab: 'connections',
            currency: 'USD',
            data_mode: 'live',
            connections: buildHelperConnections('live'),
          }}
        />,
      );
      const policyTable = screen.getByRole('table', { name: 'Linked Financial Institutions' });
      fireEvent.click(within(policyTable).getByRole('button', { name: 'Sync Drive Statements' }));
      const policyHelper = screen.getByTestId('sync-helper-panel');

      // When permissionsPolicy blocks clipboard-write, navigator.clipboard.writeText is NOT called and execCommand('copy') succeeds
      fireEvent.click(within(policyHelper).getByRole('button', { name: 'Copy Sync Command' }));
      await waitFor(() => {
        expect(within(policyHelper).getByRole('status')).toHaveTextContent(/Copied Drive sync command to clipboard/i);
      });
      expect(allowsFeatureMock).toHaveBeenCalledWith('clipboard-write');
      expect(policyWriteMock).not.toHaveBeenCalled();
      expect(execCommandMock).toHaveBeenCalledWith('copy');

      // When execCommand returns false under blocked policy, falls back cleanly to sandbox notice
      execCommandMock.mockReturnValueOnce(false);
      fireEvent.click(within(policyHelper).getByRole('button', { name: 'Copy Sync Command' }));
      await waitFor(() => {
        expect(within(policyHelper).getByRole('status')).toHaveTextContent(/Clipboard restricted in sandbox/i);
      });

      // When policy allows clipboard-write, writeText rejects, and execCommand succeeds -> surfaces Copied!
      allowsFeatureMock.mockReturnValue(true);
      policyWriteMock.mockRejectedValueOnce(new Error('denied'));
      execCommandMock.mockReturnValueOnce(true);
      fireEvent.click(within(policyHelper).getByRole('button', { name: 'Copy Sync Command' }));
      await waitFor(() => {
        expect(within(policyHelper).getByRole('status')).toHaveTextContent(/Copied Drive sync command to clipboard/i);
      });

      // When writeText is pending and user closes helper, late resolution is ignored via syncHelperCopySeqRef
      fireEvent.click(within(policyHelper).getByRole('button', { name: 'Copy Sync Command' }));
      expect(policyWriteMock).toHaveBeenCalledTimes(2);
      fireEvent.click(within(policyHelper).getByRole('button', { name: 'Close sync command helper' }));
      expect(screen.queryByTestId('sync-helper-panel')).not.toBeInTheDocument();
      await act(async () => {
        resolveDeferredCopy();
        await Promise.resolve();
      });
      fireEvent.click(within(policyTable).getByRole('button', { name: 'Sync Drive Statements' }));
      expect(within(screen.getByTestId('sync-helper-panel')).getByRole('status')).toBeEmptyDOMElement();

      // When writeText is pending, user closes & reopens helper, and stale writeText rejects -> must NOT run execCommand or mutate status
      execCommandMock.mockClear();
      fireEvent.click(within(screen.getByTestId('sync-helper-panel')).getByRole('button', { name: 'Copy Sync Command' }));
      expect(policyWriteMock).toHaveBeenCalledTimes(3);
      fireEvent.click(within(screen.getByTestId('sync-helper-panel')).getByRole('button', { name: 'Close sync command helper' }));
      fireEvent.click(within(policyTable).getByRole('button', { name: 'Sync Drive Statements' }));
      await act(async () => {
        rejectDeferredCopy(new Error('late clipboard failure'));
        await Promise.resolve();
      });
      expect(execCommandMock).not.toHaveBeenCalled();
      expect(within(screen.getByTestId('sync-helper-panel')).getByRole('status')).toBeEmptyDOMElement();
      unmountPolicy();
    } finally {
      if (origClip2) Object.defineProperty(navigator, 'clipboard', origClip2);
      else delete (navigator as { clipboard?: unknown }).clipboard;
      if (origPermPolicy) Object.defineProperty(document, 'permissionsPolicy', origPermPolicy);
      else delete (document as { permissionsPolicy?: unknown }).permissionsPolicy;
      if (origExecCommand) Object.defineProperty(document, 'execCommand', origExecCommand);
      else delete (document as { execCommand?: unknown }).execCommand;
    }

    // 4. Drive chat error surfacing and late live->demo cancellation
    let driveShouldReject = true;
    let resolveLateDrive!: () => void;
    let driveMode: 'live' | 'demo' = 'live';
    const driveSendMock = vi.fn<(text: string) => Promise<void>>(() => {
      if (driveShouldReject) {
        return Promise.reject(new Error('chat offline'));
      }
      return new Promise<void>((resolve) => {
        resolveLateDrive = resolve;
      });
    });

    render(
      <App
        testBridge={{
          ...makeBridge(async (name) => {
            if (name === 'load_demo_data') {
              driveMode = 'demo';
              return { status: 'ok', data_mode: 'demo' };
            }
            if (name === 'app_get_dashboard_state') {
              return {
                server_api_version: EXPECTED_SERVER_API_VERSION,
                server_app_tools: [...REQUIRED_APP_TOOLS],
                data_mode: driveMode,
                net_worth: SAMPLE_NET_WORTH,
                connections: buildHelperConnections(driveMode),
              };
            }
            return {};
          }),
          canMessage: true,
          sendMessage: driveSendMock,
        }}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'live',
          connections: buildHelperConnections('live'),
        }}
      />,
    );

    const driveBtn = within(
      screen.getByRole('table', { name: 'Linked Financial Institutions' }),
    ).getByRole('button', { name: 'Sync Drive Statements' });
    fireEvent.click(driveBtn);
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not trigger chat sync: chat offline/i);
    });

    // Late resolution after live->demo mode switch drops feedback
    driveShouldReject = false;
    fireEvent.click(driveBtn);
    fireEvent.click(screen.getByRole('button', { name: /Load Isolated Demo Data/i }));
    await waitFor(() => {
      expect(screen.getByText('Demo Mode (Isolated)')).toBeInTheDocument();
    });
    await act(async () => {
      resolveLateDrive();
      await Promise.resolve();
    });
    expect(screen.queryByText(/Requested Google Drive statement sync in chat/i)).not.toBeInTheDocument();
  });
});
