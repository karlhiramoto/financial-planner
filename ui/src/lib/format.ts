/**
 * Shared display formatting and input-guard helpers.
 *
 * Tabs import these instead of keeping private copies; each helper's "Source" note names the
 * copy it replaced.
 */
import {
  CURRENCY_META,
  DEFAULT_FX_USD_PER_CCY,
  SUPPORTED_CURRENCIES,
  isCurrencyCode,
  type CurrencyCode,
  type FxRatesUsd,
} from './currency';

export function formatSignedCurrency(amount: number, currency: CurrencyCode, decimals = 0): string {
  const meta = CURRENCY_META[currency] ?? CURRENCY_META.USD;
  const effDecimals = currency === 'JPY' ? 0 : decimals;
  const abs = Math.abs(amount);
  const formatted = abs.toLocaleString('en-US', {
    minimumFractionDigits: effDecimals,
    maximumFractionDigits: effDecimals,
  });
  const isZero = !/[1-9]/.test(formatted);
  return `${amount < 0 && !isZero ? '-' : ''}${meta.symbol}${formatted}`;
}

export function resolveCurrencyFxRate(
  currency: CurrencyCode,
  fxUsdPerEurOrRates?: number | FxRatesUsd | null,
): number {
  if (currency === 'USD') return 1.0;
  if (typeof fxUsdPerEurOrRates === 'number') {
    if (currency === 'EUR' && Number.isFinite(fxUsdPerEurOrRates) && fxUsdPerEurOrRates > 0) {
      return fxUsdPerEurOrRates;
    }
    return DEFAULT_FX_USD_PER_CCY[currency];
  }
  if (fxUsdPerEurOrRates && typeof fxUsdPerEurOrRates === 'object') {
    const candidate = fxUsdPerEurOrRates[currency];
    if (typeof candidate === 'number' && Number.isFinite(candidate) && candidate > 0) {
      return candidate;
    }
  }
  return DEFAULT_FX_USD_PER_CCY[currency];
}

export function convertUsdToDisplay(
  usdAmount: number,
  currency: CurrencyCode,
  fxUsdPerEurOrRates?: number | FxRatesUsd | null,
): number {
  const rate = resolveCurrencyFxRate(currency, fxUsdPerEurOrRates);
  return currency === 'USD' ? usdAmount : usdAmount / rate;
}

export function formatMoney(
  usdAmount: number,
  currency: CurrencyCode,
  fxUsdPerEurOrRates: number | FxRatesUsd,
): string {
  const val = convertUsdToDisplay(usdAmount, currency, fxUsdPerEurOrRates);
  return formatSignedCurrency(val, currency, 0);
}

/** C0 controls, DEL and C1 controls. Source: AccountsTab, AllocationTab, TickerCategoryManager. */
export const CONTROL_CHAR_RE = /[\x00-\x1f\x7f-\x9f]/;

/** EUR→USD fallback used until a GLOBAL market-data sync caches a real rate (matches the server). */
export const DEFAULT_FX_USD_PER_EUR = DEFAULT_FX_USD_PER_CCY.EUR;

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
 * Build a complete 5-currency USD-per-unit FX map from an optional server `fx_rates_usd` object
 * and optional legacy `fx_usd_per_eur` fallback(s).
 */
export function resolveFxRates(
  fxRatesUsd?: FxRatesUsd | null,
  ...eurFallbacks: Array<number | null | undefined>
): Record<CurrencyCode, number> {
  const eurRate = resolveFx(fxRatesUsd?.EUR, ...eurFallbacks);
  const out: Record<CurrencyCode, number> = {
    USD: 1.0,
    EUR: eurRate,
    GBP: DEFAULT_FX_USD_PER_CCY.GBP,
    CHF: DEFAULT_FX_USD_PER_CCY.CHF,
    JPY: DEFAULT_FX_USD_PER_CCY.JPY,
  };
  if (fxRatesUsd && typeof fxRatesUsd === 'object') {
    for (const ccy of SUPPORTED_CURRENCIES) {
      if (ccy === 'USD') continue;
      const v = fxRatesUsd[ccy];
      if (typeof v === 'number' && Number.isFinite(v) && v > 0) {
        out[ccy] = v;
      }
    }
  }
  return out;
}

/**
 * Format an FX pair in standard market convention (`EUR/USD 1.1400`, `GBP/USD 1.2800`,
 * `CHF/USD 1.1300`, `USD/JPY 150.00`).
 */
export function formatFxPairLabel(
  currency: CurrencyCode,
  fxUsdPerEurOrRates?: number | FxRatesUsd | null,
): string {
  const target: CurrencyCode = currency === 'USD' ? 'EUR' : currency;
  const rate = resolveCurrencyFxRate(target, fxUsdPerEurOrRates);
  if (target === 'JPY') {
    return `USD/JPY ${(1 / rate).toFixed(2)}`;
  }
  return `${target}/USD ${rate.toFixed(4)}`;
}

/**
 * Compact currency tick formatter for chart axes (`$1.2M`, `€500k`, `£80k`, `CHF 120k`, `¥15M`).
 */
export function formatCompactCurrency(value: unknown, currency: CurrencyCode): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return '';
  const sym = (CURRENCY_META[currency] ?? CURRENCY_META.USD).symbol;
  const sign = n < 0 ? '-' : '';
  const abs = Math.abs(n);
  if (abs >= 1_000_000_000) return `${sign}${sym}${(abs / 1_000_000_000).toFixed(1)}B`;
  if (abs >= 1_000_000) return `${sign}${sym}${(abs / 1_000_000).toFixed(1)}M`;
  if (abs >= 1_000) return `${sign}${sym}${Math.round(abs / 1_000)}k`;
  return `${sign}${sym}${Math.round(abs)}`;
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
 * Format an amount in its own (local) currency: `$`, `€`, `£`, `CHF `, `¥` for supported display
 * currencies, otherwise a trailing ISO code. Blank/whitespace codes fall back to USD; non-finite
 * amounts render `—`; tiny negative values rounding to zero suppress `-`.
 */
export function formatLocalAmount(
  amount: number | null | undefined,
  currencyCode: string | null | undefined,
  decimals = 0,
): string {
  if (typeof amount !== 'number' || !Number.isFinite(amount)) return '—';
  const safeDecimals = clampDecimals(decimals, 0);
  const code = (typeof currencyCode === 'string' ? currencyCode : '').trim().toUpperCase() || 'USD';
  if (isCurrencyCode(code)) {
    const effDecimals = code === 'JPY' ? 0 : safeDecimals;
    const absFormatted = Math.abs(amount).toLocaleString('en-US', {
      minimumFractionDigits: effDecimals,
      maximumFractionDigits: effDecimals,
    });
    const isZero = !/[1-9]/.test(absFormatted);
    return formatSignedCurrency(isZero ? 0 : amount, code, effDecimals);
  }
  const absFormatted = Math.abs(amount).toLocaleString('en-US', {
    minimumFractionDigits: safeDecimals,
    maximumFractionDigits: safeDecimals,
  });
  const isZero = !/[1-9]/.test(absFormatted);
  const sign = amount < 0 && !isZero ? '-' : '';
  return `${sign}${absFormatted} ${code}`;
}

/**
 * Human-readable byte size (B / KB / MB, 1024-based), or `—` for negative or non-finite values.
 * Promotes values that round to `1024.0 KB` into `1.00 MB`. Source: BackupRestoreCard / ConnectionsTab `formatByteSize`.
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

/** Message text for a caught value. Source: tabs and App error-formatting helpers. */
export function errMsg(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}
