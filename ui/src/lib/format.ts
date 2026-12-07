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

function clampDecimals(decimals: number, fallback: number): number {
  if (typeof decimals !== 'number' || !Number.isFinite(decimals)) return fallback;
  return Math.min(20, Math.max(0, Math.trunc(decimals)));
}

/**
 * Return the first finite, positive USD-per-EUR rate from `rate` and any `fallbacks`, else the
 * default fallback. Replaces `fx || 1.1` (which lets negative rates through), `fx > 0 ? fx : 1.1`
 * (which lets `Infinity` through), and multi-candidate chains in `TaxTab`/`PlanningTab`.
 */
export function resolveFx(
  rate: number | null | undefined,
  ...fallbacks: Array<number | null | undefined>
): number {
  if (typeof rate === 'number' && Number.isFinite(rate) && rate > 0) return rate;
  for (const candidate of fallbacks) {
    if (typeof candidate === 'number' && Number.isFinite(candidate) && candidate > 0) {
      return candidate;
    }
  }
  return DEFAULT_FX_USD_PER_EUR;
}

/**
 * Format a percentage value (already ×100) with fixed decimals, or `—` when missing or non-finite.
 * `signed` prefixes positive non-zero rounded values with `+`; tiny values rounding to zero never
 * render `-0.0%` or `+0.0%`. Source: AccountsTab `formatPct` (and AnalystTab/RealEstateTab `fmtPct`).
 */
export function formatPct(val: number | null | undefined, decimals = 1, signed = false): string {
  if (typeof val !== 'number' || !Number.isFinite(val)) return '—';
  const safeDecimals = clampDecimals(decimals, 1);
  const formatted = val.toFixed(safeDecimals);
  if (Number(formatted) === 0) return `${(0).toFixed(safeDecimals)}%`;
  return `${signed && val > 0 ? '+' : ''}${formatted}%`;
}

/**
 * Format an amount in its own (local) currency: `$`/`€` for USD/EUR, `£` for GBP, otherwise a
 * trailing ISO code. Blank/whitespace codes fall back to USD; non-finite amounts render `—`;
 * tiny negative values rounding to zero suppress `-`. Source: RealEstateTab / SpendingTab
 * `formatLocalAmount` (identical apart from the default `decimals`, so callers pass it explicitly).
 */
export function formatLocalAmount(
  amount: number | null | undefined,
  currencyCode: string | null | undefined,
  decimals = 0,
): string {
  if (typeof amount !== 'number' || !Number.isFinite(amount)) return '—';
  const safeDecimals = clampDecimals(decimals, 0);
  const code = (typeof currencyCode === 'string' ? currencyCode : '').trim().toUpperCase() || 'USD';
  const absFormatted = Math.abs(amount).toLocaleString('en-US', {
    minimumFractionDigits: safeDecimals,
    maximumFractionDigits: safeDecimals,
  });
  const isZero = !/[1-9]/.test(absFormatted);
  if (code === 'USD' || code === 'EUR') {
    return formatSignedCurrency(isZero ? 0 : amount, code as CurrencyCode, safeDecimals);
  }
  const sign = amount < 0 && !isZero ? '-' : '';
  if (code === 'GBP') return `${sign}£${absFormatted}`;
  return `${sign}${absFormatted} ${code}`;
}

/**
 * Human-readable byte size (B / KB / MB, 1024-based), or `—` for negative or non-finite values.
 * Promotes values that round to `1024.0 KB` into `1.00 MB`. Source: BackupRestoreCard `formatByteSize`.
 */
export function formatBytes(bytes: number | null | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '—';
  const whole = Math.round(bytes);
  if (whole < 1024) return `${whole} B`;
  const kb = bytes / 1024;
  const kbFormatted = kb.toFixed(1);
  if (Number(kbFormatted) < 1024) return `${kbFormatted} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

/** Message text for a caught value. Source: the `errMsg` closures in Connections/Planning/RealEstate/Spending/Tax tabs. */
export function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}
