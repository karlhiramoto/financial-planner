import { InstitutionItem } from '../types';

export type InstitutionSortKey =
  | 'country'
  | 'name'
  | 'connector'
  | 'status'
  | 'freshness'
  | 'auth';

export type SortDirection = 'asc' | 'desc';

export interface InstitutionSortState {
  key: InstitutionSortKey;
  direction: SortDirection;
}

export const DEFAULT_INSTITUTION_SORT: InstitutionSortState = {
  key: 'country',
  direction: 'asc',
};

export const INSTITUTION_SORT_COLUMNS: ReadonlyArray<{
  key: InstitutionSortKey;
  label: string;
}> = [
  { key: 'country', label: 'Country' },
  { key: 'name', label: 'Institution' },
  { key: 'connector', label: 'Connector' },
  { key: 'status', label: 'Status' },
  { key: 'freshness', label: 'Freshness / Consent' },
  { key: 'auth', label: 'Auth' },
];

export const CONSENT_WARN_DAYS = 14;
const MS_PER_DAY = 1000 * 60 * 60 * 24;
const SPACE_ISO_DATETIME_RE = /^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)$/i;

const TEXT_COLLATOR = new Intl.Collator('en', {
  sensitivity: 'base',
  numeric: true,
});

const STATUS_SEVERITY_RANK: ReadonlyMap<string, number> = new Map([
  ['error', 0],
  ['vpn_mismatch', 1],
  ['needs_consent', 2],
  ['pending', 3],
  ['skipped_fresh', 5],
  ['ok', 6],
]);

function compareTextInsensitive(a: string, b: string): number {
  return TEXT_COLLATOR.compare(a.trim(), b.trim());
}

function compareCodeUnit(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

/** Canonical lowercase status label shared by Status cell rendering and sorting. */
export function normalizeInstitutionStatus(status: string | null | undefined): string {
  const trimmed = (status ?? '').trim().toLowerCase();
  return trimmed || 'pending';
}

/** Cross-engine ISO timestamp parser (normalizes `YYYY-MM-DD HH:MM...` space separator for Safari/JSC). */
export function parseInstitutionTimestampMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const trimmed = iso.trim();
  if (!trimmed) return null;
  const normalized = SPACE_ISO_DATETIME_RE.test(trimmed)
    ? trimmed.replace(SPACE_ISO_DATETIME_RE, '$1T$2')
    : trimmed;
  const ms = Date.parse(normalized);
  return Number.isFinite(ms) ? ms : null;
}

/** Whole days remaining until consent expiry (<= 0 means expired), shared by UI badge and sorting. */
export function daysUntilConsentExpiry(
  iso: string | null | undefined,
  nowMs: number = Date.now(),
): number | null {
  const ms = parseInstitutionTimestampMs(iso);
  if (ms === null) return null;
  const days = Math.ceil((ms - nowMs) / MS_PER_DAY);
  return days === 0 ? 0 : days;
}

/** Freshness cell label aligned with `compareFreshness` tier classification. */
export function formatInstitutionFreshnessLabel(inst: Pick<InstitutionItem, 'is_fresh_24h' | 'last_synced_at'>): string {
  if (inst.is_fresh_24h) return 'Fresh (<24h)';
  if (parseInstitutionTimestampMs(inst.last_synced_at) !== null) {
    return inst.last_synced_at!.trim().slice(0, 10);
  }
  return 'Never';
}

/** Auth cell label aligned with `getInstitutionAuthSortRank` / `comparePrimary(..., 'auth')`. */
export function formatInstitutionAuthLabel(
  inst: Pick<InstitutionItem, 'has_credentials'> & { connector_type?: string },
  keyringUnavailableState: 'locked' | 'unavailable' | false = false,
): string {
  if (inst.has_credentials) return 'Ready';
  if (inst.connector_type === 'gdrive_folder') {
    if (keyringUnavailableState === 'locked') return 'Optional OAuth (Locked)';
    if (keyringUnavailableState === 'unavailable') return 'Optional OAuth (Unavailable)';
    return 'Needs Setup';
  }
  if (keyringUnavailableState === 'locked') return 'Keyring Locked';
  if (keyringUnavailableState === 'unavailable') return 'Keyring Unavailable';
  return 'Needs Setup';
}

/**
 * Auth sort rank shared with `formatInstitutionAuthLabel`:
 *   0 = Needs Setup / Keyring Locked / Keyring Unavailable (attention first)
 *   1 = Optional OAuth (Locked / Unavailable) (`gdrive_folder` — plugin sync unaffected)
 *   2 = Ready
 */
export function getInstitutionAuthSortRank(
  inst: Pick<InstitutionItem, 'has_credentials'> & { connector_type?: string },
  keyringUnavailableState: 'locked' | 'unavailable' | false = false,
): number {
  if (inst.has_credentials) return 2;
  if (inst.connector_type === 'gdrive_folder' && keyringUnavailableState) return 1;
  return 0;
}

function compareStatus(a: InstitutionItem, b: InstitutionItem): number {
  const sa = normalizeInstitutionStatus(a.last_sync_status);
  const sb = normalizeInstitutionStatus(b.last_sync_status);
  const ra = STATUS_SEVERITY_RANK.get(sa) ?? 4;
  const rb = STATUS_SEVERITY_RANK.get(sb) ?? 4;
  if (ra !== rb) return ra - rb;
  const textCmp = compareTextInsensitive(sa, sb);
  if (textCmp !== 0) return textCmp;
  return compareCodeUnit(sa, sb);
}

