import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import {
  DEFAULT_INSTITUTION_SORT,
  INSTITUTION_SORT_COLUMNS,
  InstitutionSortKey,
  InstitutionSortState,
  compareInstitutions,
  daysUntilConsentExpiry,
  formatInstitutionFreshnessLabel,
  getNextInstitutionSort,
  normalizeInstitutionStatus,
  parseInstitutionTimestampMs,
  sortInstitutions,
} from '../components/institutionTableSort';
import { ConnectionsPayload, HostBridge, InstitutionItem } from '../types';

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({})),
    sendMessage: vi.fn(async () => undefined),
    updateModelContext: vi.fn(async () => undefined),
    openLink: vi.fn(async () => undefined),
    ...overrides,
  };
}

function makeInst(overrides: Partial<InstitutionItem> & { id: string; name: string }): InstitutionItem {
  return {
    connector_type: 'ibkr_flex',
    country_group: 'US',
    require_vpn_match: true,
    enabled: true,
    sync_cadence_hours: 24,
    last_synced_at: '2026-12-07T08:00:00Z',
    last_sync_status: 'ok',
    last_sync_error: null,
    consent_expires_at: null,
    portal_url: null,
    config: {},
    is_fresh_24h: true,
    has_credentials: true,
    ...overrides,
  };
}

const SAMPLE_INSTITUTIONS: InstitutionItem[] = [
  makeInst({
    id: 'us_schwab',
    name: 'US Broker 10',
    country_group: 'US',
    connector_type: 'schwab_api',
    last_sync_status: 'ok',
    last_synced_at: '2026-12-07T10:00:00Z',
    is_fresh_24h: true,
    has_credentials: true,
  }),
  makeInst({
    id: 'es_openbank',
    name: 'Openbank Spain',
    country_group: 'ES',
    connector_type: 'enable_banking',
    last_sync_status: 'needs_consent',
    last_synced_at: '2026-11-15T09:00:00Z',
    consent_expires_at: '2026-12-01T00:00:00Z',
    is_fresh_24h: false,
    has_credentials: true,
  }),
  makeInst({
    id: 'global_market',
    name: 'Daily Market Prices',
    country_group: 'GLOBAL',
    connector_type: 'market_data',
    last_sync_status: null,
    last_synced_at: null,
    is_fresh_24h: false,
    has_credentials: true,
  }),
  makeInst({
    id: 'us_plaid',
    name: 'US Broker 2',
    country_group: 'us',
    connector_type: 'plaid',
    last_sync_status: 'error',
    last_synced_at: '2026-12-05T12:00:00Z',
    is_fresh_24h: false,
    has_credentials: false,
  }),
  makeInst({
    id: 'us_robinhood',
    name: 'Robinhood US',
    country_group: 'US',
    connector_type: 'robinhood_mcp',
    last_sync_status: 'vpn_mismatch',
    last_synced_at: '2026-12-06T12:00:00Z',
    is_fresh_24h: false,
    has_credentials: true,
  }),
  makeInst({
    id: 'eu_revolut',
    name: 'Revolut EU',
    country_group: 'EU',
    connector_type: 'enable_banking',
    last_sync_status: 'skipped_fresh',
    last_synced_at: '2026-12-07T10:00:00Z',
    consent_expires_at: '2027-03-01T00:00:00Z',
    is_fresh_24h: true,
    has_credentials: false,
  }),
];

function makeConnections(
  institutions: InstitutionItem[] = SAMPLE_INSTITUTIONS,
  overrides: Partial<ConnectionsPayload> = {},
): ConnectionsPayload {
  return {
    data_mode: 'demo',
    imports_dir: '/tmp/imports',
    ip_preflight_enabled: true,
    country_groups: {
      GLOBAL: { label: 'Global (No VPN Required)', expected_ip_countries: [] },
      US: { label: 'United States', expected_ip_countries: ['US'] },
      ES: { label: 'Spain / EU', expected_ip_countries: ['ES'] },
      EU: { label: 'European Union', expected_ip_countries: ['ES'] },
    },
    institutions,
    institutions_by_country: {},
    gdrive_folders: [],
    gdrive_standalone_oauth_configured: false,
    recent_documents: [],
    ...overrides,
  };
}

