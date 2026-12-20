/**
 * Leaf currency metadata and fallback FX constants shared across UI types and formatters.
 * Zero imports from other UI modules to prevent circular-initialization issues.
 */
export type CurrencyCode = 'USD' | 'EUR' | 'GBP' | 'CHF' | 'JPY';

export type FxRatesUsd = Partial<Record<CurrencyCode, number>>;

export interface CurrencyMeta {
  code: CurrencyCode;
  symbol: string;
  label: string;
  decimals: number;
}

export const SUPPORTED_CURRENCIES: readonly CurrencyCode[] = ['USD', 'EUR', 'GBP', 'CHF', 'JPY'];

export const CURRENCY_META: Record<CurrencyCode, CurrencyMeta> = {
  USD: { code: 'USD', symbol: '$', label: 'USD ($)', decimals: 0 },
  EUR: { code: 'EUR', symbol: '€', label: 'EUR (€)', decimals: 0 },
  GBP: { code: 'GBP', symbol: '£', label: 'GBP (£)', decimals: 0 },
  CHF: { code: 'CHF', symbol: 'CHF ', label: 'CHF', decimals: 0 },
  JPY: { code: 'JPY', symbol: '¥', label: 'JPY (¥)', decimals: 0 },
};

export const DEFAULT_FX_USD_PER_CCY: Record<CurrencyCode, number> = {
  USD: 1.0,
  EUR: 1.1,
  GBP: 1.27,
  CHF: 1.13,
  JPY: 1.0 / 150.0,
};

export function isCurrencyCode(value: unknown): value is CurrencyCode {
  return typeof value === 'string' && (SUPPORTED_CURRENCIES as readonly string[]).includes(value);
}
