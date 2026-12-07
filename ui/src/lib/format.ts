/**
 * Shared display formatting and input-guard helpers.
 *
 * Tabs keep private copies of these today (see each helper's "Source" note). New code should
 * import from here; existing tabs move over one at a time so in-flight branches are not disrupted.
 */
import { formatSignedCurrency, type CurrencyCode } from '../types';

/** C0 controls, DEL and C1 controls. Source: AccountsTab, AllocationTab, TickerCategoryManager. */
export const CONTROL_CHAR_RE = /[\x00-\x1f\x7f-\x9f]/;

/** EUR→USD fallback used until a GLOBAL market-data sync caches a real rate (matches the server). */
export const DEFAULT_FX_USD_PER_EUR = 1.1;

/**
 * Return a usable USD-per-EUR rate: the given rate when it is a finite number above zero, else the
 * fallback. Replaces both `fx || 1.1` (which lets negative rates through) and `fx > 0 ? fx : 1.1`
 * (which lets `Infinity` through).
 */
export function resolveFx(rate: number | null | undefined): number {
  return typeof rate === 'number' && Number.isFinite(rate) && rate > 0 ? rate : DEFAULT_FX_USD_PER_EUR;
}

/**
 * Format a percentage value (already ×100) with fixed decimals, or `—` when missing or non-finite.
 * `signed` prefixes positive values with `+`. Source: AccountsTab `formatPct`.
 */
export function formatPct(val: number | null | undefined, decimals = 1, signed = false): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  return `${signed && val > 0 ? '+' : ''}${val.toFixed(decimals)}%`;
}

/**
 * Format an amount in its own (local) currency: `$`/`€` for USD/EUR, `£` for GBP, otherwise a
 * trailing ISO code. Blank codes fall back to USD. Source: RealEstateTab / SpendingTab
 * `formatLocalAmount` (identical apart from the default `decimals`, so callers pass it explicitly).
 */
export function formatLocalAmount(amount: number, currencyCode: string, decimals = 0): string {
  const code = (currencyCode || 'USD').toUpperCase();
  if (code === 'USD' || code === 'EUR') {
    return formatSignedCurrency(amount, code as CurrencyCode, decimals);
  }
  const absFormatted = Math.abs(amount).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
  const sign = amount < 0 ? '-' : '';
  if (code === 'GBP') return `${sign}£${absFormatted}`;
  return `${sign}${absFormatted} ${code}`;
}

/** Human-readable byte size (B / KB / MB, 1024-based). Source: BackupRestoreCard `formatByteSize`. */
export function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/** Message text for a caught value. Source: the `errMsg` closures in Connections/Planning/RealEstate/Spending/Tax tabs. */
export function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}
