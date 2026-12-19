import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { keepSeriesOrder } from '../lib/charts';
import {
  AlertTriangle,
  ArrowLeftRight,
  Check,
  ChevronDown,
  ChevronUp,
  Edit3,
  Filter,
  FlaskConical,
  MessageSquare,
  Plus,
  Receipt,
  Repeat,
  RotateCcw,
  Search,
  Sparkles,
  Tag,
  Trash2,
  X,
} from 'lucide-react';
import {
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  convertUsdToDisplay,
  formatMoney,
  formatSignedCurrency,
} from '../types';
import { errMsg, formatCompactCurrency, formatFxPairLabel, formatLocalAmount, resolveFxRates } from '../lib/format';
import { LoadingCard } from './LoadingCard';

export interface SpendingCategorySlice {
  category: string;
  total_usd: number;
  total_eur: number;
  total_display?: number;
  monthly_avg_usd: number;
  monthly_avg_eur?: number;
  monthly_avg_display?: number;
  share_pct: number;
  tx_count: number;
}

export interface SpendingCurrencySlice {
  currency: string;
  spend_local: number;
  spend_usd: number;
  share_pct: number;
}

export interface SpendingMonthlyPoint {
  month: string;
  spend_usd: number;
  income_usd: number;
  net_usd: number;
  spend_eur: number;
  income_eur: number;
  spend_display?: number;
  income_display?: number;
}

export interface RecurringChargeItem {
  merchant: string;
  category: string;
  cadence: 'monthly' | 'annual' | string;
  avg_amount_usd: number;
  annualized_usd: number;
  occurrences: number;
  last_date: string;
}

export interface SpendingTransactionItem {
  id: number | string;
  account_id: string;
  account_name: string;
  booking_date: string;
  merchant: string;
  description: string;
  category: string;
  category_locked?: boolean;
  can_categorize?: boolean;
  tx_type: string;
  amount_local: number;
  currency: string;
  amount_usd: number;
  amount_eur: number;
  amount_display?: number;
  is_internal_transfer: boolean;
  transfer_pair_tx_id?: number | null;
  is_recurring: boolean;
  property_id?: string | null;
  is_rental_excluded?: boolean;
}

export interface CategoryRuleItem {
  id: number | string;
  pattern: string;
  category: string;
  tx_type: string | null;
  property_id?: string | null;
  priority: number;
}

export interface UncategorizedSummary {
  total_usd: number;
  total_eur: number;
  total_display?: number;
  share_pct: number;
  tx_count: number;
  group_count: number;
  total_spend_tx_count: number;
  categorized_tx_count: number;
  categorized_pct: number;
}

export interface UncategorizedMerchantGroup {
  group_key: string;
  display_name: string;
  sample_merchant: string;
  sample_description: string;
  suggested_pattern: string;
  tx_count: number;
  tx_ids: number[];
  tx_ids_truncated?: boolean;
  total_usd: number;
  total_eur: number;
  total_display?: number;
  share_of_uncategorized_pct: number;
  latest_date: string;
  currencies: string[];
  accounts: string[];
  connections?: string[];
  sources?: string[];
}

export interface CategoryRulePreview {
  valid: boolean;
  error: string | null;
  pattern: string;
  match_count: number;
  uncategorized_match_count: number;
  already_categorized_match_count: number;
  locked_match_count: number;
  sample_matches: Array<{
    id: number;
    booking_date: string;
    account_name: string;
    merchant: string;
    description: string;
    category: string;
    tx_type: string;
    amount_local: number;
    currency: string;
  }>;
}

export interface SpendingAnalysisReport {
  start_date: string | null;
  end_date: string | null;
  months_covered: number;
  display_currency: CurrencyCode;
  fx_usd_per_eur: number;
  fx_rates_usd?: FxRatesUsd;
  fx_as_of: string;
  include_pending: boolean;
  active_category_filter?: string | null;
  summary: {
    total_spend_usd: number;
    total_spend_eur: number;
    total_spend_display?: number;
    total_income_usd: number;
    total_income_eur: number;
    total_income_display?: number;
    net_savings_usd: number;
    net_savings_eur?: number;
    net_savings_display?: number;
    monthly_burn_usd: number;
    monthly_burn_eur: number;
    monthly_burn_display?: number;
    monthly_income_usd: number;
    monthly_income_eur?: number;
    monthly_income_display?: number;
    savings_rate_pct: number | null;
    internal_transfers_excluded_count: number;
    internal_transfers_excluded_usd: number;
    rental_cashflow_excluded_count?: number;
    rental_expenses_excluded_usd?: number;
    rental_expenses_excluded_eur?: number;
    rental_expenses_excluded_display?: number;
    rental_income_excluded_usd?: number;
    rental_income_excluded_eur?: number;
    rental_income_excluded_display?: number;
    recurring_monthly_usd: number;
  };
  by_category: SpendingCategorySlice[];
  by_currency: SpendingCurrencySlice[];
  monthly_trend: SpendingMonthlyPoint[];
  recurring_charges: RecurringChargeItem[];
  uncategorized_summary?: UncategorizedSummary;
  uncategorized_groups?: UncategorizedMerchantGroup[];
  available_categories?: string[];
  available_properties?: Array<{ id: string; name: string; property_role: string }>;
  sold_properties?: Array<{ id: string; name: string; property_role: string }>;
  transactions: SpendingTransactionItem[];
  transactions_total_count: number;
  transactions_filtered_count?: number;
  category_rules: CategoryRuleItem[];
  warnings: string[];
  advisory_disclaimer: string;
}

export interface SpendingTabFilters {
  window: '30D' | '90D' | '6M' | '12M' | 'ALL';
  include_pending: boolean;
  category?: string;
}

export interface SpendingTabProps {
  spending: SpendingAnalysisReport | null;
  currency: CurrencyCode;
  secondaryCurrency?: CurrencyCode;
  filters: SpendingTabFilters;
  bridge: HostBridge;
  onChangeFilters: (next: SpendingTabFilters) => Promise<void>;
  onRefresh: () => Promise<void>;
}

interface TriageDraft {
  category: string;
  customCategory: string;
  txType: string;
  propertyId: string;
}

const WINDOWS: Array<SpendingTabFilters['window']> = ['30D', '90D', '6M', '12M', 'ALL'];

const CUSTOM_CATEGORY_SENTINEL = '__custom__';