function getRowInstitutionIds(table: HTMLElement): string[] {
  const rows = within(table).getAllByRole('row').slice(1); // skip header row
  return rows.map((row) => {
    const code = row.querySelector('td:nth-child(2) code');
    return code?.textContent?.trim() ?? '';
  });
}

describe('institutionTableSort pure logic', () => {
  it('toggles direction when clicking the active column and resets to asc on a new column', () => {
    expect(getNextInstitutionSort(DEFAULT_INSTITUTION_SORT, 'country')).toEqual({
      key: 'country',
      direction: 'desc',
    });
    expect(getNextInstitutionSort({ key: 'country', direction: 'desc' }, 'country')).toEqual({
      key: 'country',
      direction: 'asc',
    });
    expect(getNextInstitutionSort({ key: 'country', direction: 'desc' }, 'status')).toEqual({
      key: 'status',
      direction: 'asc',
    });
  });

  it('sorts by country case-insensitively with natural numeric name tie-breaking and does not mutate input', () => {
    const before = SAMPLE_INSTITUTIONS.map((i) => i.id);
    const asc = sortInstitutions(SAMPLE_INSTITUTIONS, { key: 'country', direction: 'asc' });
    expect(SAMPLE_INSTITUTIONS.map((i) => i.id)).toEqual(before);
    expect(asc.map((i) => i.id)).toEqual([
      'es_openbank',
      'eu_revolut',
      'global_market',
      'us_robinhood',
      'us_plaid', // 'US Broker 2' before 'US Broker 10' via natural numeric sort
      'us_schwab',
    ]);

    const desc = sortInstitutions(SAMPLE_INSTITUTIONS, { key: 'country', direction: 'desc' });
    expect(desc.map((i) => i.id)).toEqual([
      'us_robinhood',
      'us_plaid',
      'us_schwab',
      'global_market',
      'eu_revolut',
      'es_openbank',
    ]);
  });

  it('sorts by institution name with natural numeric order, trimming, and deterministic case/id tie-breakers', () => {
    const dupes = [
      makeInst({ id: 'vanguard_b', name: 'Vanguard' }),
      makeInst({ id: 'vanguard_a', name: 'Vanguard' }),
      makeInst({ id: 'case_lower', name: 'alpha' }),
      makeInst({ id: 'case_upper', name: 'Alpha' }),
      makeInst({ id: 'dup_b', name: 'Same', country_group: 'US' }),
      makeInst({ id: 'dup_B', name: 'Same', country_group: 'US' }),
      makeInst({ id: 'bank_10', name: '  Bank 10  ' }),
      makeInst({ id: 'bank_2', name: 'Bank 2' }),
    ];
    expect(sortInstitutions(dupes, { key: 'name', direction: 'asc' }).map((i) => i.id)).toEqual([
      'case_upper', // 'Alpha' < 'alpha' by raw code unit
      'case_lower',
      'bank_2',
      'bank_10',
      'dup_B', // 'dup_B' < 'dup_b' by raw id code unit
      'dup_b',
      'vanguard_a',
      'vanguard_b',
    ]);
    expect(sortInstitutions(dupes, { key: 'name', direction: 'desc' }).map((i) => i.id)).toEqual([
      'vanguard_a',
      'vanguard_b',
      'dup_B',
      'dup_b',
      'bank_10',
      'bank_2',
      'case_upper',
      'case_lower',
    ]);
  });

  it('sorts by connector alphabetically', () => {
    const asc = sortInstitutions(SAMPLE_INSTITUTIONS, { key: 'connector', direction: 'asc' });
    expect(asc.map((i) => i.id)).toEqual([
      'es_openbank', // enable_banking (Openbank before Revolut)
      'eu_revolut',
      'global_market', // market_data
      'us_plaid', // plaid
      'us_robinhood', // robinhood_mcp
      'us_schwab', // schwab_api
    ]);
  });

  it('sorts by status using attention-first severity order, normalizing case/whitespace and guarding prototype keys', () => {
    const withStatuses = [
      ...SAMPLE_INSTITUTIONS,
      makeInst({ id: 'ws_pending', name: 'Whitespace Pending', last_sync_status: '   ' }),
      makeInst({ id: 'padded_ok', name: 'Padded OK', last_sync_status: '  OK ' }),
      makeInst({ id: 'upper_err', name: 'Upper Error', last_sync_status: 'Error' }),
      makeInst({ id: 'unk_a', name: 'Unknown A', last_sync_status: 'auth_retry' }),
      makeInst({ id: 'unk_ctor', name: 'Unknown Ctor', last_sync_status: 'constructor' }),
      makeInst({ id: 'unk_proto', name: 'Unknown Proto', last_sync_status: '__proto__' }),
      makeInst({ id: 'unk_z', name: 'Unknown Z', last_sync_status: 'zz_custom' }),
    ];
    const asc = sortInstitutions(withStatuses, { key: 'status', direction: 'asc' });
    expect(asc.map((i) => i.id)).toEqual([
      'upper_err', // error (Upper Error < US Broker 2)
      'us_plaid', // error
      'us_robinhood', // vpn_mismatch
      'es_openbank', // needs_consent
      'global_market', // pending (null)
      'ws_pending', // pending ('   ')
      'unk_proto', // unknown rank 4: '__proto__' < 'auth_retry' < 'constructor' < 'zz_custom'
      'unk_a',
      'unk_ctor',
      'unk_z',
      'eu_revolut', // skipped_fresh
      'padded_ok', // ok (Padded OK < US Broker 10)
      'us_schwab', // ok
    ]);

    const desc = sortInstitutions(withStatuses, { key: 'status', direction: 'desc' });
    expect(desc.map((i) => i.id)).toEqual([
      'padded_ok', // ok
      'us_schwab', // ok
      'eu_revolut', // skipped_fresh
      'unk_z', // unknown reversed
      'unk_ctor',
      'unk_a',
      'unk_proto',
      'global_market', // pending
      'ws_pending',
      'es_openbank', // needs_consent
      'us_robinhood', // vpn_mismatch
      'upper_err', // error
      'us_plaid',
    ]);
  });

  it('sorts by freshness/consent urgency tiers (expired -> <14d -> Never -> stale -> fresh) and supports space-separated timestamps', () => {
    const refNowMs = Date.parse('2026-12-07T12:00:00Z');
    const items: InstitutionItem[] = [
      makeInst({
        id: 'fresh_expired_older',
        name: 'Fresh Expired Older',
        last_synced_at: '2026-12-07T11:30:00Z',
        consent_expires_at: '2026-12-01T00:00:00Z',
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'fresh_expired_recent',
        name: 'Fresh Expired Recent',
        last_synced_at: '2026-12-07T11:45:00Z',
        consent_expires_at: '2026-12-06T00:00:00Z',
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'fresh_warn_3d',
        name: 'Fresh Warn 3d',
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-10T00:00:00Z',
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'stale_warn_10d',
        name: 'Stale Warn 10d',
        last_synced_at: '2026-11-10T00:00:00Z',
        consent_expires_at: '2026-12-17T00:00:00Z',
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'never_null',
        name: 'Never Null',
        last_synced_at: null,
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'never_bad',
        name: 'Bad Timestamp',
        last_synced_at: 'not-a-valid-iso-date',
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'stale_space_iso',
        name: 'Stale Space ISO',
        last_synced_at: '2026-11-15 09:00:00Z',
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'stale_newer_than_fresh',
        name: 'Stale Newer Timestamp',
        last_synced_at: '2026-12-07T11:00:00Z',
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'fresh_null_ts',
        name: 'Fresh Null Timestamp',
        last_synced_at: null,
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'fresh_consent_14d_plus',
        name: 'Zeta Consent 30d',
        last_synced_at: '2026-12-07T09:00:00Z',
        consent_expires_at: '2027-01-06T00:00:00Z',
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'fresh_consent_later',
        name: 'Alpha Consent 120d',
        last_synced_at: '2026-12-07T09:00:00Z',
        consent_expires_at: '2027-04-06T00:00:00Z',
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'fresh_consent_bad',
        name: 'Beta Consent Invalid',
        last_synced_at: '2026-12-07T09:00:00Z',
        consent_expires_at: 'not-a-date',
        is_fresh_24h: true,
      }),
    ];

    const asc = sortInstitutions(items, { key: 'freshness', direction: 'asc' }, refNowMs);
    expect(asc.map((i) => i.id)).toEqual([
      'fresh_expired_older', // tier 0: expired longest
      'fresh_expired_recent', // tier 0: expired more recently
      'fresh_warn_3d', // tier 1: <14d expiring soonest (even though fresh!)
      'stale_warn_10d', // tier 1: <14d expiring later
      'never_bad', // tier 2: Never (Bad Timestamp < Never Null)
      'never_null',
      'stale_space_iso', // tier 3: stale 2026-11-15 (space-separated ISO parsed!)
      'stale_newer_than_fresh', // tier 3: stale newer timestamp (still before tier 4)
      'fresh_null_ts', // tier 4: fresh with null timestamp first within tier 4
      'fresh_consent_14d_plus', // tier 4: 09:00 + 30d consent (beats Alpha despite 'Zeta')
      'fresh_consent_later', // tier 4: 09:00 + 120d consent
      'fresh_consent_bad', // tier 4: 09:00 + invalid/null consent last
    ]);

    const desc = sortInstitutions(items, { key: 'freshness', direction: 'desc' }, refNowMs);
    expect(desc.map((i) => i.id)).toEqual([
      'fresh_consent_bad',
      'fresh_consent_later',
      'fresh_consent_14d_plus',
      'fresh_null_ts',
      'stale_newer_than_fresh',
      'stale_space_iso',
      'never_bad',
      'never_null',
      'stale_warn_10d',
      'fresh_warn_3d',
      'fresh_expired_recent',
      'fresh_expired_older',
    ]);
  });

  it('provides consistent shared normalization, timestamp parsing, consent-day, and freshness-label helpers', () => {
    const refNowMs = Date.parse('2026-12-07T12:00:00Z');
    expect(normalizeInstitutionStatus('  OK ')).toBe('ok');
    expect(normalizeInstitutionStatus('   ')).toBe('pending');
    expect(normalizeInstitutionStatus(null)).toBe('pending');

    expect(parseInstitutionTimestampMs('2026-12-07 10:00:00Z')).toBe(Date.parse('2026-12-07T10:00:00Z'));
    expect(parseInstitutionTimestampMs('not-a-date')).toBeNull();
    expect(parseInstitutionTimestampMs('   ')).toBeNull();

    expect(daysUntilConsentExpiry('2026-12-06T12:00:00Z', refNowMs)).toBe(-1);
    expect(daysUntilConsentExpiry('2026-12-07T11:59:59Z', refNowMs)).toBe(0); // -0 clamped to +0
    expect(daysUntilConsentExpiry('2026-12-07T12:00:00Z', refNowMs)).toBe(0);
    expect(daysUntilConsentExpiry('2026-12-07T12:00:01Z', refNowMs)).toBe(1);
    expect(daysUntilConsentExpiry('2026-12-10T12:00:00Z', refNowMs)).toBe(3);
    expect(daysUntilConsentExpiry('invalid', refNowMs)).toBeNull();

    expect(formatInstitutionFreshnessLabel({ is_fresh_24h: true, last_synced_at: null })).toBe('Fresh (<24h)');
    expect(formatInstitutionFreshnessLabel({ is_fresh_24h: false, last_synced_at: '2026-12-05 08:30:00Z' })).toBe(
      '2026-12-05',
    );
    expect(formatInstitutionFreshnessLabel({ is_fresh_24h: false, last_synced_at: 'not-a-date' })).toBe('Never');
    expect(formatInstitutionFreshnessLabel({ is_fresh_24h: false, last_synced_at: null })).toBe('Never');
  });

  it('enforces exact consent urgency tier boundaries at 0d, 1d, 13d, and 14d', () => {
    const refNowMs = Date.parse('2026-12-07T12:00:00Z');
    const boundaryItems: InstitutionItem[] = [
      makeInst({
        id: 'consent_14d_fresh',
        name: 'Consent 14d Fresh',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-21T12:00:00Z', // exactly 14d -> Tier 4 (not < 14d)
      }),
      makeInst({
        id: 'never_row',
        name: 'Never Synced',
        is_fresh_24h: false,
        last_synced_at: null,
        consent_expires_at: null, // Tier 2
      }),
      makeInst({
        id: 'consent_13d_fresh',
        name: 'Consent 13d Fresh',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-20T12:00:00Z', // 13d -> Tier 1 (< 14d)
      }),
      makeInst({
        id: 'consent_1d_fresh',
        name: 'Consent 1d Fresh',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-07T12:00:01Z', // +1s -> 1d -> Tier 1
      }),
      makeInst({
        id: 'consent_0d_exact',
        name: 'Consent 0d Exact',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-07T12:00:00Z', // exactly now -> 0d -> Tier 0 (Expired)
      }),
      makeInst({
        id: 'consent_0d_just_past',
        name: 'Consent 0d Just Past',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-07T11:59:59Z', // -1s -> 0d -> Tier 0 (Expired, earlier than exact)
      }),
    ];

    const asc = sortInstitutions(boundaryItems, { key: 'freshness', direction: 'asc' }, refNowMs);
    expect(asc.map((i) => i.id)).toEqual([
      'consent_0d_just_past', // Tier 0
      'consent_0d_exact', // Tier 0
      'consent_1d_fresh', // Tier 1
      'consent_13d_fresh', // Tier 1
      'never_row', // Tier 2 (sorts between 13d and 14d!)
      'consent_14d_fresh', // Tier 4
    ]);
  });

  it('sorts by auth (Needs Setup before Ready in asc, Ready first in desc) with full name tie-breaking', () => {
    const asc = sortInstitutions(SAMPLE_INSTITUTIONS, { key: 'auth', direction: 'asc' });
    expect(asc.map((i) => i.id)).toEqual([
      'eu_revolut',
      'us_plaid',
      'global_market',
      'es_openbank',
      'us_robinhood',
      'us_schwab',
    ]);

    const desc = sortInstitutions(SAMPLE_INSTITUTIONS, { key: 'auth', direction: 'desc' });
    expect(desc.map((i) => i.id)).toEqual([
      'global_market',
      'es_openbank',
      'us_robinhood',
      'us_schwab',
      'eu_revolut',
      'us_plaid',
    ]);
  });

  it('satisfies strict weak ordering (antisymmetry, transitivity, and input-order invariance) across clean and adversarial inputs', () => {
    const refNowMs = Date.parse('2026-12-07T12:00:00Z');
    const adversarial: InstitutionItem[] = [
      ...SAMPLE_INSTITUTIONS,
      makeInst({ id: 'adv_case_u', name: 'Alpha', country_group: ' US ', last_sync_status: 'constructor' }),
      makeInst({ id: 'adv_case_l', name: 'alpha', country_group: 'us', last_sync_status: '__proto__' }),
      makeInst({ id: 'adv_dup_B', name: 'Dup', country_group: '', connector_type: '', last_sync_status: '  ' }),
      makeInst({ id: 'adv_dup_b', name: 'Dup', country_group: '', connector_type: '', last_sync_status: 'zz_custom' }),
      makeInst({
        id: 'adv_fresh_null',
        name: 'Fresh Null',
        is_fresh_24h: true,
        last_synced_at: null,
        consent_expires_at: 'bad-date',
        last_sync_status: 'auth_retry',
      }),
      makeInst({
        id: 'adv_warn_consent',
        name: 'Warn Consent',
        is_fresh_24h: true,
        last_synced_at: '2026-12-07 11:00:00Z',
        consent_expires_at: '2026-12-12T00:00:00Z',
      }),
    ];
    const keys: InstitutionSortKey[] = INSTITUTION_SORT_COLUMNS.map((c) => c.key);
    const reversed = [...adversarial].reverse();
    const rotated = [...adversarial.slice(5), ...adversarial.slice(0, 5)];

    for (const key of keys) {
      for (const direction of ['asc', 'desc'] as const) {
        const sort: InstitutionSortState = { key, direction };
        const expected = sortInstitutions(adversarial, sort, refNowMs).map((i) => i.id);
        expect(sortInstitutions(reversed, sort, refNowMs).map((i) => i.id)).toEqual(expected);
        expect(sortInstitutions(rotated, sort, refNowMs).map((i) => i.id)).toEqual(expected);

        for (const a of adversarial) {
          expect(compareInstitutions(a, a, sort, refNowMs)).toBe(0);
          for (const b of adversarial) {
            const ab = compareInstitutions(a, b, sort, refNowMs);
            const ba = compareInstitutions(b, a, sort, refNowMs);
            expect(Number.isNaN(ab)).toBe(false);
            expect(Math.sign(ab)).toBe(ba === 0 ? 0 : -Math.sign(ba));
            for (const c of adversarial) {
              const bc = compareInstitutions(b, c, sort, refNowMs);
              const ac = compareInstitutions(a, c, sort, refNowMs);
              if (ab < 0 && bc < 0) expect(ac).toBeLessThan(0);
              if (ab === 0 && bc === 0) expect(ac).toBe(0);
            }
          }
        }
      }
    }
  });
});

