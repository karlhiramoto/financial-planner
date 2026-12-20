import type { SpendingTabFilters } from './types';

export const WINDOWS: Array<SpendingTabFilters['window']> = ['30D', '90D', '6M', '12M', 'ALL'];

export const CUSTOM_CATEGORY_SENTINEL = '__custom__';

export const FALLBACK_STANDARD_CATEGORIES: readonly string[] = [
  'Groceries',
  'Dining',
  'Housing',
  'Utilities',
  'Transport',
  'Travel',
  'Shopping',
  'Subscriptions',
  'Healthcare',
  'Insurance',
  'Home Improvement',
  'Entertainment',
  'Fitness',
  'Personal Care',
  'Education',
  'Childcare',
  'Pets',
  'Gifts & Donations',
  'Taxes',
  'Fees',
  'Salary',
  'Rental Income',
  'Transfer',
  'FX Conversion',
  'Other',
];

export const DEFAULT_DISCLAIMER =
  'Spending analytics are computed locally from synced read-only banking/card records and historical FX rates. Verify tax-deductible or business expenses with your accountant.';

const CLIENT_PREFIX_RE =
  /^(?:compra\s+tarj\.?(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pago\s+(?:con\s+)?tarjeta(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pago\s+m[oó]vil(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pos\s+(?:debit|purchase|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|(?:debit|credit)\s+card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|ach\s+(?:debit|credit|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|recibo\s+|(?:sq|tst|sp|pp|paypal)\s*\*\s*)[\s:\-.]*/i;

const CLIENT_DYNAMIC_SPLIT_RE =
  /(?:#\s*\d+|\*{2,}\d+|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b|\b\d{4,}\b)/g;

const CLIENT_SINGLE_WORD_RE = /^[A-Za-z0-9]+$/;

export function inferTransferTxType(category: string): '' | 'transfer' | 'fx_conversion' {
  const lower = category.trim().toLowerCase();
  if (lower === 'transfer') return 'transfer';
  if (lower === 'fx conversion' || lower === 'fx_conversion') return 'fx_conversion';
  return '';
}

export function escapeRegexLiteral(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

export function suggestClientRulePattern(rawTarget: string): string {
  const trimmed = rawTarget.trim();
  if (!trimmed) return '';
  let strippedPrefix = trimmed.replace(/\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b/g, ' ').trim();
  for (let i = 0; i < 3; i += 1) {
    const next = strippedPrefix.replace(CLIENT_PREFIX_RE, '').trim();
    if (!next || next === strippedPrefix) break;
    strippedPrefix = next;
  }

  const rawSegments = strippedPrefix
    .split(CLIENT_DYNAMIC_SPLIT_RE)
    .map((seg) =>
      seg
        .replace(/^[\s\-*#/:,._]+|[\s\-*#/:,._]+$/g, '')
        .replace(/\s+/g, ' ')
        .trim(),
    )
    .filter((seg) => seg.length > 0);

  const boundedSegments: string[] = [];
  let charBudget = 0;
  for (const seg of rawSegments) {
    if (boundedSegments.length >= 4) break;
    const clipped = seg.length > 60 ? seg.slice(0, 60).trim() : seg;
    if (!clipped) continue;
    if (charBudget + clipped.length > 96 && boundedSegments.length > 0) break;
    boundedSegments.push(clipped);
    charBudget += clipped.length;
  }

  const candidates: string[] = [];
  if (boundedSegments.length === 1) {
    const seg = boundedSegments[0];
    const escapedSeg = escapeRegexLiteral(seg);
    if (CLIENT_SINGLE_WORD_RE.test(seg) && seg.length <= 6) {
      candidates.push(`\\b${escapedSeg}\\b`);
    }
    candidates.push(escapedSeg);
    if (seg.includes(' ')) {
      const parts = seg.split(/\s+/);
      if (parts.length - 1 <= 3) {
        candidates.push(parts.map(escapeRegexLiteral).join('\\s+'));
      }
    }
  } else if (boundedSegments.length >= 2) {
    candidates.push(boundedSegments.map(escapeRegexLiteral).join('.{0,16}?'));
    const spaceCount = boundedSegments.reduce((acc, seg) => acc + (seg.split(/\s+/).length - 1), 0);
    if (boundedSegments.length - 1 + spaceCount <= 3) {
      candidates.push(
        boundedSegments
          .map((seg) => (seg.includes(' ') ? seg.split(/\s+/).map(escapeRegexLiteral).join('\\s+') : escapeRegexLiteral(seg)))
          .join('.{0,16}?'),
      );
    }
  }

  const fallbackClipped = trimmed.slice(0, 72).trim();
  if (fallbackClipped) {
    candidates.push(escapeRegexLiteral(fallbackClipped));
  }

  for (const cand of candidates) {
    if (!cand || cand.length > 180) continue;
    try {
      if (new RegExp(cand, 'i').test(trimmed)) {
        return cand;
      }
    } catch {
      continue;
    }
  }
  return escapeRegexLiteral(trimmed.slice(0, 60).trim()).slice(0, 180);
}

export function formatPendingSkippedNote(res: unknown): string {
  if (!res || typeof res !== 'object') return '';
  const rec = res as Record<string, unknown>;
  const parts: string[] = [];
  const pendingCount = Number(rec.skipped_pending_tx_type_count || 0);
  if (Number.isFinite(pendingCount) && pendingCount > 0) {
    parts.push(`${pendingCount} pending row${pendingCount === 1 ? '' : 's'} kept pending until posted`);
  }
  const internalCount = Number(rec.skipped_internal_transfer_tx_type_count || 0);
  if (Number.isFinite(internalCount) && internalCount > 0) {
    parts.push(
      `${internalCount} paired internal transfer${internalCount === 1 ? '' : 's'} kept as transfer`,
    );
  }
  return parts.length > 0 ? ` (${parts.join('; ')})` : '';
}

export function formatCadence(cadence: string): string {
  const lower = cadence.toLowerCase();
  if (lower === 'monthly') return 'Monthly';
  if (lower === 'annual' || lower === 'yearly') return 'Annual';
  return cadence;
}

export function buildNextFilters(
  base: SpendingTabFilters,
  patch: Partial<SpendingTabFilters>,
): SpendingTabFilters {
  const merged: SpendingTabFilters = {
    window: patch.window ?? base.window,
    include_pending: patch.include_pending ?? base.include_pending,
  };
  const nextCategory = 'category' in patch ? patch.category : base.category;
  if (typeof nextCategory === 'string' && nextCategory.trim()) {
    merged.category = nextCategory.trim();
  }
  return merged;
}

export function parseNumericId(id: number | string): number | null {
  if (typeof id === 'number' && Number.isInteger(id) && id > 0) return id;
  if (typeof id === 'string' && /^\d+$/.test(id.trim())) {
    const parsed = Number(id.trim());
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
}