const FALLBACK_STANDARD_CATEGORIES: readonly string[] = [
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

const DEFAULT_DISCLAIMER =
  'Spending analytics are computed locally from synced read-only banking/card records and historical FX rates. Verify tax-deductible or business expenses with your accountant.';

const CLIENT_PREFIX_RE =
  /^(?:compra\s+tarj\.?(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pago\s+(?:con\s+)?tarjeta(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pago\s+m[oó]vil(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX]+)?|pos\s+(?:debit|purchase|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|(?:debit|credit)\s+card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|card\s+purchase(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|ach\s+(?:debit|credit|withdrawal)(?:\s+(?!\d{1,2}[/-]\d{1,2}\b)[*0-9xX#]+)?|recibo\s+|(?:sq|tst|sp|pp|paypal)\s*\*\s*)[\s:\-.]*/i;

const CLIENT_DYNAMIC_SPLIT_RE =
  /(?:#\s*\d+|\*{2,}\d+|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b|\b\d{4,}\b)/g;

const CLIENT_SINGLE_WORD_RE = /^[A-Za-z0-9]+$/;

function inferTransferTxType(category: string): '' | 'transfer' | 'fx_conversion' {
  const lower = category.trim().toLowerCase();
  if (lower === 'transfer') return 'transfer';
  if (lower === 'fx conversion' || lower === 'fx_conversion') return 'fx_conversion';
  return '';
}

function escapeRegexLiteral(raw: string): string {
  return raw.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

function suggestClientRulePattern(rawTarget: string): string {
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

function formatPendingSkippedNote(res: unknown): string {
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

function formatCadence(cadence: string): string {
  const lower = cadence.toLowerCase();
  if (lower === 'monthly') return 'Monthly';
  if (lower === 'annual' || lower === 'yearly') return 'Annual';
  return cadence;
}

function buildNextFilters(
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

function parseNumericId(id: number | string): number | null {
  if (typeof id === 'number' && Number.isInteger(id) && id > 0) return id;
  if (typeof id === 'string' && /^\d+$/.test(id.trim())) {
    const parsed = Number(id.trim());
    return Number.isInteger(parsed) && parsed > 0 ? parsed : null;
  }
  return null;
}

export const SpendingTab: React.FC<SpendingTabProps> = ({
  spending,
  currency,
  secondaryCurrency = 'EUR',
  filters,
  bridge,
  onChangeFilters,
  onRefresh,
}) => {
  const categoriesDatalistId = useId();
  const triageListId = useId();
  const [busyFilters, setBusyFilters] = useState(false);
  const [busyChat, setBusyChat] = useState(false);
  const [busySuggestChat, setBusySuggestChat] = useState(false);
  const [actionError, setActionError] = useState<{ source: 'filter' | 'chat'; text: string } | null>(null);

  const [searchQuery, setSearchQuery] = useState('');
  const [showInternalTransfers, setShowInternalTransfers] = useState(false);

  // Triage panel state
  const [triageExpanded, setTriageExpanded] = useState(true);
  const [showAllTriageGroups, setShowAllTriageGroups] = useState(false);
  const [triageDrafts, setTriageDrafts] = useState<Record<string, TriageDraft>>({});
  const [busyTriageKeys, setBusyTriageKeys] = useState<Record<string, 'rule' | 'assign'>>({});
  const [triageFeedback, setTriageFeedback] = useState<{ kind: 'status' | 'error'; text: string } | null>(null);

  // Rule editor & manager state
  const [rulePattern, setRulePattern] = useState('');
  const [ruleCategory, setRuleCategory] = useState('');
  const [ruleTxType, setRuleTxType] = useState('');
  const [rulePropertyId, setRulePropertyId] = useState('');
  const [editingRuleId, setEditingRuleId] = useState<number | null>(null);
  const [busyRule, setBusyRule] = useState(false);
  const [busyPreview, setBusyPreview] = useState(false);
  const [rulePreview, setRulePreview] = useState<CategoryRulePreview | null>(null);
  const [ruleFeedback, setRuleFeedback] = useState<{ kind: 'status' | 'error'; text: string } | null>(null);
  const [showAllRules, setShowAllRules] = useState(false);
  const [confirmDeleteRuleId, setConfirmDeleteRuleId] = useState<number | null>(null);
  const [busyDeleteRuleId, setBusyDeleteRuleId] = useState<number | null>(null);

  // Per-row & bulk categorization state
  const [busyTxIds, setBusyTxIds] = useState<Record<string, boolean>>({});
  const [customRowTxId, setCustomRowTxId] = useState<number | null>(null);
  const [customRowCategory, setCustomRowCategory] = useState('');
  const [txFeedback, setTxFeedback] = useState<{ kind: 'status' | 'error'; text: string } | null>(null);

  const [selectedTxIds, setSelectedTxIds] = useState<number[]>([]);
  const [bulkCategory, setBulkCategory] = useState('');
  const [bulkCustomCategory, setBulkCustomCategory] = useState('');
  const [bulkTxType, setBulkTxType] = useState('');
  const [bulkPropertyId, setBulkPropertyId] = useState('');
  const [busyBulk, setBusyBulk] = useState(false);

  const mountedRef = useRef<boolean>(true);
  const rulePatternRef = useRef<HTMLInputElement | null>(null);
  const ruleCategoryRef = useRef<HTMLInputElement | null>(null);
  const txCardRef = useRef<HTMLDivElement | null>(null);
  const selectAllRef = useRef<HTMLInputElement | null>(null);
  const bulkSelectRef = useRef<HTMLSelectElement | null>(null);
  const previewSeqRef = useRef<number>(0);
  const customRowTxIdRef = useRef<number | null>(null);
  customRowTxIdRef.current = customRowTxId;
  const pendingFocusRowIdRef = useRef<number | null>(null);
  const pendingFocusRulePatternRef = useRef<boolean>(false);
  const rowSelectRefs = useRef<Record<number, HTMLSelectElement | null>>({});
  const triageSelectRefs = useRef<Record<string, HTMLSelectElement | null>>({});
  const ruleDeleteBtnRefs = useRef<Record<number, HTMLButtonElement | null>>({});
  const ruleConfirmDeleteBtnRefs = useRef<Record<number, HTMLButtonElement | null>>({});

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const transactions = spending?.transactions ?? [];
  const activeCategory = (filters.category ?? '').trim();
  const isTransferCategoryFilter = ['transfer', 'fx conversion', 'fx_conversion'].includes(
    activeCategory.toLowerCase(),
  );
  const hasBusyTriageRule = Object.values(busyTriageKeys).includes('rule');
  const anyRuleBusy = busyRule || busyDeleteRuleId !== null || hasBusyTriageRule;

  // Sold rentals stay selectable (after active ones) so late bills and old history can still be linked to them
  const linkableProperties = useMemo(
    () => [
      ...(spending?.available_properties ?? []).map((p) => ({ ...p, label: p.name, sold: false })),
      ...(spending?.sold_properties ?? []).map((p) => ({ ...p, label: `${p.name} (sold)`, sold: true })),
    ],
    [spending?.available_properties, spending?.sold_properties],
  );

  const availableCategories = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    const pushCat = (raw: string | null | undefined) => {
      const c = (raw || '').trim();
      if (!c || c.toLowerCase() === CUSTOM_CATEGORY_SENTINEL || c.toLowerCase() === 'uncategorized') return;
      const key = c.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(c);
      }
    };
    if (spending?.available_categories && spending.available_categories.length > 0) {
      spending.available_categories.forEach(pushCat);
    } else {
      FALLBACK_STANDARD_CATEGORIES.forEach(pushCat);
    }
    spending?.by_category.forEach((c) => pushCat(c.category));
    spending?.category_rules.forEach((r) => pushCat(r.category));
    transactions.forEach((tx) => pushCat(tx.category));
    return out;
  }, [spending, transactions]);

  const uncategorizedSummary: UncategorizedSummary = useMemo(() => {
    if (spending?.uncategorized_summary) {
      return spending.uncategorized_summary;
    }
    const uncatSlice = spending?.by_category.find((c) => c.category.toLowerCase() === 'uncategorized');
    const totalSpendTx = spending?.by_category.reduce((acc, c) => acc + c.tx_count, 0) ?? 0;
    const uncatTx = uncatSlice?.tx_count ?? 0;
    const totalUsd = spending?.summary.total_spend_usd ?? 0;
    const uncatUsd = uncatSlice?.total_usd ?? 0;
    return {
      total_usd: uncatUsd,
      total_eur: uncatSlice?.total_eur ?? 0,
      share_pct: uncatSlice?.share_pct ?? 0,
      tx_count: uncatTx,
      group_count: spending?.uncategorized_groups?.length ?? 0,
      total_spend_tx_count: totalSpendTx,
      categorized_tx_count: Math.max(0, totalSpendTx - uncatTx),
      categorized_pct: totalUsd > 0 ? Number((((totalUsd - uncatUsd) / totalUsd) * 100).toFixed(1)) : 100,
    };
  }, [spending]);

  const uncategorizedGroups = spending?.uncategorized_groups ?? [];

  const internalCountInList = useMemo(
    () => transactions.filter((tx) => Boolean(tx.is_internal_transfer)).length,
    [transactions],
  );

  const filteredTransactions = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return transactions.filter((tx) => {
      if (!showInternalTransfers && !isTransferCategoryFilter && Boolean(tx.is_internal_transfer)) {
        return false;
      }
      if (!q) return true;
      return (
        tx.merchant.toLowerCase().includes(q) ||
        tx.description.toLowerCase().includes(q) ||
        tx.category.toLowerCase().includes(q) ||
        tx.account_name.toLowerCase().includes(q)
      );
    });
  }, [transactions, searchQuery, showInternalTransfers, isTransferCategoryFilter]);

  const selectableVisibleIds = useMemo(() => {
    const ids: number[] = [];
    for (const tx of filteredTransactions) {
      const nid = parseNumericId(tx.id);
      if (nid !== null && tx.can_categorize !== false) ids.push(nid);
    }
    return ids;
  }, [filteredTransactions]);

  // Prune selections strictly to currently visible rows so hidden rows are never mutated by Bulk Apply
  useEffect(() => {
    const visibleSet = new Set(selectableVisibleIds);
    setSelectedTxIds((prev) => {
      const next = prev.filter((id) => visibleSet.has(id));
      return next.length === prev.length ? prev : next;
    });
  }, [selectableVisibleIds]);

  const busyTriageAssignTxIds = useMemo(() => {
    const ids = new Set<number>();
    for (const g of uncategorizedGroups) {
      if (busyTriageKeys[g.group_key] === 'assign') {
        for (const id of g.tx_ids) ids.add(id);
      }
    }
    return ids;
  }, [uncategorizedGroups, busyTriageKeys]);

  const enabledSelectableIds = useMemo(
    () => selectableVisibleIds.filter((id) => !busyTxIds[String(id)] && !busyTriageAssignTxIds.has(id)),
    [selectableVisibleIds, busyTxIds, busyTriageAssignTxIds],
  );

  const selectedIdSet = useMemo(() => new Set(selectedTxIds), [selectedTxIds]);

  const allVisibleSelected =
    enabledSelectableIds.length > 0 && enabledSelectableIds.every((id) => selectedIdSet.has(id));

  useEffect(() => {
    if (selectAllRef.current) {
      const selectedEnabledCount = enabledSelectableIds.filter((id) => selectedIdSet.has(id)).length;
      selectAllRef.current.indeterminate = selectedEnabledCount > 0 && !allVisibleSelected;
    }
  }, [enabledSelectableIds, selectedIdSet, allVisibleSelected]);

  // Clear stale filter error banners whenever a fresh spending payload arrives (e.g., Retry, Refresh, SyncDrawer)
  useEffect(() => {
    setActionError((prev) => (prev?.source === 'filter' ? null : prev));
  }, [spending]);

  // Invalidate any cached or in-flight rule preview when window, pending toggle, or date range changes
  useEffect(() => {
    previewSeqRef.current += 1;
    setBusyPreview(false);
    setRulePreview(null);
  }, [filters.window, filters.include_pending, spending?.start_date, spending?.end_date]);

  // Prune stale triage drafts when groups disappear from the queue
  useEffect(() => {
    const activeKeys = new Set(uncategorizedGroups.map((g) => g.group_key));
    setTriageDrafts((prev) => {
      const keys = Object.keys(prev);
      if (keys.every((k) => activeKeys.has(k))) return prev;
      const next: Record<string, TriageDraft> = {};
      for (const k of keys) {
        if (activeKeys.has(k)) next[k] = prev[k];
      }
      return next;
    });
  }, [uncategorizedGroups]);

  // Reconcile edit/confirm IDs when underlying rules or visible transactions change
  useEffect(() => {
    const ruleIds = new Set(
      (spending?.category_rules ?? [])
        .map((r) => parseNumericId(r.id))
        .filter((id): id is number => id !== null),
    );
    if (editingRuleId !== null && !ruleIds.has(editingRuleId)) {
      setEditingRuleId(null);
      setRulePattern('');
      setRuleCategory('');
      setRuleTxType('');
      setRulePropertyId('');
    }
    if (confirmDeleteRuleId !== null && !ruleIds.has(confirmDeleteRuleId)) {
      setConfirmDeleteRuleId(null);
    }
    const visibleTxIds = new Set(selectableVisibleIds);
    if (customRowTxId !== null && !visibleTxIds.has(customRowTxId)) {
      setCustomRowTxId(null);
      setCustomRowCategory('');
    }
    const validPropIds = new Set(linkableProperties.map((p) => p.id));
    if (rulePropertyId && !validPropIds.has(rulePropertyId)) {
      setRulePropertyId('');
    }
    if (bulkPropertyId && !validPropIds.has(bulkPropertyId)) {
      setBulkPropertyId('');
    }
    setTriageDrafts((prev) => {
      let changed = false;
      const next: Record<string, TriageDraft> = {};
      for (const [k, d] of Object.entries(prev)) {
        if (d.propertyId && !validPropIds.has(d.propertyId)) {
          changed = true;
          next[k] = { ...d, propertyId: '' };
        } else {
          next[k] = d;
        }
      }
      return changed ? next : prev;
    });
  }, [
    spending?.category_rules,
    linkableProperties,
    selectableVisibleIds,
    editingRuleId,
    confirmDeleteRuleId,
    customRowTxId,
    rulePropertyId,
    bulkPropertyId,
  ]);

  // Restore focus to row <select> once inline custom save completes and control is re-enabled
  useEffect(() => {
    const targetId = pendingFocusRowIdRef.current;
    if (targetId === null) return;
    if (customRowTxId === targetId || busyTxIds[String(targetId)] || busyBulk) return;
    pendingFocusRowIdRef.current = null;
    rowSelectRefs.current[targetId]?.focus();
  }, [customRowTxId, busyTxIds, busyBulk, filteredTransactions]);

  // Restore focus to rule pattern input after async rule deletion completes and input is re-enabled
  useEffect(() => {
    if (!pendingFocusRulePatternRef.current || anyRuleBusy) return;
    pendingFocusRulePatternRef.current = false;
    rulePatternRef.current?.focus();
  }, [anyRuleBusy]);

  const hasBusySelectedTx = selectedTxIds.some(
    (id) => Boolean(busyTxIds[String(id)]) || busyTriageAssignTxIds.has(id),
  );

  const visibleLabelCounts = useMemo(() => {
    const counts = new Map<string, number>();
    for (const tx of filteredTransactions) {
      const label = tx.merchant || tx.description || String(tx.id);
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
    return counts;
  }, [filteredTransactions]);

  if (!spending) {
    return <LoadingCard message="Loading Banking & Multi-Currency Spending analysis..." />;
  }

  const fx = resolveFxRates(spending.fx_rates_usd, spending.fx_usd_per_eur);
  // Format chart series strictly in spending.display_currency so currency symbols never desync during in-flight toggles
  const chartCcy: CurrencyCode = spending.display_currency || currency;
  const s = spending.summary;

  const monthsDivisor = spending.months_covered > 0 ? spending.months_covered : 1;
  const monthlyIncomeEur = s.monthly_income_eur ?? s.total_income_eur / monthsDivisor;
  const netSavingsEur = s.net_savings_eur ?? s.total_income_eur - s.total_spend_eur;

  const pickDisplayVal = (
    usdVal: number,
    eurVal: number | undefined,
    dispVal: number | undefined,
    targetCcy: CurrencyCode = currency,
  ): number => {
    if (targetCcy === 'USD') return usdVal;
    if (targetCcy === 'EUR' && typeof eurVal === 'number' && Number.isFinite(eurVal)) return eurVal;
    if (
      targetCcy === spending.display_currency &&
      typeof dispVal === 'number' &&
      Number.isFinite(dispVal)
    ) {
      return dispVal;
    }
    return convertUsdToDisplay(usdVal, targetCcy, fx);
  };

  const formatPrimaryBurn = formatSignedCurrency(
    pickDisplayVal(s.monthly_burn_usd, s.monthly_burn_eur, s.monthly_burn_display),
    currency,
    0,
  );
  const altBurnCcy: CurrencyCode =
    currency === secondaryCurrency ? (currency === 'USD' ? 'EUR' : 'USD') : secondaryCurrency;
  const formatSecondaryBurn = `${formatSignedCurrency(
    pickDisplayVal(s.monthly_burn_usd, s.monthly_burn_eur, undefined, altBurnCcy),
    altBurnCcy,
    0,
  )}/mo`;
  const formatTotalSpend = formatSignedCurrency(
    pickDisplayVal(s.total_spend_usd, s.total_spend_eur, s.total_spend_display),
    currency,
    0,
  );
  const formatTotalIncome = formatSignedCurrency(
    pickDisplayVal(s.total_income_usd, s.total_income_eur, s.total_income_display),
    currency,
    0,
  );
  const formatMonthlyIncome = formatSignedCurrency(
    pickDisplayVal(s.monthly_income_usd, monthlyIncomeEur, s.monthly_income_display),
    currency,
    0,
  );
  const formatNetSavings = formatSignedCurrency(
    pickDisplayVal(s.net_savings_usd, netSavingsEur, s.net_savings_display),
    currency,
    0,
  );
  const formatUncatTotal = formatSignedCurrency(
    pickDisplayVal(
      uncategorizedSummary.total_usd,
      uncategorizedSummary.total_eur,
      uncategorizedSummary.total_display,
    ),
    currency,
    0,
  );
  const formatGroupTotal = (grp: UncategorizedMerchantGroup) =>
    formatSignedCurrency(
      pickDisplayVal(grp.total_usd, grp.total_eur, grp.total_display),
      currency,
      0,
    );
  const formatCategoryMonthlyAvg = (cat: SpendingCategorySlice) => {
    const avgEur = cat.monthly_avg_eur ?? cat.total_eur / monthsDivisor;
    return formatSignedCurrency(
      pickDisplayVal(cat.monthly_avg_usd, avgEur, cat.monthly_avg_display),
      currency,
      0,
    );
  };

  const rentalExcludedCount = s.rental_cashflow_excluded_count ?? 0;
  const rentalOut = pickDisplayVal(
    s.rental_expenses_excluded_usd ?? 0,
    s.rental_expenses_excluded_eur,
    s.rental_expenses_excluded_display,
  );
  const rentalIn = pickDisplayVal(
    s.rental_income_excluded_usd ?? 0,
    s.rental_income_excluded_eur,
    s.rental_income_excluded_display,
  );
  const rentalParts: string[] = [];
  if (rentalOut > 0) rentalParts.push(`${formatSignedCurrency(rentalOut, currency, 0)} out`);
  if (rentalIn > 0) rentalParts.push(`${formatSignedCurrency(rentalIn, currency, 0)} in`);
  const rentalDetail = rentalParts.length > 0 ? ` (${rentalParts.join(', ')})` : '';

  const savingsColor =
    s.savings_rate_pct === null
      ? undefined
      : s.savings_rate_pct >= 20
        ? 'var(--fp-success)'
        : s.savings_rate_pct >= 0
          ? 'var(--fp-warning)'
          : 'var(--fp-danger)';

  const categoryChartData = spending.by_category.slice(0, 8).map((c) => ({
    category: c.category,
    Spend: pickDisplayVal(c.total_usd, c.total_eur, c.total_display, chartCcy),
  }));

  const trendChartData = spending.monthly_trend.map((pt) => ({
    month: pt.month,
    Income: pickDisplayVal(pt.income_usd, pt.income_eur, pt.income_display, chartCcy),
    Spend: pickDisplayVal(pt.spend_usd, pt.spend_eur, pt.spend_display, chartCcy),
  }));

  const applyFilterChange = async (next: SpendingTabFilters) => {
    setBusyFilters(true);
    setActionError(null);
    setTriageFeedback(null);
    try {
      await onChangeFilters(next);
    } catch (err) {
      if (!mountedRef.current) return;
      setActionError({ source: 'filter', text: `Could not update spending filters: ${errMsg(err)}` });
    } finally {
      if (mountedRef.current) {
        setBusyFilters(false);
      }
    }
  };

  const handleCategoryFilterSelect = async (nextCat: string) => {
    const trimmed = nextCat.trim();
    await applyFilterChange(buildNextFilters(filters, { category: trimmed || undefined }));
  };

  const handleToggleUncategorizedOnly = async () => {
    const isCurrentlyUncat = activeCategory.toLowerCase() === 'uncategorized';
    await handleCategoryFilterSelect(isCurrentlyUncat ? '' : 'Uncategorized');
  };

  const handleDiscuss = async () => {
    setBusyChat(true);
    setActionError(null);
    try {
      const topCats = spending.by_category
        .slice(0, 5)
        .map(
          (c) =>
            `${c.category}: ${formatSignedCurrency(
              pickDisplayVal(c.total_usd, c.total_eur, c.total_display),
              currency,
              0,
            )} (${c.share_pct.toFixed(1)}%)`,
        )
        .join(', ');
      const savingsStr = s.savings_rate_pct !== null ? `${s.savings_rate_pct.toFixed(1)}%` : 'N/A';
      const ctx =
        `Spending Analysis (${filters.window}, ${spending.start_date || 'all'} to ${spending.end_date || 'now'}, ${currency}, ${formatFxPairLabel(currency, fx)}): ` +
        `Monthly Burn ${formatPrimaryBurn} (${formatSecondaryBurn}), Monthly Income ${formatMonthlyIncome}, ` +
        `Savings Rate ${savingsStr}, Recurring Monthly ${formatMoney(s.recurring_monthly_usd, currency, fx)} (${spending.recurring_charges.length} subscriptions), ` +
        `Internal/FX Transfers Excluded: ${s.internal_transfers_excluded_count} (${formatMoney(s.internal_transfers_excluded_usd, currency, fx)}), ` +
        (rentalExcludedCount > 0 ? `Rental Cash Flows Excluded: ${rentalExcludedCount}${rentalDetail}, ` : '') +
        `Uncategorized: ${formatUncatTotal} (${uncategorizedSummary.tx_count} txs, ${uncategorizedSummary.share_pct.toFixed(1)}%). ` +
        `Top categories: ${topCats || 'none'}.`;

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          `Analyze my ${filters.window} multi-currency spending, monthly burn rate, savings rate, recurring subscriptions, and top expense categories, and suggest practical ways to optimize cash flow.`,
        );
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setActionError({ source: 'chat', text: `Could not send spending summary to chat: ${errMsg(err)}` });
    } finally {
      if (mountedRef.current) {
        setBusyChat(false);
      }
    }
  };

  const handleSuggestRulesInChat = async () => {
    setBusySuggestChat(true);
    setTriageFeedback(null);
    try {
      const topGroups = uncategorizedGroups.slice(0, 10).map((g) => {
        const rawNote =
          g.sample_description && g.sample_description !== g.sample_merchant
            ? `${g.sample_merchant} (${g.sample_description})`
            : g.sample_merchant || g.display_name;
        const sourceList = g.sources && g.sources.length > 0 ? g.sources : g.accounts;
        const fromPart = sourceList.length > 0 ? `, from="${sourceList.join(', ')}"` : '';
        return `- ${g.display_name}: ${g.tx_count} tx(s), ${formatGroupTotal(g)}${fromPart}, sample="${rawNote}", suggested_regex="${g.suggested_pattern || '(none)'}"`;
      });
      const ctx =
        `Uncategorized Spending Triage (${filters.window}, ${currency}): ${formatUncatTotal} across ${uncategorizedSummary.tx_count} transactions (${uncategorizedSummary.group_count} merchant groups, ${uncategorizedSummary.share_pct.toFixed(1)}% of spend).\n` +
        `Available categories: ${availableCategories.join(', ')}.\n` +
        `Top uncategorized merchants:\n${topGroups.join('\n')}`;

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctx);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          `Suggest clean categories and case-insensitive regex rules for my top uncategorized spending merchants so I can save them in the Spending tab (and call out any that look like one-off overrides or transfers to exclude).`,
        );
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setTriageFeedback({
        kind: 'error',
        text: `Could not send uncategorized merchants to chat: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusySuggestChat(false);
      }
    }
  };

  const getTriageDraft = (groupKey: string): TriageDraft =>
    triageDrafts[groupKey] ?? { category: '', customCategory: '', txType: '', propertyId: '' };

  const resolveTriageCategory = (draft: TriageDraft): string =>
    draft.category === CUSTOM_CATEGORY_SENTINEL ? draft.customCategory.trim() : draft.category.trim();

  const updateTriageDraft = (groupKey: string, patch: Partial<TriageDraft>) => {
    setTriageDrafts((prev) => {
      const current = prev[groupKey] ?? { category: '', customCategory: '', txType: '', propertyId: '' };
      const prevInferred = inferTransferTxType(resolveTriageCategory(current));
      const next = { ...current, ...patch };
      if (
        patch.category !== undefined &&
        patch.category !== current.category &&
        patch.customCategory === undefined
      ) {
        next.customCategory = '';
      }
      if (
        patch.txType &&
        (patch.txType === 'transfer' || patch.txType === 'fx_conversion') &&
        (!next.category || (prevInferred && current.txType === prevInferred && patch.category === undefined))
      ) {
        next.category = patch.txType === 'fx_conversion' ? 'FX Conversion' : 'Transfer';
        if (current.category === CUSTOM_CATEGORY_SENTINEL) {
          next.customCategory = '';
        }
      }
      const nextInferred = inferTransferTxType(resolveTriageCategory(next));
      if (
        nextInferred &&
        patch.txType === undefined &&
        (!next.txType || (prevInferred && next.txType === prevInferred))
      ) {
        next.txType = nextInferred;
      } else if (
        (patch.category !== undefined || patch.customCategory !== undefined) &&
        prevInferred &&
        !nextInferred &&
        next.txType === prevInferred &&
        patch.txType === undefined
      ) {
        next.txType = '';
      }
      if (next.txType !== 'property_expense' && next.txType !== 'rent') {
        next.propertyId = '';
      }
      return { ...prev, [groupKey]: next };
    });
  };

  const handleTriageSaveRule = async (group: UncategorizedMerchantGroup) => {
    if (anyRuleBusy || busyTriageKeys[group.group_key]) return;
    const draft = getTriageDraft(group.group_key);
    const chosenCat = resolveTriageCategory(draft);
    const pattern = group.suggested_pattern.trim();
    if (!chosenCat || chosenCat.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) {
      setTriageFeedback({ kind: 'error', text: `Choose or enter a valid category for '${group.display_name}'.` });
      return;
    }
    if (!pattern) {
      setTriageFeedback({
        kind: 'error',
        text: `No safe automatic regex pattern is available for '${group.display_name}'. Use 'Only These' or the Regex editor instead.`,
      });
      return;
    }
    const effectiveTxType = draft.txType || inferTransferTxType(chosenCat) || null;
    const effectivePropertyId =
      effectiveTxType === 'property_expense' || effectiveTxType === 'rent'
        ? draft.propertyId.trim() || null
        : null;
    invalidatePreview();
    setBusyTriageKeys((prev) => ({ ...prev, [group.group_key]: 'rule' }));
    setTriageFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        pattern,
        category: chosenCat,
        tx_type: effectiveTxType,
      };
      if (effectivePropertyId) {
        payload.property_id = effectivePropertyId;
      }
      await bridge.callServerTool('app_update_category_rule', payload);
      if (!mountedRef.current) return;
      setTriageDrafts((prev) => {
        const next = { ...prev };
        delete next[group.group_key];
        return next;
      });
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setTriageFeedback({
          kind: 'status',
          text: `Saved rule '${pattern}' → '${chosenCat}' and refreshed spending categories.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setTriageFeedback({
          kind: 'error',
          text: `Saved rule '${pattern}' → '${chosenCat}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setTriageFeedback({
        kind: 'error',
        text: `Could not save rule for '${group.display_name}': ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyTriageKeys((prev) => {
          const next = { ...prev };
          delete next[group.group_key];
          return next;
        });
      }
    }
  };

  const handleTriageAssignOnly = async (group: UncategorizedMerchantGroup) => {
    if (
      busyTriageKeys[group.group_key] ||
      busyBulk ||
      group.tx_ids.some((id) => Boolean(busyTxIds[String(id)]))
    ) {
      return;
    }
    const draft = getTriageDraft(group.group_key);
    const chosenCat = resolveTriageCategory(draft);
    if (!chosenCat || chosenCat.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) {
      setTriageFeedback({ kind: 'error', text: `Choose or enter a valid category for '${group.display_name}'.` });
      return;
    }
    if (!group.tx_ids.length) {
      setTriageFeedback({ kind: 'error', text: `No transaction IDs available for '${group.display_name}'.` });
      return;
    }
    const shouldLock = chosenCat.toLowerCase() !== 'uncategorized';
    const effectiveTxType = draft.txType || inferTransferTxType(chosenCat) || null;
    const effectivePropertyId =
      effectiveTxType === 'property_expense' || effectiveTxType === 'rent'
        ? draft.propertyId.trim() || null
        : null;
    invalidatePreview();
    setBusyTriageKeys((prev) => ({ ...prev, [group.group_key]: 'assign' }));
    setTriageFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        transaction_ids: group.tx_ids,
        category: chosenCat,
        tx_type: effectiveTxType,
        lock: shouldLock,
      };
      if (effectivePropertyId) {
        payload.property_id = effectivePropertyId;
      }
      const res = await bridge.callServerTool('app_categorize_transactions', payload);
      if (!mountedRef.current) return;
      setTriageDrafts((prev) => {
        const next = { ...prev };
        delete next[group.group_key];
        return next;
      });
      const pendingNote = formatPendingSkippedNote(res);
      const remainingCount = group.tx_ids_truncated
        ? Math.max(0, group.tx_count - group.tx_ids.length)
        : 0;
      const truncatedNote =
        remainingCount > 0
          ? ` (${remainingCount} older transaction${remainingCount === 1 ? '' : 's'} remain — use Save Rule to categorize all)`
          : '';
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setTriageFeedback({
          kind: 'status',
          text: shouldLock
            ? `Categorized ${group.tx_ids.length} '${group.display_name}' transaction${group.tx_ids.length === 1 ? '' : 's'} as '${chosenCat}' (manual override)${truncatedNote}${pendingNote}.`
            : `Unlocked ${group.tx_ids.length} '${group.display_name}' transaction${group.tx_ids.length === 1 ? '' : 's'} for automatic rules${truncatedNote}${pendingNote}.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setTriageFeedback({
          kind: 'error',
          text: `Categorized '${group.display_name}' as '${chosenCat}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setTriageFeedback({
        kind: 'error',
        text: `Could not categorize '${group.display_name}': ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyTriageKeys((prev) => {
          const next = { ...prev };
          delete next[group.group_key];
          return next;
        });
      }
    }
  };

  const invalidatePreview = () => {
    previewSeqRef.current += 1;
    setBusyPreview(false);
    setRulePreview(null);
  };

  const handlePrefillFromTriage = (group: UncategorizedMerchantGroup) => {
    if (anyRuleBusy) return;
    const draft = getTriageDraft(group.group_key);
    invalidatePreview();
    setEditingRuleId(null);
    setRulePattern(
      group.suggested_pattern ||
        suggestClientRulePattern(group.sample_merchant || group.sample_description || group.display_name),
    );
    const cat = resolveTriageCategory(draft);
    const nextTxType = draft.txType || inferTransferTxType(cat);
    setRuleCategory(cat);
    setRuleTxType(nextTxType);
    setRulePropertyId(
      nextTxType === 'property_expense' || nextTxType === 'rent' ? draft.propertyId : '',
    );
    setRuleFeedback(null);
    rulePatternRef.current?.focus();
  };

  const handlePrefillRule = (tx: SpendingTransactionItem) => {
    if (anyRuleBusy) return;
    const rawTarget = (tx.merchant || tx.description || '').trim();
    if (!rawTarget) return;
    const lowerType = tx.tx_type.toLowerCase();
    const prefillCat =
      tx.category && tx.category.trim().toLowerCase() !== 'uncategorized' ? tx.category.trim() : '';
    invalidatePreview();
    setEditingRuleId(null);
    setRulePattern(suggestClientRulePattern(rawTarget));
    setRuleCategory(prefillCat);
    setRuleTxType(
      ['transfer', 'fx_conversion', 'fee', 'tax', 'property_expense', 'rent'].includes(lowerType)
        ? lowerType
        : inferTransferTxType(prefillCat),
    );
    setRulePropertyId(tx.property_id || '');
    setRuleFeedback(null);
    ruleCategoryRef.current?.focus();
  };

  const handleStartEditRule = (rule: CategoryRuleItem) => {
    if (anyRuleBusy) return;
    const nid = parseNumericId(rule.id);
    if (nid === null) return;
    invalidatePreview();
    setEditingRuleId(nid);
    setRulePattern(rule.pattern);
    setRuleCategory(rule.category);
    setRuleTxType(rule.tx_type || '');
    setRulePropertyId(rule.property_id || '');
    setRuleFeedback(null);
    setConfirmDeleteRuleId(null);
    rulePatternRef.current?.focus();
  };

  const handleCancelEditRule = () => {
    invalidatePreview();
    setEditingRuleId(null);
    setRulePattern('');
    setRuleCategory('');
    setRuleTxType('');
    setRulePropertyId('');
  };

  const handlePreviewRule = async () => {
    const pattern = rulePattern.trim();
    if (!pattern) {
      setRuleFeedback({
        kind: 'error',
        text: 'Enter a regex / merchant pattern to preview matching transactions.',
      });
      return;
    }
    const seq = ++previewSeqRef.current;
    setBusyPreview(true);
    setRuleFeedback(null);
    try {
      const res = await bridge.callServerTool('app_preview_category_rule', {
        pattern,
        window: filters.window,
        include_pending: filters.include_pending,
      });
      if (!mountedRef.current || seq !== previewSeqRef.current) return;
      setRulePreview(res as unknown as CategoryRulePreview);
    } catch (err) {
      if (!mountedRef.current || seq !== previewSeqRef.current) return;
      setRulePreview(null);
      setRuleFeedback({
        kind: 'error',
        text: `Could not preview category rule: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current && seq === previewSeqRef.current) {
        setBusyPreview(false);
      }
    }
  };

  const handleSaveRule = async (e: React.FormEvent) => {
    e.preventDefault();
    if (anyRuleBusy) return;
    const pattern = rulePattern.trim();
    const category = ruleCategory.trim();
    if (!pattern || !category || category.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) {
      setRuleFeedback({
        kind: 'error',
        text: 'Enter both a regex / merchant pattern and a valid category name.',
      });
      return;
    }

    invalidatePreview();
    setBusyRule(true);
    setRuleFeedback(null);
    setTriageFeedback(null);
    const wasEditing = editingRuleId !== null;
    const effectiveTxType = ruleTxType || inferTransferTxType(category) || null;
    try {
      const toolArgs: Record<string, unknown> = {
        pattern,
        category,
        tx_type: effectiveTxType,
      };
      if (
        (effectiveTxType === 'property_expense' || effectiveTxType === 'rent') &&
        (linkableProperties.length > 0 || rulePropertyId)
      ) {
        toolArgs.property_id = rulePropertyId || '';
      }
      if (editingRuleId !== null) {
        toolArgs.rule_id = editingRuleId;
      }
      await bridge.callServerTool('app_update_category_rule', toolArgs);
      if (!mountedRef.current) return;
      setRulePattern('');
      setRuleCategory('');
      setRuleTxType('');
      setRulePropertyId('');
      setEditingRuleId(null);
      setRulePreview(null);
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setRuleFeedback({
          kind: 'status',
          text: `${wasEditing ? 'Updated' : 'Saved'} rule '${pattern}' → '${category}' and refreshed spending categories.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setRuleFeedback({
          kind: 'error',
          text: `${wasEditing ? 'Updated' : 'Saved'} rule '${pattern}' → '${category}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setRuleFeedback({
        kind: 'error',
        text: `Could not save category rule: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyRule(false);
      }
    }
  };

  const handleConfirmDeleteRule = async (rule: CategoryRuleItem) => {
    if (anyRuleBusy) return;
    const nid = parseNumericId(rule.id);
    if (nid === null) return;
    invalidatePreview();
    setBusyDeleteRuleId(nid);
    setRuleFeedback(null);
    setTriageFeedback(null);
    try {
      await bridge.callServerTool('app_delete_category_rule', {
        rule_id: nid,
        recategorize: true,
      });
      if (!mountedRef.current) return;
      setConfirmDeleteRuleId(null);
      if (editingRuleId === nid) {
        handleCancelEditRule();
      }
      pendingFocusRulePatternRef.current = true;
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setRuleFeedback({
          kind: 'status',
          text: `Deleted rule '${rule.pattern}' and re-evaluated matching non-locked transactions.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setRuleFeedback({
          kind: 'error',
          text: `Deleted rule '${rule.pattern}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setRuleFeedback({
        kind: 'error',
        text: `Could not delete category rule: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyDeleteRuleId(null);
      }
    }
  };

  const handleCategorizeSingleTx = async (
    tx: SpendingTransactionItem,
    nextCategory: string,
    opts?: { txType?: string | null; lock?: boolean; statusText?: string },
  ) => {
    const nid = parseNumericId(tx.id);
    if (nid === null) return;
    const key = String(nid);
    if (busyBulk || busyTxIds[key] || busyTriageAssignTxIds.has(nid)) return;
    const cleanCat = nextCategory.trim();
    if (!cleanCat || cleanCat.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) {
      setTxFeedback({ kind: 'error', text: 'Enter a valid category name.' });
      return;
    }
    const rowLabel = tx.merchant || tx.description || `#${nid}`;
    const isTransfer = Boolean(tx.is_internal_transfer);
    const lowerType = tx.tx_type.toLowerCase();
    const isManualExcludedTransfer =
      !isTransfer && (lowerType === 'transfer' || lowerType === 'fx_conversion');
    const cleanLower = cleanCat.toLowerCase();

    let resolvedTxType: string | null;
    let resolvedLock: boolean;
    let defaultStatus: string;

    if (opts) {
      resolvedTxType = opts.txType ?? null;
      resolvedLock = opts.lock ?? (cleanLower !== 'uncategorized');
      defaultStatus = opts.statusText ?? `Updated '${rowLabel}' → '${cleanCat}'.`;
    } else if (cleanLower === 'uncategorized') {
      // Only reset non-spend/income types (e.g. manual transfer/property_expense) so positive credit-card refunds stay 'spend'
      resolvedTxType =
        !isTransfer && lowerType !== 'pending' && lowerType !== 'spend' && lowerType !== 'income'
          ? tx.amount_local > 0
            ? 'income'
            : 'spend'
          : null;
      resolvedLock = false;
      defaultStatus = `Unlocked '${rowLabel}' for automatic rule categorization.`;
    } else if (inferTransferTxType(cleanCat) && !isTransfer && lowerType !== 'pending') {
      resolvedTxType = inferTransferTxType(cleanCat);
      resolvedLock = true;
      defaultStatus = `Marked '${rowLabel}' as ${cleanCat} (excluded from living spend).`;
    } else if (isManualExcludedTransfer) {
      resolvedTxType = tx.amount_local > 0 ? 'income' : 'spend';
      resolvedLock = true;
      defaultStatus = `Updated '${rowLabel}' → '${cleanCat}' and restored to ${tx.amount_local > 0 ? 'income' : 'spend'}.`;
    } else {
      resolvedTxType = null;
      resolvedLock = true;
      defaultStatus = `Updated '${rowLabel}' → '${cleanCat}'.`;
    }

    const wasCustomEditing = customRowTxId === nid;
    invalidatePreview();
    setBusyTxIds((prev) => ({ ...prev, [key]: true }));
    setTxFeedback(null);
    setTriageFeedback(null);
    try {
      const payload: Record<string, unknown> = {
        transaction_ids: [nid],
        category: cleanCat,
        tx_type: resolvedTxType,
        lock: resolvedLock,
      };
      const res = await bridge.callServerTool('app_categorize_transactions', payload);
      if (!mountedRef.current) return;
      if (wasCustomEditing && customRowTxIdRef.current === nid) {
        setCustomRowTxId(null);
        setCustomRowCategory('');
        pendingFocusRowIdRef.current = nid;
      }
      const pendingNote = formatPendingSkippedNote(res);
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setTxFeedback({
          kind: 'status',
          text: `${defaultStatus.replace(/\.$/, '')}${pendingNote}.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setTxFeedback({
          kind: 'error',
          text: `Updated transaction #${nid} to '${cleanCat}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setTxFeedback({
        kind: 'error',
        text: `Could not update transaction category: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyTxIds((prev) => {
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    }
  };

  const handleBulkApply = async () => {
    const chosenCat =
      bulkCategory === CUSTOM_CATEGORY_SENTINEL ? bulkCustomCategory.trim() : bulkCategory.trim();
    if (busyBulk || selectedTxIds.length === 0 || hasBusySelectedTx) return;
    if (!chosenCat || chosenCat.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) {
      setTxFeedback({ kind: 'error', text: 'Select or enter a valid category for the selected transactions.' });
      return;
    }
    const shouldLock = chosenCat.toLowerCase() !== 'uncategorized';
    const effectiveTxType = bulkTxType || inferTransferTxType(chosenCat) || null;
    invalidatePreview();
    setBusyBulk(true);
    setTxFeedback(null);
    setTriageFeedback(null);
    const count = selectedTxIds.length;
    try {
      const bulkArgs: Record<string, unknown> = {
        transaction_ids: selectedTxIds,
        category: chosenCat,
        tx_type: effectiveTxType,
        lock: shouldLock,
      };
      if (
        (effectiveTxType === 'property_expense' || effectiveTxType === 'rent') &&
        (linkableProperties.length > 0 || bulkPropertyId)
      ) {
        bulkArgs.property_id = bulkPropertyId || '';
      }
      const res = await bridge.callServerTool('app_categorize_transactions', bulkArgs);
      if (!mountedRef.current) return;
      setSelectedTxIds([]);
      setBulkCategory('');
      setBulkCustomCategory('');
      setBulkTxType('');
      setBulkPropertyId('');
      const pendingNote = formatPendingSkippedNote(res);
      try {
        await onRefresh();
        if (!mountedRef.current) return;
        setTxFeedback({
          kind: 'status',
          text: shouldLock
            ? `Categorized ${count} selected transaction${count === 1 ? '' : 's'} as '${chosenCat}'${pendingNote}.`
            : `Unlocked ${count} selected transaction${count === 1 ? '' : 's'} for automatic rules${pendingNote}.`,
        });
      } catch (refreshErr) {
        if (!mountedRef.current) return;
        setTxFeedback({
          kind: 'error',
          text: `Categorized ${count} transactions as '${chosenCat}', but could not refresh spending data: ${errMsg(refreshErr)}`,
        });
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setTxFeedback({
        kind: 'error',
        text: `Could not categorize selected transactions: ${errMsg(err)}`,
      });
    } finally {
      if (mountedRef.current) {
        setBusyBulk(false);
      }
    }
  };

  const visibleTriageGroups = showAllTriageGroups
    ? uncategorizedGroups
    : uncategorizedGroups.slice(0, 8);
  const visibleRules = showAllRules ? spending.category_rules : spending.category_rules.slice(0, 12);

  const filterCategoryOptions = Array.from(
    new Set([
      'Uncategorized',
      ...spending.by_category.map((c) => c.category),
      ...availableCategories,
      ...(activeCategory ? [activeCategory] : []),
    ]),
  );

  const txFilteredTotal = spending.transactions_filtered_count ?? spending.transactions_total_count;

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
          <h3 className="fp-card-title">
            <Receipt size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Banking &
            Multi-Currency Spending
          </h3>
          {bridge.canMessage && (
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              disabled={busyChat}
              onClick={handleDiscuss}
            >
              <MessageSquare size={13} aria-hidden="true" /> Discuss Spending in Chat
            </button>
          )}
        </div>

        <div className="fp-form-row" role="group" aria-label="Spending Window Selector">
          <span className="fp-kpi-sub">Window:</span>
          {WINDOWS.map((w) => (
            <button
              key={w}
              type="button"
              disabled={busyFilters}
              aria-pressed={filters.window === w}
              className={`fp-btn ${filters.window === w ? 'fp-btn--primary' : ''}`}
              onClick={() => applyFilterChange(buildNextFilters(filters, { window: w }))}
            >
              {w}
            </button>
          ))}
          <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4, marginLeft: 6 }}>
            <input
              type="checkbox"
              disabled={busyFilters}
              checked={filters.include_pending}
              onChange={(e) =>
                applyFilterChange(buildNextFilters(filters, { include_pending: e.target.checked }))
              }
            />
            Include pending
          </label>
        </div>

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger fp-alert--row">
            <span>{actionError.text}</span>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Dismiss spending error"
              onClick={() => setActionError(null)}
            >
              Dismiss
            </button>
          </div>
        )}

        <div className="fp-kpi-sub">
          {spending.start_date && spending.end_date
            ? `Period: ${spending.start_date} → ${spending.end_date} (${spending.months_covered.toFixed(1)} months • Display ${chartCcy} • ${formatFxPairLabel(chartCcy, fx)})`
            : `Display ${chartCcy} • ${formatFxPairLabel(chartCcy, fx)} • Sync banks/cards or load demo data to populate spending.`}
        </div>
      </div>

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Monthly Burn Rate</div>
          <div className="fp-kpi-value">{formatPrimaryBurn}</div>
          <div className="fp-kpi-sub">
            {formatSecondaryBurn} • Total {formatTotalSpend}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Monthly Income</div>
          <div className="fp-kpi-value" style={{ color: 'var(--fp-success)' }}>
            {formatMonthlyIncome}
          </div>
          <div className="fp-kpi-sub">
            Total {formatTotalIncome} • Net {formatNetSavings}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Savings Rate</div>
          <div className="fp-kpi-value" style={{ color: savingsColor }}>
            {s.savings_rate_pct !== null && Number.isFinite(s.savings_rate_pct)
              ? `${s.savings_rate_pct.toFixed(1)}%`
              : '—'}
          </div>
          <div className="fp-kpi-sub">
            {s.savings_rate_pct !== null ? '(Income − Spend) / Income' : 'No living income recorded'}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Recurring Monthly</div>
          <div className="fp-kpi-value">{formatMoney(s.recurring_monthly_usd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            {spending.recurring_charges.length} recurring charge
            {spending.recurring_charges.length === 1 ? '' : 's'} detected
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Internal & FX Transfers Excluded</div>
          <div className="fp-kpi-value">{s.internal_transfers_excluded_count}</div>
          <div className="fp-kpi-sub">
            {formatMoney(s.internal_transfers_excluded_usd, currency, fx)} excluded from burn
          </div>
          {rentalExcludedCount > 0 && (
            <div className="fp-kpi-sub">
              +{rentalExcludedCount} rental cash flow{rentalExcludedCount === 1 ? '' : 's'}
              {rentalDetail} • Real Estate tab
            </div>
          )}
        </div>
      </div>

      {uncategorizedSummary.tx_count === 0 && triageFeedback && (
        <div
          role={triageFeedback.kind === 'error' ? 'alert' : 'status'}
          aria-live={triageFeedback.kind === 'error' ? undefined : 'polite'}
          className={`fp-alert fp-alert--row ${triageFeedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
        >
          <span>{triageFeedback.text}</span>
          <button
            type="button"
            className="fp-btn fp-btn--xs"
            aria-label="Dismiss triage status"
            onClick={() => setTriageFeedback(null)}
          >
            Dismiss
          </button>
        </div>
      )}

      {uncategorizedSummary.tx_count > 0 && (
        <section
          className="fp-card fp-triage-card"
          aria-label="Uncategorized Spending Triage"
        >
          <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }}>
              <h3 className="fp-card-title">
                <Tag size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Uncategorized
                Spending Triage
              </h3>
              <span className="fp-badge fp-badge--warn">
                {formatUncatTotal} ({uncategorizedSummary.share_pct.toFixed(1)}%) •{' '}
                {uncategorizedSummary.tx_count} tx{uncategorizedSummary.tx_count === 1 ? '' : 's'}
                {uncategorizedSummary.group_count > 0
                  ? ` across ${uncategorizedSummary.group_count} merchant${uncategorizedSummary.group_count === 1 ? '' : 's'}`
                  : ''}
              </span>
            </div>
            <div className="fp-controls" style={{ flexWrap: 'wrap' }}>
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                disabled={busyFilters}
                onClick={() => {
                  setSearchQuery('');
                  void handleCategoryFilterSelect('Uncategorized');
                  txCardRef.current?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
                }}
              >
                <Filter size={11} aria-hidden="true" /> Filter Uncategorized
              </button>
              {bridge.canMessage && (
                <button
                  type="button"
                  className="fp-btn fp-btn--xs"
                  disabled={busySuggestChat}
                  onClick={handleSuggestRulesInChat}
                >
                  <Sparkles size={11} aria-hidden="true" />{' '}
                  {busySuggestChat ? 'Sending…' : 'Suggest Rules in Chat'}
                </button>
              )}
              {uncategorizedGroups.length > 0 && (
                <button
                  type="button"
                  className="fp-btn fp-btn--xs"
                  aria-expanded={triageExpanded}
                  aria-controls={triageExpanded ? triageListId : undefined}
                  aria-label={triageExpanded ? 'Collapse Uncategorized Triage' : 'Expand Uncategorized Triage'}
                  onClick={() => setTriageExpanded((v) => !v)}
                >
                  {triageExpanded ? <ChevronUp size={12} aria-hidden="true" /> : <ChevronDown size={12} aria-hidden="true" />}
                  {triageExpanded ? 'Hide' : 'Show'}
                </button>
              )}
            </div>
          </div>

          <div>
            <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', gap: 6, fontSize: 11 }}>
              <span className="fp-muted">
                {uncategorizedSummary.categorized_pct.toFixed(1)}% of living spend categorized (
                {uncategorizedSummary.categorized_tx_count}/{uncategorizedSummary.total_spend_tx_count} spend txs)
              </span>
              <span className="fp-muted">Save Rule auto-categorizes past & future matches</span>
            </div>
            <div className="fp-bar-track" aria-hidden="true">
              <div
                className="fp-bar-fill"
                style={{ width: `${Math.min(100, Math.max(0, uncategorizedSummary.categorized_pct))}%` }}
              />
            </div>
          </div>

          {triageFeedback && (
            <div
              role={triageFeedback.kind === 'error' ? 'alert' : 'status'}
              aria-live={triageFeedback.kind === 'error' ? undefined : 'polite'}
              className={`fp-alert ${triageFeedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
            >
              {triageFeedback.text}
            </div>
          )}

          {triageExpanded && uncategorizedGroups.length > 0 && (
            <>
              <div id={triageListId} className="fp-triage-list">
                {visibleTriageGroups.map((group) => {
                  const draft = getTriageDraft(group.group_key);
                  const chosenCat = resolveTriageCategory(draft);
                  const busyMode = busyTriageKeys[group.group_key];
                  const isBusy = Boolean(busyMode);
                  const hasOverlappingBusyTx = group.tx_ids.some((id) => Boolean(busyTxIds[String(id)]));
                  const sampleDetail =
                    group.sample_description && group.sample_description !== group.display_name
                      ? group.sample_description
                      : group.sample_merchant && group.sample_merchant !== group.display_name
                        ? group.sample_merchant
                        : '';
                  const sourceList =
                    group.sources && group.sources.length > 0 ? group.sources : (group.accounts ?? []);
                  const sourceSummary =
                    sourceList.length > 2
                      ? `${sourceList.slice(0, 2).join(', ')} (+${sourceList.length - 2} more)`
                      : sourceList.join(', ');
                  return (
                    <div key={group.group_key} className="fp-triage-row">
                      <div className="fp-triage-meta">
                        <div className="fp-triage-title">
                          <strong>{group.display_name}</strong>
                          <span className="fp-badge fp-badge--warn">
                            {formatGroupTotal(group)} • {group.tx_count} tx{group.tx_count === 1 ? '' : 's'}
                          </span>
                          <span className="fp-kpi-sub">
                            {group.share_of_uncategorized_pct.toFixed(0)}% of uncat • Latest {group.latest_date}
                          </span>
                        </div>
                        {sourceSummary && (
                          <div className="fp-kpi-sub" title={sourceList.join(', ')}>
                            From: {sourceSummary}
                          </div>
                        )}
                        {sampleDetail && (
                          <div className="fp-kpi-sub" title={sampleDetail}>
                            Bank text: {sampleDetail}
                          </div>
                        )}
                        <div className="fp-kpi-sub">
                          {group.suggested_pattern ? (
                            <>
                              Rule pattern: <code>{group.suggested_pattern}</code>
                            </>
                          ) : (
                            'No safe auto-rule pattern — use Only These or Regex editor'
                          )}
                        </div>
                      </div>

                      <div className="fp-triage-controls">
                        <select
                          ref={(el) => {
                            triageSelectRefs.current[group.group_key] = el;
                          }}
                          aria-label={`Triage category for ${group.display_name}`}
                          className="fp-select fp-select--compact"
                          disabled={isBusy}
                          value={draft.category}
                          onChange={(e) => updateTriageDraft(group.group_key, { category: e.target.value })}
                        >
                          <option value="">Pick category...</option>
                          {draft.category &&
                            draft.category !== CUSTOM_CATEGORY_SENTINEL &&
                            !availableCategories.includes(draft.category) && (
                              <option value={draft.category}>{draft.category}</option>
                            )}
                          {availableCategories.map((cat) => (
                            <option key={cat} value={cat}>
                              {cat}
                            </option>
                          ))}
                          <option value={CUSTOM_CATEGORY_SENTINEL}>+ Custom category...</option>
                        </select>

                        {draft.category === CUSTOM_CATEGORY_SENTINEL && (
                          <input
                            type="text"
                            autoFocus
                            aria-label={`Triage custom category for ${group.display_name}`}
                            className="fp-input fp-input--compact"
                            placeholder="New category..."
                            disabled={isBusy}
                            value={draft.customCategory}
                            onChange={(e) =>
                              updateTriageDraft(group.group_key, { customCategory: e.target.value })
                            }
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' && chosenCat) {
                                e.preventDefault();
                                if (group.suggested_pattern && !anyRuleBusy) {
                                  void handleTriageSaveRule(group);
                                } else if (!group.suggested_pattern && group.tx_ids.length > 0 && !busyBulk) {
                                  void handleTriageAssignOnly(group);
                                }
                              } else if (e.key === 'Escape') {
                                e.preventDefault();
                                e.stopPropagation();
                                updateTriageDraft(group.group_key, { category: '', customCategory: '' });
                                window.setTimeout(() => triageSelectRefs.current[group.group_key]?.focus(), 0);
                              }
                            }}
                          />
                        )}

                        <select
                          aria-label={`Triage type for ${group.display_name}`}
                          className="fp-select fp-select--compact"
                          disabled={isBusy}
                          value={draft.txType}
                          onChange={(e) => updateTriageDraft(group.group_key, { txType: e.target.value })}
                        >
                          <option value="">Type: Auto</option>
                          <option value="transfer">Transfer (Exclude)</option>
                          <option value="fx_conversion">FX Conversion (Exclude)</option>
                          <option value="fee">Fee</option>
                          <option value="tax">Tax</option>
                          <option value="property_expense">Property Expense</option>
                        </select>

                        {(draft.txType === 'property_expense' || draft.txType === 'rent') &&
                          linkableProperties.length > 0 && (
                            <select
                              aria-label={`Triage property for ${group.display_name}`}
                              className="fp-select fp-select--compact"
                              disabled={isBusy}
                              value={draft.propertyId}
                              onChange={(e) =>
                                updateTriageDraft(group.group_key, { propertyId: e.target.value })
                              }
                            >
                              <option value="">Property: None</option>
                              {linkableProperties.map((p) => {
                                const roleLabel =
                                  p.property_role === 'primary_residence' ? 'Primary' : 'Rental';
                                return (
                                  <option key={p.id} value={p.id}>
                                    {`${p.name} (${roleLabel}${p.sold ? ', sold' : ''})`}
                                  </option>
                                );
                              })}
                            </select>
                          )}

                        <button
                          type="button"
                          className="fp-btn fp-btn--primary fp-btn--xs"
                          disabled={isBusy || anyRuleBusy || !chosenCat || !group.suggested_pattern}
                          title={
                            group.suggested_pattern
                              ? `Save regex rule '${group.suggested_pattern}' for past & future matches`
                              : 'No safe auto-rule pattern; use Only These or Regex editor'
                          }
                          aria-label={`Save Rule for ${group.display_name}`}
                          onClick={() => void handleTriageSaveRule(group)}
                        >
                          <Plus size={11} aria-hidden="true" /> {busyMode === 'rule' ? 'Saving…' : 'Save Rule'}
                        </button>

                        <button
                          type="button"
                          className="fp-btn fp-btn--xs"
                          disabled={
                            isBusy || busyBulk || hasOverlappingBusyTx || !chosenCat || group.tx_ids.length === 0
                          }
                          title={
                            group.tx_ids_truncated
                              ? `Assign first ${group.tx_ids.length} of ${group.tx_count} transactions (use Save Rule for all)`
                              : `Assign only these ${group.tx_ids.length} transaction(s) without creating a rule`
                          }
                          aria-label={`Categorize only these for ${group.display_name}`}
                          onClick={() => void handleTriageAssignOnly(group)}
                        >
                          {busyMode === 'assign'
                            ? 'Applying…'
                            : group.tx_ids_truncated
                              ? `Only First ${group.tx_ids.length} of ${group.tx_count}`
                              : `Only These (${group.tx_ids.length})`}
                        </button>

                        {(group.suggested_pattern || group.sample_merchant || group.sample_description) && (
                          <button
                            type="button"
                            className="fp-btn fp-btn--xs"
                            disabled={isBusy || anyRuleBusy}
                            aria-label={`Edit regex for ${group.display_name}`}
                            title="Refine regex pattern and test matches in the Rule Editor below"
                            onClick={() => handlePrefillFromTriage(group)}
                          >
                            <Edit3 size={11} aria-hidden="true" /> Regex
                          </button>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>

              {uncategorizedGroups.length > 8 && (
                <div>
                  <button
                    type="button"
                    className="fp-btn fp-btn--xs"
                    onClick={() => setShowAllTriageGroups((v) => !v)}
                  >
                    {showAllTriageGroups
                      ? 'Show top 8 merchants'
                      : `Show all ${uncategorizedGroups.length} uncategorized merchants`}
                  </button>
                </div>
              )}
            </>
          )}
        </section>
      )}

      {spending.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Spending & FX Notes
          </strong>
          {spending.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      <div className="fp-grid-2">
        <div className="fp-card">
          <h3 className="fp-card-title">Category Spend ({chartCcy})</h3>
          {categoryChartData.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No categorized spending transactions in this window.
            </p>
          ) : (
            <div style={{ width: '100%', height: 230 }}>
              <ResponsiveContainer>
                <BarChart data={categoryChartData}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="category" tick={{ fontSize: 10 }} />
                  <YAxis
                    tick={{ fontSize: 10 }}
                    tickFormatter={(v) => formatCompactCurrency(v, chartCcy)}
                  />
                  <Tooltip
                    formatter={(val: unknown) =>
                      typeof val === 'number' && Number.isFinite(val)
                        ? formatSignedCurrency(val, chartCcy, 0)
                        : String(val ?? '—')
                    }
                  />
                  <Bar dataKey="Spend" fill="#0d9488" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </div>

        <div className="fp-card">
          <h3 className="fp-card-title">Monthly Income vs. Spend ({chartCcy})</h3>
          {trendChartData.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No monthly cash-flow history available in this window.
            </p>
          ) : (
            <div style={{ width: '100%', height: 230 }}>
              <ResponsiveContainer>
                <BarChart data={trendChartData}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                  <XAxis dataKey="month" tick={{ fontSize: 10 }} />
                  <YAxis
                    tick={{ fontSize: 10 }}
                    tickFormatter={(v) => formatCompactCurrency(v, chartCcy)}
                  />
                  <Tooltip
                    itemSorter={keepSeriesOrder}
                    formatter={(val: unknown) =>
                      typeof val === 'number' && Number.isFinite(val)
                        ? formatSignedCurrency(val, chartCcy, 0)
                        : String(val ?? '—')
                    }
                  />
                  <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                  <Bar dataKey="Income" fill="#0d9488" radius={[4, 4, 0, 0]} />
                  <Bar dataKey="Spend" fill="#f59e0b" radius={[4, 4, 0, 0]} />
                </BarChart>
              </ResponsiveContainer>
            </div>
          )}
        </div>
      </div>

      <div className="fp-grid-2">
        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">
              <Repeat size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Recurring
              Subscriptions & Bills ({spending.recurring_charges.length})
            </h3>
            <span className="fp-kpi-sub">
              {formatMoney(s.recurring_monthly_usd, currency, fx)}/mo
            </span>
          </div>

          {spending.recurring_charges.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No recurring charges detected yet (requires ≥ 3 regular occurrences).
            </p>
          ) : (
            <div className="fp-table-wrap">
              <table className="fp-table">
                <thead>
                  <tr>
                    <th>Merchant</th>
                    <th>Cadence</th>
                    <th className="num">Avg ({currency})</th>
                    <th className="num">Annualized</th>
                    <th className="num">Count</th>
                    <th>Last Date</th>
                  </tr>
                </thead>
                <tbody>
                  {spending.recurring_charges.map((rec, idx) => (
                    <tr key={`${rec.merchant}-${rec.cadence}-${idx}`}>
                      <td>
                        <strong>{rec.merchant}</strong>
                        <div className="fp-kpi-sub">{rec.category}</div>
                      </td>
                      <td>
                        <span className="fp-badge fp-badge--readonly">{formatCadence(rec.cadence)}</span>
                      </td>
                      <td className="num">{formatMoney(rec.avg_amount_usd, currency, fx)}</td>
                      <td className="num">{formatMoney(rec.annualized_usd, currency, fx)}</td>
                      <td className="num">{rec.occurrences}</td>
                      <td className="fp-muted">{rec.last_date}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="fp-card">
          <div className="fp-card-header">
            <h3 className="fp-card-title">Spend by Currency</h3>
            <span className="fp-kpi-sub">{spending.by_currency.length} currencies</span>
          </div>

          {spending.by_currency.length === 0 ? (
            <p className="fp-muted" style={{ margin: 0 }}>
              No multi-currency spending breakdown available yet.
            </p>
          ) : (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {spending.by_currency.map((slice) => (
                <div key={slice.currency}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
                    <strong>{slice.currency}</strong>
                    <span className="fp-muted">
                      {slice.share_pct.toFixed(1)}% ({formatLocalAmount(slice.spend_local, slice.currency, 0)} ≈{' '}
                      {formatMoney(slice.spend_usd, currency, fx)})
                    </span>
                  </div>
                  <div className="fp-bar-track" aria-hidden="true">
                    <div
                      className="fp-bar-fill"
                      style={{ width: `${Math.min(100, Math.max(2, slice.share_pct))}%` }}
                    />
                  </div>
                </div>
              ))}
            </div>
          )}

          {spending.by_category.length > 0 && (
            <div style={{ borderTop: '1px solid var(--fp-border)', paddingTop: 8, marginTop: 4 }}>
              <div className="fp-card-title" style={{ marginBottom: 6 }}>
                Top Categories (Monthly Avg — click to filter)
              </div>
              <div className="fp-table-wrap">
                <table className="fp-table">
                  <thead>
                    <tr>
                      <th>Category</th>
                      <th className="num">Share</th>
                      <th className="num">Monthly Avg</th>
                      <th className="num">Txs</th>
                    </tr>
                  </thead>
                  <tbody>
                    {spending.by_category.slice(0, 6).map((cat) => {
                      const isActiveCat = activeCategory.toLowerCase() === cat.category.toLowerCase();
                      const isUncat = cat.category.toLowerCase() === 'uncategorized';
                      return (
                        <tr key={cat.category}>
                          <td>
                            <button
                              type="button"
                              className="fp-category-link"
                              aria-pressed={isActiveCat}
                              disabled={busyFilters}
                              onClick={() =>
                                void handleCategoryFilterSelect(isActiveCat ? '' : cat.category)
                              }
                            >
                              {isUncat ? (
                                <span className="fp-badge fp-badge--warn">{cat.category}</span>
                              ) : (
                                cat.category
                              )}
                            </button>
                          </td>
                          <td className="num">{cat.share_pct.toFixed(1)}%</td>
                          <td className="num">{formatCategoryMonthlyAvg(cat)}</td>
                          <td className="num">{cat.tx_count}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      </div>

      <div ref={txCardRef} className="fp-card">
        <div className="fp-card-header" style={{ flexWrap: 'wrap' }}>
          <h3 className="fp-card-title">
            Transactions & Inline Category Rule Editor ({filteredTransactions.length} shown of{' '}
            {activeCategory
              ? `${txFilteredTotal} in ${activeCategory} / ${spending.transactions_total_count} total`
              : spending.transactions_total_count}
            )
          </h3>
          <div className="fp-controls">
            {uncategorizedSummary.tx_count === 0 && uncategorizedSummary.total_spend_tx_count > 0 && (
              <span className="fp-badge fp-badge--ok">100% Categorized</span>
            )}
            <span className="fp-badge">{spending.category_rules.length} Rules</span>
          </div>
        </div>

        <datalist id={categoriesDatalistId}>
          {availableCategories.map((cat) => (
            <option key={cat} value={cat} />
          ))}
        </datalist>

        <form
          className="fp-form-row"
          onSubmit={handleSaveRule}
          aria-label="Add or Update Category Rule"
          style={{ paddingBottom: 6, borderBottom: '1px solid var(--fp-border)' }}
        >
          {editingRuleId !== null && (
            <span className="fp-badge fp-badge--warn">Editing Rule #{editingRuleId}</span>
          )}
          <input
            ref={rulePatternRef}
            type="text"
            aria-label="Regex / Merchant Pattern"
            className="fp-input"
            style={{ flex: '1 1 200px' }}
            placeholder="Regex / Merchant Pattern (e.g. mercadona|carrefour)"
            disabled={anyRuleBusy}
            value={rulePattern}
            onChange={(e) => {
              invalidatePreview();
              setRulePattern(e.target.value);
            }}
          />
          <input
            ref={ruleCategoryRef}
            type="text"
            list={categoriesDatalistId}
            aria-label="Category"
            className="fp-input"
            style={{ flex: '1 1 140px' }}
            placeholder="Category (e.g. Groceries)"
            disabled={anyRuleBusy}
            value={ruleCategory}
            onChange={(e) => {
              const v = e.target.value;
              const prevInferred = inferTransferTxType(ruleCategory);
              const nextInferred = inferTransferTxType(v);
              setRuleCategory(v);
              if (nextInferred && (!ruleTxType || (prevInferred && ruleTxType === prevInferred))) {
                setRuleTxType(nextInferred);
              } else if (prevInferred && !nextInferred && ruleTxType === prevInferred) {
                setRuleTxType('');
              }
            }}
          />
          <select
            aria-label="Rule Transaction Type"
            className="fp-select"
            disabled={anyRuleBusy}
            value={ruleTxType}
            onChange={(e) => {
              const v = e.target.value;
              const prevInferred = inferTransferTxType(ruleCategory);
              setRuleTxType(v);
              if (
                (v === 'transfer' || v === 'fx_conversion') &&
                (!ruleCategory.trim() || (prevInferred && ruleTxType === prevInferred))
              ) {
                setRuleCategory(v === 'fx_conversion' ? 'FX Conversion' : 'Transfer');
              }
            }}
          >
            <option value="">Type: Auto (Spend/Income)</option>
            <option value="spend">Type: Spend</option>
            <option value="income">Type: Income</option>
            <option value="transfer">Type: Transfer</option>
            <option value="fx_conversion">Type: FX Conversion</option>
            <option value="fee">Type: Fee</option>
            <option value="tax">Type: Tax</option>
            <option value="property_expense">Type: Property Expense</option>
            <option value="rent">Type: Rent</option>
          </select>
          {(ruleTxType === 'property_expense' || ruleTxType === 'rent') &&
            linkableProperties.length > 0 && (
              <select
                aria-label="Rule Property"
                className="fp-select"
                disabled={anyRuleBusy}
                value={rulePropertyId}
                onChange={(e) => setRulePropertyId(e.target.value)}
              >
                <option value="">Property: Unlinked</option>
                {linkableProperties.map((p) => (
                  <option key={p.id} value={p.id}>
                    Property: {p.label}
                  </option>
                ))}
              </select>
            )}
          <button
            type="button"
            className="fp-btn"
            aria-label="Test Rule Pattern"
            disabled={busyPreview || anyRuleBusy || !rulePattern.trim()}
            onClick={() => void handlePreviewRule()}
          >
            <FlaskConical size={13} aria-hidden="true" /> {busyPreview ? 'Testing…' : 'Test'}
          </button>
          <button type="submit" className="fp-btn fp-btn--primary" disabled={anyRuleBusy}>
            <Plus size={13} aria-hidden="true" />{' '}
            {busyRule ? 'Saving…' : editingRuleId !== null ? 'Update Rule' : 'Save Rule'}
          </button>
          {editingRuleId !== null && (
            <button type="button" className="fp-btn" disabled={anyRuleBusy} onClick={handleCancelEditRule}>
              Cancel Edit
            </button>
          )}
        </form>

        {rulePreview && (
          <div
            role={rulePreview.valid ? 'status' : 'alert'}
            className={`fp-alert ${rulePreview.valid ? '' : 'fp-alert--danger'}`}
          >
            {!rulePreview.valid ? (
              <span>{rulePreview.error || 'Invalid regex pattern.'}</span>
            ) : (
              <>
                <div>
                  <strong>Pattern preview ({filters.window} — saving applies across all dates):</strong> Matches{' '}
                  <strong>{rulePreview.match_count}</strong> rule-eligible transaction
                  {rulePreview.match_count === 1 ? '' : 's'} ({rulePreview.uncategorized_match_count}{' '}
                  Uncategorized, {rulePreview.already_categorized_match_count} already categorized
                  {rulePreview.locked_match_count > 0
                    ? `, ${rulePreview.locked_match_count} manually locked — preserved`
                    : ''}
                  ).
                </div>
                {rulePreview.sample_matches.length > 0 && (
                  <div className="fp-kpi-sub">
                    Samples:{' '}
                    {rulePreview.sample_matches
                      .map(
                        (m) =>
                          `${m.booking_date} ${m.merchant || m.description} (${m.category}, ${formatLocalAmount(m.amount_local, m.currency, 2)})`,
                      )
                      .join(' • ')}
                  </div>
                )}
              </>
            )}
          </div>
        )}

        {ruleFeedback && (
          <div
            role={ruleFeedback.kind === 'error' ? 'alert' : 'status'}
            aria-live={ruleFeedback.kind === 'error' ? undefined : 'polite'}
            className={`fp-alert ${ruleFeedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
          >
            {ruleFeedback.text}
          </div>
        )}

        {spending.category_rules.length > 0 && (
          <div className="fp-rule-list" role="group" aria-label="Active Category Rules">
            <span className="fp-kpi-sub">Active rules:</span>
            {visibleRules.map((r) => {
              const nid = parseNumericId(r.id);
              const isConfirming = nid !== null && confirmDeleteRuleId === nid;
              const isDeleting = nid !== null && busyDeleteRuleId === nid;
              return (
                <span key={String(r.id)} className="fp-rule-chip">
                  <span>
                    <code>{r.pattern}</code> → {r.category}
                  </span>
                  {r.tx_type && <span className="fp-kpi-sub">({r.tx_type})</span>}
                  {r.property_id && (
                    <span className="fp-badge">
                      {linkableProperties.find((p) => p.id === r.property_id)?.label || r.property_id}
                    </span>
                  )}
                  {nid !== null && !isConfirming && (
                    <>
                      <button
                        type="button"
                        className="fp-btn fp-btn--xs"
                        aria-label={`Edit rule ${r.pattern}`}
                        disabled={anyRuleBusy}
                        onClick={() => handleStartEditRule(r)}
                      >
                        <Edit3 size={10} aria-hidden="true" /> Edit
                      </button>
                      <button
                        ref={(el) => {
                          ruleDeleteBtnRefs.current[nid] = el;
                        }}
                        type="button"
                        className="fp-btn fp-btn--xs"
                        aria-label={`Delete rule ${r.pattern}`}
                        disabled={anyRuleBusy}
                        onClick={() => {
                          setConfirmDeleteRuleId(nid);
                          window.setTimeout(() => ruleConfirmDeleteBtnRefs.current[nid]?.focus(), 0);
                        }}
                      >
                        <Trash2 size={10} aria-hidden="true" /> Delete
                      </button>
                    </>
                  )}
                  {nid !== null && isConfirming && (
                    <span
                      className="fp-controls"
                      style={{ gap: 4 }}
                      onKeyDown={(e) => {
                        if (e.key === 'Escape' && !anyRuleBusy) {
                          e.preventDefault();
                          e.stopPropagation();
                          setConfirmDeleteRuleId(null);
                          window.setTimeout(() => ruleDeleteBtnRefs.current[nid]?.focus(), 0);
                        }
                      }}
                    >
                      <button
                        ref={(el) => {
                          ruleConfirmDeleteBtnRefs.current[nid] = el;
                        }}
                        type="button"
                        className="fp-btn fp-btn--danger fp-btn--xs"
                        aria-label={`Confirm delete rule ${r.pattern}`}
                        disabled={anyRuleBusy}
                        onClick={() => void handleConfirmDeleteRule(r)}
                      >
                        {isDeleting ? 'Deleting…' : 'Confirm Delete'}
                      </button>
                      <button
                        type="button"
                        className="fp-btn fp-btn--xs"
                        aria-label={`Cancel delete rule ${r.pattern}`}
                        disabled={anyRuleBusy}
                        onClick={() => {
                          setConfirmDeleteRuleId(null);
                          window.setTimeout(() => ruleDeleteBtnRefs.current[nid]?.focus(), 0);
                        }}
                      >
                        Cancel
                      </button>
                    </span>
                  )}
                </span>
              );
            })}
            {spending.category_rules.length > 12 && (
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                onClick={() => setShowAllRules((v) => !v)}
              >
                {showAllRules ? 'Show fewer rules' : `Show all ${spending.category_rules.length} rules`}
              </button>
            )}
          </div>
        )}

        <div className="fp-form-row">
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flex: '1 1 220px', minWidth: 0 }}>
            <Search size={13} aria-hidden="true" className="fp-muted" />
            <input
              type="search"
              aria-label="Search transactions"
              className="fp-input"
              style={{ flex: 1, minWidth: 0 }}
              placeholder="Search merchant, description, category, or account..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>

          <button
            type="button"
            disabled={busyFilters}
            aria-pressed={activeCategory.toLowerCase() === 'uncategorized'}
            className={`fp-btn ${activeCategory.toLowerCase() === 'uncategorized' ? 'fp-btn--primary' : ''}`}
            onClick={() => void handleToggleUncategorizedOnly()}
          >
            <Filter size={12} aria-hidden="true" /> Uncategorized Only ({uncategorizedSummary.tx_count})
          </button>

          <select
            aria-label="Filter by Category"
            className="fp-select"
            disabled={busyFilters}
            value={activeCategory}
            onChange={(e) => void handleCategoryFilterSelect(e.target.value)}
          >
            <option value="">All Categories</option>
            {filterCategoryOptions.map((cat) => (
              <option key={cat} value={cat}>
                {cat}
              </option>
            ))}
          </select>

          <label
            className="fp-kpi-sub"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
            title={
              isTransferCategoryFilter
                ? 'Internal transfers are automatically shown while filtering by Transfer / FX Conversion'
                : undefined
            }
          >
            <input
              type="checkbox"
              checked={showInternalTransfers || isTransferCategoryFilter}
              disabled={isTransferCategoryFilter}
              onChange={(e) => setShowInternalTransfers(e.target.checked)}
            />
            <ArrowLeftRight size={12} aria-hidden="true" /> Show Internal Transfers ({internalCountInList})
          </label>
        </div>

        {selectedTxIds.length > 0 && (
          <div className="fp-bulk-bar" role="region" aria-label="Bulk Categorize Selected Transactions">
            <strong>
              {selectedTxIds.length} transaction{selectedTxIds.length === 1 ? '' : 's'} selected
            </strong>
            <select
              ref={bulkSelectRef}
              aria-label="Bulk Category"
              className="fp-select fp-select--compact"
              disabled={busyBulk}
              value={bulkCategory}
              onChange={(e) => {
                const v = e.target.value;
                const prevResolved =
                  bulkCategory === CUSTOM_CATEGORY_SENTINEL ? bulkCustomCategory : bulkCategory;
                const prevInferred = inferTransferTxType(prevResolved);
                const nextInferred = v === CUSTOM_CATEGORY_SENTINEL ? '' : inferTransferTxType(v);
                setBulkCategory(v);
                if (v !== bulkCategory) {
                  setBulkCustomCategory('');
                }
                if (nextInferred && (!bulkTxType || (prevInferred && bulkTxType === prevInferred))) {
                  setBulkTxType(nextInferred);
                } else if (prevInferred && !nextInferred && bulkTxType === prevInferred) {
                  setBulkTxType('');
                }
              }}
            >
              <option value="">Choose category...</option>
              {bulkCategory &&
                bulkCategory !== CUSTOM_CATEGORY_SENTINEL &&
                !availableCategories.includes(bulkCategory) && (
                  <option value={bulkCategory}>{bulkCategory}</option>
                )}
              {availableCategories.map((cat) => (
                <option key={cat} value={cat}>
                  {cat}
                </option>
              ))}
              <option value={CUSTOM_CATEGORY_SENTINEL}>+ Custom category...</option>
            </select>
            {bulkCategory === CUSTOM_CATEGORY_SENTINEL && (
              <input
                type="text"
                autoFocus
                aria-label="Bulk Custom Category"
                className="fp-input fp-input--compact"
                placeholder="New category..."
                disabled={busyBulk}
                value={bulkCustomCategory}
                onChange={(e) => {
                  const v = e.target.value;
                  const prevInferred = inferTransferTxType(bulkCustomCategory);
                  const nextInferred = inferTransferTxType(v);
                  setBulkCustomCategory(v);
                  if (nextInferred && (!bulkTxType || (prevInferred && bulkTxType === prevInferred))) {
                    setBulkTxType(nextInferred);
                  } else if (prevInferred && !nextInferred && bulkTxType === prevInferred) {
                    setBulkTxType('');
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && bulkCustomCategory.trim() && !busyBulk && !hasBusySelectedTx) {
                    e.preventDefault();
                    void handleBulkApply();
                  } else if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    const prevInferred = inferTransferTxType(bulkCustomCategory);
                    setBulkCategory('');
                    setBulkCustomCategory('');
                    if (prevInferred && bulkTxType === prevInferred) {
                      setBulkTxType('');
                    }
                    window.setTimeout(() => bulkSelectRef.current?.focus(), 0);
                  }
                }}
              />
            )}
            <select
              aria-label="Bulk Transaction Type"
              className="fp-select fp-select--compact"
              disabled={busyBulk}
              value={bulkTxType}
              onChange={(e) => {
                const v = e.target.value;
                const prevResolved =
                  bulkCategory === CUSTOM_CATEGORY_SENTINEL ? bulkCustomCategory : bulkCategory;
                const prevInferred = inferTransferTxType(prevResolved);
                setBulkTxType(v);
                if (
                  (v === 'transfer' || v === 'fx_conversion') &&
                  (!bulkCategory || (prevInferred && bulkTxType === prevInferred))
                ) {
                  setBulkCategory(v === 'fx_conversion' ? 'FX Conversion' : 'Transfer');
                  if (bulkCategory === CUSTOM_CATEGORY_SENTINEL) {
                    setBulkCustomCategory('');
                  }
                }
              }}
            >
              <option value="">Keep Type</option>
              <option value="spend">Spend</option>
              <option value="income">Income</option>
              <option value="transfer">Transfer (Exclude)</option>
              <option value="fx_conversion">FX Conversion (Exclude)</option>
              <option value="fee">Fee</option>
              <option value="tax">Tax</option>
              <option value="property_expense">Property Expense</option>
              <option value="rent">Rent</option>
            </select>
            {(bulkTxType === 'property_expense' || bulkTxType === 'rent') &&
              linkableProperties.length > 0 && (
                <select
                  aria-label="Bulk Property"
                  className="fp-select fp-select--compact"
                  disabled={busyBulk}
                  value={bulkPropertyId}
                  onChange={(e) => setBulkPropertyId(e.target.value)}
                >
                  <option value="">Property: None</option>
                  {linkableProperties.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
              )}
            <button
              type="button"
              className="fp-btn fp-btn--primary fp-btn--xs"
              disabled={
                busyBulk ||
                hasBusySelectedTx ||
                !(bulkCategory === CUSTOM_CATEGORY_SENTINEL ? bulkCustomCategory.trim() : bulkCategory.trim())
              }
              onClick={() => void handleBulkApply()}
            >
              <Check size={11} aria-hidden="true" />{' '}
              {busyBulk ? 'Applying…' : `Apply to ${selectedTxIds.length}`}
            </button>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={busyBulk}
              onClick={() => setSelectedTxIds([])}
            >
              Clear
            </button>
          </div>
        )}

        {txFeedback && (
          <div
            role={txFeedback.kind === 'error' ? 'alert' : 'status'}
            aria-live={txFeedback.kind === 'error' ? undefined : 'polite'}
            className={`fp-alert ${txFeedback.kind === 'error' ? 'fp-alert--danger' : ''}`}
          >
            {txFeedback.text}
          </div>
        )}

        {filteredTransactions.length === 0 ? (
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
            <p className="fp-muted" style={{ margin: 0 }}>
              {spending.transactions_total_count === 0
                ? 'No banking or card transactions found in this period.'
                : activeCategory.toLowerCase() === 'uncategorized' &&
                    uncategorizedSummary.tx_count === 0 &&
                    !searchQuery.trim()
                  ? 'All living spend transactions in this period are categorized.'
                  : 'No transactions match the current search, category, or transfer filter.'}
            </p>
            {(activeCategory || searchQuery.trim()) && (
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                disabled={busyFilters}
                onClick={() => {
                  setSearchQuery('');
                  if (activeCategory) {
                    void handleCategoryFilterSelect('');
                  }
                }}
              >
                Show All Transactions
              </button>
            )}
          </div>
        ) : (
          <div className="fp-table-wrap">
            <table className="fp-table">
              <thead>
                <tr>
                  <th style={{ width: 28 }}>
                    <input
                      ref={selectAllRef}
                      type="checkbox"
                      aria-label="Select all visible transactions"
                      checked={allVisibleSelected}
                      disabled={busyBulk || enabledSelectableIds.length === 0}
                      onChange={(e) => {
                        const enabledSet = new Set(enabledSelectableIds);
                        if (e.target.checked) {
                          setSelectedTxIds((prev) =>
                            Array.from(new Set([...prev.filter((id) => !enabledSet.has(id)), ...enabledSelectableIds])),
                          );
                        } else {
                          setSelectedTxIds((prev) => prev.filter((id) => !enabledSet.has(id)));
                        }
                      }}
                    />
                  </th>
                  <th>Date</th>
                  <th>Account</th>
                  <th>Merchant / Description</th>
                  <th>Category</th>
                  <th className="num">Local</th>
                  <th className="num">Amount ({currency})</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {filteredTransactions.map((tx) => {
                  const nid = parseNumericId(tx.id);
                  const canCategorize = tx.can_categorize !== false;
                  const isTransfer = Boolean(tx.is_internal_transfer);
                  const isRecurring = Boolean(tx.is_recurring);
                  const isLocked = Boolean(tx.category_locked);
                  const lowerType = tx.tx_type.toLowerCase();
                  const isManualExcludedTransfer =
                    !isTransfer && (lowerType === 'transfer' || lowerType === 'fx_conversion');
                  const rowLabel = tx.merchant || tx.description || String(tx.id);
                  const rowAriaLabel =
                    (visibleLabelCounts.get(rowLabel) ?? 0) > 1
                      ? `${rowLabel} (${tx.booking_date}, ${formatLocalAmount(tx.amount_local, tx.currency, 2)})`
                      : rowLabel;
                  const isRowBusy =
                    busyBulk ||
                    (nid !== null && (Boolean(busyTxIds[String(nid)]) || busyTriageAssignTxIds.has(nid)));
                  const isCustomEditing = canCategorize && nid !== null && customRowTxId === nid;
                  const hasRuleText = Boolean((tx.merchant || tx.description || '').trim());
                  const displayVal = formatSignedCurrency(
                    pickDisplayVal(tx.amount_usd, tx.amount_eur, tx.amount_display),
                    currency,
                    2,
                  );
                  const rowCategoryOptions = Array.from(
                    new Set(
                      ['Uncategorized', ...availableCategories, tx.category].filter(
                        (cat): cat is string =>
                          Boolean(cat) && cat.toLowerCase() !== CUSTOM_CATEGORY_SENTINEL,
                      ),
                    ),
                  );

                  return (
                    <tr key={String(tx.id)}>
                      <td>
                        {nid !== null && canCategorize ? (
                          <input
                            type="checkbox"
                            aria-label={`Select ${rowAriaLabel}`}
                            disabled={
                              busyBulk || Boolean(busyTxIds[String(nid)]) || busyTriageAssignTxIds.has(nid)
                            }
                            checked={selectedIdSet.has(nid)}
                            onChange={(e) => {
                              setSelectedTxIds((prev) =>
                                e.target.checked
                                  ? Array.from(new Set([...prev, nid]))
                                  : prev.filter((id) => id !== nid),
                              );
                            }}
                          />
                        ) : !canCategorize ? (
                          <span
                            className="fp-muted"
                            title="Protected brokerage/investment record — cannot be categorized here"
                          >
                            —
                          </span>
                        ) : null}
                      </td>
                      <td className="fp-muted">{tx.booking_date}</td>
                      <td>{tx.account_name}</td>
                      <td style={{ whiteSpace: 'normal', minWidth: 160 }}>
                        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4 }}>
                          <strong>{tx.merchant || tx.description || '—'}</strong>
                          {isTransfer && (
                            <span className="fp-badge fp-badge--warn">Internal / FX Transfer</span>
                          )}
                          {isManualExcludedTransfer && (
                            <span className="fp-badge fp-badge--warn">Transfer (Excluded)</span>
                          )}
                          {isRecurring && (
                            <span className="fp-badge fp-badge--readonly">Recurring</span>
                          )}
                          {lowerType === 'pending' && (
                            <span className="fp-badge">Pending</span>
                          )}
                          {tx.property_id && (
                            <span className="fp-badge fp-badge--readonly">
                              {linkableProperties.find((p) => p.id === tx.property_id)?.label || tx.property_id}
                            </span>
                          )}
                          {tx.is_rental_excluded && (
                            <span className="fp-badge fp-badge--warn">Rental (Excluded)</span>
                          )}
                        </div>
                        {tx.description && tx.description !== tx.merchant && (
                          <div className="fp-kpi-sub">{tx.description}</div>
                        )}
                      </td>
                      <td>
                        <div className="fp-inline-cat-wrap">
                          {isCustomEditing ? (
                            <>
                              <input
                                type="text"
                                autoFocus
                                aria-label={`Custom category for ${rowAriaLabel}`}
                                className="fp-input fp-input--compact"
                                placeholder="New category..."
                                disabled={isRowBusy}
                                value={customRowCategory}
                                onChange={(e) => setCustomRowCategory(e.target.value)}
                                onKeyDown={(e) => {
                                  if (e.key === 'Enter') {
                                    e.preventDefault();
                                    if (customRowCategory.trim()) {
                                      void handleCategorizeSingleTx(tx, customRowCategory);
                                    }
                                  } else if (e.key === 'Escape') {
                                    e.preventDefault();
                                    e.stopPropagation();
                                    setCustomRowTxId(null);
                                    setCustomRowCategory('');
                                    if (nid !== null) {
                                      pendingFocusRowIdRef.current = nid;
                                    }
                                  }
                                }}
                              />
                              <button
                                type="button"
                                className="fp-btn fp-btn--primary fp-btn--xs"
                                aria-label={`Save custom category for ${rowAriaLabel}`}
                                disabled={isRowBusy || !customRowCategory.trim()}
                                onClick={() => void handleCategorizeSingleTx(tx, customRowCategory)}
                              >
                                <Check size={10} aria-hidden="true" />
                              </button>
                              <button
                                type="button"
                                className="fp-btn fp-btn--xs"
                                aria-label={`Cancel custom category for ${rowAriaLabel}`}
                                disabled={isRowBusy}
                                onClick={() => {
                                  setCustomRowTxId(null);
                                  setCustomRowCategory('');
                                  if (nid !== null) {
                                    pendingFocusRowIdRef.current = nid;
                                  }
                                }}
                              >
                                <X size={10} aria-hidden="true" />
                              </button>
                            </>
                          ) : nid !== null && canCategorize ? (
                            <select
                              ref={(el) => {
                                rowSelectRefs.current[nid] = el;
                              }}
                              aria-label={`Category for ${rowAriaLabel}`}
                              className="fp-select fp-select--compact"
                              disabled={isRowBusy}
                              value={tx.category}
                              onChange={(e) => {
                                const val = e.target.value;
                                if (val === CUSTOM_CATEGORY_SENTINEL) {
                                  setCustomRowTxId(nid);
                                  setCustomRowCategory('');
                                  return;
                                }
                                if (val && val !== tx.category) {
                                  void handleCategorizeSingleTx(tx, val);
                                }
                              }}
                            >
                              {rowCategoryOptions.map((cat) => (
                                <option key={cat} value={cat}>
                                  {cat}
                                </option>
                              ))}
                              <option value={CUSTOM_CATEGORY_SENTINEL}>+ Custom...</option>
                            </select>
                          ) : (
                            <span
                              className="fp-badge"
                              title={
                                !canCategorize
                                  ? 'Protected brokerage/investment record — read-only'
                                  : undefined
                              }
                            >
                              {tx.category}
                            </span>
                          )}

                          {canCategorize && isLocked && nid !== null && (
                            <button
                              type="button"
                              className="fp-btn fp-btn--xs"
                              disabled={isRowBusy}
                              aria-label={`Unlock automatic rules for ${rowAriaLabel}`}
                              title="Manual override locked — click to revert to automatic rules"
                              onClick={() => void handleCategorizeSingleTx(tx, 'Uncategorized')}
                            >
                              <RotateCcw size={10} aria-hidden="true" /> Manual
                            </button>
                          )}
                        </div>
                      </td>
                      <td className="num">{formatLocalAmount(tx.amount_local, tx.currency, 2)}</td>
                      <td
                        className="num"
                        style={{
                          color: tx.amount_usd > 0 ? 'var(--fp-success)' : undefined,
                          fontWeight: 600,
                        }}
                      >
                        {displayVal}
                      </td>
                      <td>
                        <div className="fp-controls" style={{ gap: 4 }}>
                          {canCategorize ? (
                            <>
                              <button
                                type="button"
                                className="fp-btn fp-btn--xs"
                                disabled={anyRuleBusy || !hasRuleText}
                                aria-label={`Create Rule for ${rowAriaLabel}`}
                                onClick={() => handlePrefillRule(tx)}
                              >
                                Create Rule
                              </button>
                              {nid !== null && !isTransfer && lowerType !== 'pending' && (
                                isManualExcludedTransfer ? (
                                  <button
                                    type="button"
                                    className="fp-btn fp-btn--xs"
                                    disabled={isRowBusy}
                                    aria-label={
                                      tx.amount_local > 0
                                        ? `Restore ${rowAriaLabel} to income`
                                        : `Restore ${rowAriaLabel} to living spend`
                                    }
                                    title="Restore transaction to spend/income"
                                    onClick={() => {
                                      const isTransferCat = ['transfer', 'fx conversion', 'fx_conversion'].includes(
                                        tx.category.trim().toLowerCase(),
                                      );
                                      const nextCat = isTransferCat ? 'Uncategorized' : tx.category;
                                      void handleCategorizeSingleTx(
                                        tx,
                                        nextCat,
                                        {
                                          txType: tx.amount_local > 0 ? 'income' : 'spend',
                                          lock: nextCat.trim().toLowerCase() !== 'uncategorized',
                                          statusText: `Restored '${rowLabel}' to ${tx.amount_local > 0 ? 'income' : 'spend'}.`,
                                        },
                                      );
                                    }}
                                  >
                                    Restore
                                  </button>
                                ) : tx.amount_local < 0 ? (
                                  <button
                                    type="button"
                                    className="fp-btn fp-btn--xs"
                                    disabled={isRowBusy}
                                    aria-label={`Mark ${rowAriaLabel} as transfer`}
                                    title="Mark as Transfer to exclude from living spend"
                                    onClick={() =>
                                      void handleCategorizeSingleTx(tx, 'Transfer', {
                                        txType: 'transfer',
                                        lock: true,
                                        statusText: `Marked '${rowLabel}' as Transfer (excluded from living spend).`,
                                      })
                                    }
                                  >
                                    Transfer
                                  </button>
                                ) : null
                              )}
                            </>
                          ) : (
                            <span
                              className="fp-kpi-sub"
                              title="Brokerage/investment transfer leg is protected and read-only"
                            >
                              Brokerage (read-only)
                            </span>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="fp-alert" role="note" aria-label="Spending Advisory Disclaimer">
        <span className="fp-muted">{spending.advisory_disclaimer || DEFAULT_DISCLAIMER}</span>
      </div>
    </>
  );
};