describe('ConnectionsTab Linked Financial Institutions interactive column sorting', () => {
  const FIXED_NOW_MS = Date.parse('2026-12-07T12:00:00Z');
  let nowSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    nowSpy = vi.spyOn(Date, 'now').mockReturnValue(FIXED_NOW_MS);
  });

  afterEach(() => {
    nowSpy.mockRestore();
  });

  it('renders accessible sortable headers with Country ascending by default and Actions non-sortable', () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    const countryHeader = within(table).getByRole('columnheader', { name: 'Country' });
    expect(countryHeader).toHaveAttribute('aria-sort', 'ascending');

    for (const label of ['Institution', 'Connector', 'Status', 'Freshness / Consent', 'Auth']) {
      expect(within(table).getByRole('columnheader', { name: label })).toHaveAttribute('aria-sort', 'none');
    }

    const actionsHeader = within(table).getByRole('columnheader', { name: 'Actions' });
    expect(actionsHeader).not.toHaveAttribute('aria-sort');
    expect(within(actionsHeader).queryByRole('button')).not.toBeInTheDocument();

    expect(getRowInstitutionIds(table)).toEqual([
      'es_openbank',
      'eu_revolut',
      'global_market',
      'us_robinhood',
      'us_plaid',
      'us_schwab',
    ]);
  });

  it('sorts and toggles ascending/descending when clicking each sortable column header', () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });

    // Toggle Country -> descending
    fireEvent.click(within(table).getByRole('button', { name: 'Country' }));
    expect(within(table).getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'descending');
    expect(getRowInstitutionIds(table)[0]).toBe('us_robinhood');
    expect(getRowInstitutionIds(table).at(-1)).toBe('es_openbank');

    // Click Institution -> ascending, Country resets to none
    fireEvent.click(within(table).getByRole('button', { name: 'Institution' }));
    expect(within(table).getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'none');
    expect(within(table).getByRole('columnheader', { name: 'Institution' })).toHaveAttribute('aria-sort', 'ascending');
    expect(getRowInstitutionIds(table)).toEqual([
      'global_market', // Daily Market Prices
      'es_openbank', // Openbank Spain
      'eu_revolut', // Revolut EU
      'us_robinhood', // Robinhood US
      'us_plaid', // US Broker 2
      'us_schwab', // US Broker 10
    ]);

    // Click Institution again -> descending
    fireEvent.click(within(table).getByRole('button', { name: 'Institution' }));
    expect(within(table).getByRole('columnheader', { name: 'Institution' })).toHaveAttribute('aria-sort', 'descending');
    expect(getRowInstitutionIds(table)[0]).toBe('us_schwab');
    expect(getRowInstitutionIds(table).at(-1)).toBe('global_market');

    // Click Connector -> ascending
    fireEvent.click(within(table).getByRole('button', { name: 'Connector' }));
    expect(within(table).getByRole('columnheader', { name: 'Connector' })).toHaveAttribute('aria-sort', 'ascending');
    expect(getRowInstitutionIds(table)).toEqual([
      'es_openbank',
      'eu_revolut',
      'global_market',
      'us_plaid',
      'us_robinhood',
      'us_schwab',
    ]);

    // Click Status -> ascending (error first, ok last)
    fireEvent.click(within(table).getByRole('button', { name: 'Status' }));
    expect(within(table).getByRole('columnheader', { name: 'Status' })).toHaveAttribute('aria-sort', 'ascending');
    expect(getRowInstitutionIds(table)).toEqual([
      'us_plaid',
      'us_robinhood',
      'es_openbank',
      'global_market',
      'eu_revolut',
      'us_schwab',
    ]);

    // Click Freshness / Consent -> ascending (Expired consent first, Never next, Fresh last)
    fireEvent.click(within(table).getByRole('button', { name: 'Freshness / Consent' }));
    expect(within(table).getByRole('columnheader', { name: 'Freshness / Consent' })).toHaveAttribute(
      'aria-sort',
      'ascending',
    );
    expect(getRowInstitutionIds(table)[0]).toBe('es_openbank'); // Consent: Expired (Tier 0)
    expect(getRowInstitutionIds(table)[1]).toBe('global_market'); // Never (Tier 2)
    expect(getRowInstitutionIds(table).at(-1)).toBe('us_schwab'); // Fresh without consent expiry (Tier 4)

    // Click Auth -> ascending (Needs Setup first), then descending (Ready first)
    fireEvent.click(within(table).getByRole('button', { name: 'Auth' }));
    expect(within(table).getByRole('columnheader', { name: 'Auth' })).toHaveAttribute('aria-sort', 'ascending');
    expect(getRowInstitutionIds(table).slice(0, 2)).toEqual(['eu_revolut', 'us_plaid']);

    fireEvent.click(within(table).getByRole('button', { name: 'Auth' }));
    expect(within(table).getByRole('columnheader', { name: 'Auth' })).toHaveAttribute('aria-sort', 'descending');
    expect(getRowInstitutionIds(table).slice(-2)).toEqual(['eu_revolut', 'us_plaid']);
  });

  it('preserves active sort when connections data refreshes after toggling an institution', async () => {
    const updated = SAMPLE_INSTITUTIONS.map((inst) =>
      inst.id === 'us_plaid' ? { ...inst, last_sync_status: 'ok', is_fresh_24h: true } : inst,
    );
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_toggle_institution') return { status: 'ok' };
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: 9,
          connections: makeConnections(updated),
        };
      }
      return {};
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(),
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    fireEvent.click(within(table).getByRole('button', { name: 'Status' }));
    expect(getRowInstitutionIds(table)[0]).toBe('us_plaid');

    // Trigger a refresh via row Disable button; active Status asc sort should remain and move us_plaid to ok
    const firstRow = within(table).getAllByRole('row')[1];
    fireEvent.click(within(firstRow).getByRole('button', { name: 'Disable' }));

    await waitFor(() => {
      expect(getRowInstitutionIds(table)[0]).toBe('us_robinhood');
    });
    expect(within(table).getByRole('columnheader', { name: 'Status' })).toHaveAttribute('aria-sort', 'ascending');
    expect(getRowInstitutionIds(table).slice(-2)).toEqual(['us_plaid', 'us_schwab']);
  });

  it('handles an empty institutions list without errors', () => {
    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections([]),
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    expect(within(table).getAllByRole('row')).toHaveLength(1); // header row only
    fireEvent.click(within(table).getByRole('button', { name: 'Institution' }));
    expect(within(table).getByRole('columnheader', { name: 'Institution' })).toHaveAttribute('aria-sort', 'ascending');
  });

  it('transitions cleanly from connections=null loading state to loaded sorted table and preserves sort across demo->live switch', async () => {
    const liveInstitutions = [
      makeInst({ id: 'live_z', name: 'Zeta Live Bank', country_group: 'US' }),
      makeInst({ id: 'live_a', name: 'Alpha Live Bank', country_group: 'ES' }),
    ];
    let mode: 'demo' | 'live' = 'demo';
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'switch_data_mode') {
        mode = 'live';
        return { status: 'ok', mode: 'live' };
      }
      if (name === 'app_get_dashboard_state') {
        return {
          server_api_version: 9,
          data_mode: mode,
          connections:
            mode === 'demo'
              ? makeConnections()
              : makeConnections(liveInstitutions, { data_mode: 'live' }),
        };
      }
      return {};
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          data_mode: 'demo',
        }}
      />,
    );

    expect(screen.getByText(/Loading Connections/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Refresh Connections data/i }));

    const table = await screen.findByRole('table', { name: 'Linked Financial Institutions' });
    expect(within(table).getByRole('columnheader', { name: 'Country' })).toHaveAttribute('aria-sort', 'ascending');

    // Sort by Institution descending, then switch to Live Ledger -> sort stays active on new dataset
    fireEvent.click(within(table).getByRole('button', { name: 'Institution' }));
    fireEvent.click(within(table).getByRole('button', { name: 'Institution' }));
    expect(within(table).getByRole('columnheader', { name: 'Institution' })).toHaveAttribute('aria-sort', 'descending');

    fireEvent.click(screen.getByRole('button', { name: 'Switch to Live Ledger' }));
    await waitFor(() => {
      expect(getRowInstitutionIds(table)).toEqual(['live_z', 'live_a']);
    });
    expect(within(table).getByRole('columnheader', { name: 'Institution' })).toHaveAttribute('aria-sort', 'descending');
  });

  it('keeps rendered Status, Freshness, and Consent boundary badges aligned with sort normalization', () => {
    const quirky = [
      makeInst({
        id: 'ws_status',
        name: 'Whitespace Status Bank',
        last_sync_status: '   ',
        last_synced_at: 'not-a-date',
        consent_expires_at: '2026-12-07T12:00:00Z', // 0d -> Expired + warn
        is_fresh_24h: false,
      }),
      makeInst({
        id: 'warn_13d',
        name: 'Warn 13d Bank',
        last_sync_status: 'ok',
        last_synced_at: '2026-12-07T11:00:00Z',
        consent_expires_at: '2026-12-20T12:00:00Z', // 13d -> warn
        is_fresh_24h: true,
      }),
      makeInst({
        id: 'upper_ok',
        name: 'Uppercase OK Bank',
        last_sync_status: '  OK ',
        last_synced_at: '2026-12-05 08:30:00Z',
        consent_expires_at: '2026-12-21T12:00:00Z', // 14d -> not warn
        is_fresh_24h: false,
      }),
    ];

    render(
      <App
        testBridge={makeBridge()}
        initialState={{
          active_tab: 'connections',
          currency: 'USD',
          connections: makeConnections(quirky),
        }}
      />,
    );

    const table = screen.getByRole('table', { name: 'Linked Financial Institutions' });
    fireEvent.click(within(table).getByRole('button', { name: 'Status' }));
    const rows = within(table).getAllByRole('row').slice(1);
    // Row 0: ws_status -> normalized 'pending' + 'Never' + 'Consent: Expired' (warn)
    expect(rows[0].querySelector('td:nth-child(4)')?.textContent?.trim()).toBe('pending');
    expect(rows[0].querySelector('td:nth-child(5) > div')?.textContent?.trim()).toBe('Never');
    const expiredBadge = rows[0].querySelector('td:nth-child(5) .fp-badge');
    expect(expiredBadge?.textContent?.trim()).toBe('Consent: Expired');
    expect(expiredBadge?.className).toContain('fp-badge--warn');

    // Row 1: upper_ok ('Uppercase OK Bank' < 'Warn 13d Bank') -> normalized 'ok' with ok badge + '2026-12-05' + 'Consent: 14d left' (no warn)
    const okBadge = rows[1].querySelector('td:nth-child(4) .fp-badge');
    expect(okBadge?.textContent?.trim()).toBe('ok');
    expect(okBadge?.className).toContain('fp-badge--ok');
    expect(rows[1].querySelector('td:nth-child(5) > div')?.textContent?.trim()).toBe('2026-12-05');
    const okConsentBadge = rows[1].querySelector('td:nth-child(5) .fp-badge');
    expect(okConsentBadge?.textContent?.trim()).toBe('Consent: 14d left');
    expect(okConsentBadge?.className).not.toContain('fp-badge--warn');

    // Row 2: warn_13d -> 'Consent: 13d left' (warn)
    const warn13Badge = rows[2].querySelector('td:nth-child(5) .fp-badge');
    expect(warn13Badge?.textContent?.trim()).toBe('Consent: 13d left');
    expect(warn13Badge?.className).toContain('fp-badge--warn');
  });
});
