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

function normalizeStatus(status: string | null | undefined): string {
  const trimmed = (status ?? '').trim().toLowerCase();
  return trimmed || 'pending';
}

function compareStatus(a: InstitutionItem, b: InstitutionItem): number {
  const sa = normalizeStatus(a.last_sync_status);
  const sb = normalizeStatus(b.last_sync_status);
  const ra = STATUS_SEVERITY_RANK.get(sa) ?? 4;
  const rb = STATUS_SEVERITY_RANK.get(sb) ?? 4;
  if (ra !== rb) return ra - rb;
  const textCmp = compareTextInsensitive(sa, sb);
  if (textCmp !== 0) return textCmp;
  return compareCodeUnit(sa, sb);
}

function parseTimestampMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = Date.parse(iso);
  return Number.isFinite(ms) ? ms : null;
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

function compareFreshness(a: InstitutionItem, b: InstitutionItem): number {
  const syncMsA = parseTimestampMs(a.last_synced_at);
  const syncMsB = parseTimestampMs(b.last_synced_at);
  const tierA = a.is_fresh_24h ? 2 : syncMsA !== null ? 1 : 0;
  const tierB = b.is_fresh_24h ? 2 : syncMsB !== null ? 1 : 0;
  if (tierA !== tierB) return tierA - tierB;

  const syncCmp = compareNullableNumberAsc(syncMsA, syncMsB, 'first');
  if (syncCmp !== 0) return syncCmp;

  const consentMsA = parseTimestampMs(a.consent_expires_at);
  const consentMsB = parseTimestampMs(b.consent_expires_at);
  return compareNullableNumberAsc(consentMsA, consentMsB, 'last');
}

function comparePrimary(
  a: InstitutionItem,
  b: InstitutionItem,
  key: InstitutionSortKey,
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
      return compareFreshness(a, b);
    case 'auth':
      return (a.has_credentials ? 1 : 0) - (b.has_credentials ? 1 : 0);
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
): number {
  const primary = comparePrimary(a, b, sort.key);
  if (primary !== 0) {
    return sort.direction === 'asc' ? primary : -primary;
  }
  return compareTieBreaker(a, b);
}

export function sortInstitutions(
  institutions: ReadonlyArray<InstitutionItem>,
  sort: InstitutionSortState,
): InstitutionItem[] {
  return [...institutions].sort((a, b) => compareInstitutions(a, b, sort));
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