function compareNullableNumberAsc(
  a: number | null,
  b: number | null,
  nullPosition: 'first' | 'last',
): number {
  if (a === null && b === null) return 0;
  if (a === null) return nullPosition === 'first' ? -1 : 1;
  if (b === null) return nullPosition === 'first' ? 1 : -1;
  return a < b ? -1 : a > b ? 1 : 0;
}

/**
 * Freshness / Consent urgency & sync-health tier:
 *   0 = Consent expired (<= 0d)
 *   1 = Consent expiring soon (< 14d warn badge)
 *   2 = Never synced (not within cadence & no parseable last_synced_at)
 *   3 = Stale (outside cadence with valid last_synced_at)
 *   4 = Fresh (within sync cadence)
 */
function getFreshnessTier(
  inst: InstitutionItem,
  syncMs: number | null,
  consentDays: number | null,
): number {
  if (consentDays !== null && consentDays <= 0) return 0;
  if (consentDays !== null && consentDays < CONSENT_WARN_DAYS) return 1;
  if (inst.is_fresh_24h) return 4;
  return syncMs !== null ? 3 : 2;
}

function compareFreshness(a: InstitutionItem, b: InstitutionItem, nowMs: number): number {
  const syncMsA = parseInstitutionTimestampMs(a.last_synced_at);
  const syncMsB = parseInstitutionTimestampMs(b.last_synced_at);
  const consentMsA = parseInstitutionTimestampMs(a.consent_expires_at);
  const consentMsB = parseInstitutionTimestampMs(b.consent_expires_at);
  const consentDaysA = daysUntilConsentExpiry(a.consent_expires_at, nowMs);
  const consentDaysB = daysUntilConsentExpiry(b.consent_expires_at, nowMs);

  const tierA = getFreshnessTier(a, syncMsA, consentDaysA);
  const tierB = getFreshnessTier(b, syncMsB, consentDaysB);
  if (tierA !== tierB) return tierA - tierB;

  // Inside consent-urgent tiers (0, 1), order by soonest expiry first, then sync timestamp.
  if (tierA <= 1) {
    const consentCmp = compareNullableNumberAsc(consentMsA, consentMsB, 'last');
    if (consentCmp !== 0) return consentCmp;
    return compareNullableNumberAsc(syncMsA, syncMsB, 'first');
  }

  // Inside sync-health tiers (2, 3, 4), order by sync timestamp, then consent expiry.
  const syncCmp = compareNullableNumberAsc(syncMsA, syncMsB, 'first');
  if (syncCmp !== 0) return syncCmp;
  return compareNullableNumberAsc(consentMsA, consentMsB, 'last');
}

function comparePrimary(
  a: InstitutionItem,
  b: InstitutionItem,
  key: InstitutionSortKey,
  nowMs: number,
  keyringUnavailableState: 'locked' | 'unavailable' | false = false,
): number {
  switch (key) {
    case 'country':
      return compareTextInsensitive(a.country_group ?? '', b.country_group ?? '');
    case 'name':
      return compareTextInsensitive(a.name ?? '', b.name ?? '');
    case 'connector':
      return compareTextInsensitive(a.connector_type ?? '', b.connector_type ?? '');
    case 'status':
      return compareStatus(a, b);
    case 'freshness':
      return compareFreshness(a, b, nowMs);
    case 'auth':
      return (
        getInstitutionAuthSortRank(a, keyringUnavailableState) -
        getInstitutionAuthSortRank(b, keyringUnavailableState)
      );
  }
}

function compareTieBreaker(a: InstitutionItem, b: InstitutionItem): number {
  const nameA = a.name ?? '';
  const nameB = b.name ?? '';
  const nameCmp = compareTextInsensitive(nameA, nameB);
  if (nameCmp !== 0) return nameCmp;
  const nameRawCmp = compareCodeUnit(nameA, nameB);
  if (nameRawCmp !== 0) return nameRawCmp;

  const idA = a.id ?? '';
  const idB = b.id ?? '';
  const idCmp = compareTextInsensitive(idA, idB);
  if (idCmp !== 0) return idCmp;
  return compareCodeUnit(idA, idB);
}

export function compareInstitutions(
  a: InstitutionItem,
  b: InstitutionItem,
  sort: InstitutionSortState,
  nowMs: number = Date.now(),
  keyringUnavailableState: 'locked' | 'unavailable' | false = false,
): number {
  const primary = comparePrimary(a, b, sort.key, nowMs, keyringUnavailableState);
  if (primary !== 0) {
    return sort.direction === 'asc' ? primary : -primary;
  }
  return compareTieBreaker(a, b);
}

export function sortInstitutions(
  institutions: ReadonlyArray<InstitutionItem>,
  sort: InstitutionSortState,
  nowMs: number = Date.now(),
  keyringUnavailableState: 'locked' | 'unavailable' | false = false,
): InstitutionItem[] {
  return [...institutions].sort((a, b) => compareInstitutions(a, b, sort, nowMs, keyringUnavailableState));
}

export function getNextInstitutionSort(
  current: InstitutionSortState,
  clickedKey: InstitutionSortKey,
): InstitutionSortState {
  if (current.key === clickedKey) {
    return {
      key: clickedKey,
      direction: current.direction === 'asc' ? 'desc' : 'asc',
    };
  }
  return {
    key: clickedKey,
    direction: 'asc',
  };
}
