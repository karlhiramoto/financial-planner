import type { TimeframeId } from '../../types';
import { formatPct } from '../../lib/format';

export const TIMEFRAMES: readonly TimeframeId[] = ['1M', '3M', 'YTD', '1Y', '3Y', '5Y', 'ALL'];

export const BENCHMARK_OPTIONS: ReadonlyArray<{ symbol: string; label: string; color: string }> = [
  { symbol: '^GSPC', label: 'S&P 500', color: '#3b82f6' },
  { symbol: '^NDX', label: 'Nasdaq-100', color: '#8b5cf6' },
  { symbol: 'VT', label: 'MSCI World', color: '#f59e0b' },
  { symbol: 'VGK', label: 'MSCI Europe', color: '#ec4899' },
  { symbol: 'AGG', label: 'US Bonds', color: '#64748b' },
  { symbol: '60/40', label: '60/40', color: '#10b981' },
];

export const BENCH_COLOR_MAP: Record<string, string> = Object.assign(
  Object.create(null) as Record<string, string>,
  Object.fromEntries(BENCHMARK_OPTIONS.map((b) => [b.symbol, b.color])),
  { CUSTOM: '#ea580c', Portfolio: '#0d9488' },
);

export const MONTH_LABELS: readonly string[] = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

export function fmtPct(val: number | null | undefined, signed = true, decimals = 2): string {
  return formatPct(val, decimals, signed);
}

export function fmtNum(val: number | null | undefined, decimals = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  const rounded = Number(val.toFixed(decimals));
  const safe = Object.is(rounded, -0) ? 0 : rounded;
  return safe.toFixed(decimals);
}

export function fmtSignedNum(val: number | null | undefined, decimals = 2): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  const rounded = Number(val.toFixed(decimals));
  if (rounded === 0) return (0).toFixed(decimals);
  return `${rounded > 0 ? '+' : ''}${rounded.toFixed(decimals)}`;
}

export function benchmarkShortLabel(symbol: string, fallback?: string): string {
  const found = BENCHMARK_OPTIONS.find((b) => b.symbol === symbol);
  if (found) return found.label;
  if (symbol === 'CUSTOM') return 'Custom Blend';
  return fallback || symbol;
}
