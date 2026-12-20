import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts';
import { keepSeriesOrder } from '../lib/charts';
import {
  AlertTriangle,
  ChevronDown,
  ChevronRight,
  MessageSquare,
  Plus,
  Scale,
  ShieldCheck,
  Sliders,
  Sparkles,
  Tags,
  Trash2,
  X,
} from 'lucide-react';
import {
  AllocationTargetInput,
  CurrencyCode,
  HostBridge,
  ImportTickerCategoriesRequest,
  ImportTickerCategoriesResult,
  RebalancingPlan,
  ReclassifyHoldingsResult,
  SetTickerCategoryRequest,
  SetTickerCategoryResult,
  TickerCategoryMapping,
  formatMoney,
} from '../types';
import { CONTROL_CHAR_RE, errMsg, resolveFxRates } from '../lib/format';
import { useChatHandoff } from '../hooks/useChatHandoff';
import { FeedbackBanner } from './common/FeedbackBanner';
import {
  InlineHoldingCategoryCell,
  TickerCategoryManager,
  mergeInvestmentCategories,
  validateInvestmentCategoryInput,
} from './TickerCategoryManager';
import { LoadingCard } from './LoadingCard';

interface Props {
  rebalancing: RebalancingPlan | null;
  currency: CurrencyCode;
  bridge: HostBridge;
  canEdit?: boolean;
  tickerCategories?: TickerCategoryMapping[];
  availableCategories?: string[];
  onRecalculate: (contributionUsd: number, mode: RebalancingPlan['mode']) => Promise<void>;
  onSetTickerCategory?: (req: SetTickerCategoryRequest) => Promise<SetTickerCategoryResult>;
  onImportTickerCategories?: (req: ImportTickerCategoriesRequest) => Promise<ImportTickerCategoriesResult>;
  onReclassifyHoldings?: () => Promise<ReclassifyHoldingsResult>;
  onSaveAllocationTargets?: (targets: AllocationTargetInput[]) => Promise<void>;
}

interface TargetDraftRow {
  rowId: string;
  category: string;
  targetPct: string;
  driftBandAbsPct: string;
  driftBandRelPct: number;
  preferredTicker: string;
}

const MAX_PREFERRED_TICKER_LEN = 32;
const DEFAULT_DRIFT_BAND_ABS_PCT = 2;
const DEFAULT_DRIFT_BAND_REL_PCT = 20;
const DENSE_XAXIS_MAX_LABEL_LEN = 18;

function truncateDenseAxisLabel(val: unknown): string {
  const s = String(val ?? '');
  return s.length > DENSE_XAXIS_MAX_LABEL_LEN ? `${s.slice(0, DENSE_XAXIS_MAX_LABEL_LEN - 1)}…` : s;
}

export function buildAllocationChartData(categories: RebalancingPlan['categories']) {
  return categories.map((c) => ({
    name: c.category,
    Current: c.current_pct,
    Target: c.has_target === false ? null : c.target_pct,
  }));
}

export function formatAllocationTooltipValue(v: unknown): string {
  return typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(1)}%` : 'Unset';
}

function buildInitialTargetRows(rebalancing: RebalancingPlan, nextRowId: () => string): TargetDraftRow[] {
  const withTarget = rebalancing.categories.filter((c) =>
    typeof c.has_target === 'boolean' ? c.has_target : c.target_pct > 0,
  );
  const source =
    withTarget.length > 0
      ? withTarget
      : rebalancing.categories.filter(
          (c) => c.current_value_usd > 0 && c.category.trim().toLowerCase() !== 'uncategorized',
        );
  if (source.length === 0) {
    return [
      {
        rowId: nextRowId(),
        category: '',
        targetPct: '0',
        driftBandAbsPct: String(DEFAULT_DRIFT_BAND_ABS_PCT),
        driftBandRelPct: DEFAULT_DRIFT_BAND_REL_PCT,
        preferredTicker: '',
      },
    ];
  }
  return source.map((c) => {
    const absBand =
      typeof c.drift_band_abs_pct === 'number' && Number.isFinite(c.drift_band_abs_pct)
        ? c.drift_band_abs_pct
        : DEFAULT_DRIFT_BAND_ABS_PCT;
    const relBand =
      typeof c.drift_band_rel_pct === 'number' && Number.isFinite(c.drift_band_rel_pct)
        ? c.drift_band_rel_pct
        : DEFAULT_DRIFT_BAND_REL_PCT;
    return {
      rowId: nextRowId(),
      category: c.category,
      targetPct: String(Number(c.target_pct.toFixed(2))),
      driftBandAbsPct: String(Number(absBand.toFixed(4))),
      driftBandRelPct: relBand,
      preferredTicker: c.preferred_ticker || '',
    };
  });
}

export const AllocationTab: React.FC<Props> = ({
  rebalancing,
  currency,
  bridge,
  canEdit = true,
  tickerCategories = [],
  availableCategories,
  onRecalculate,
  onSetTickerCategory,
  onImportTickerCategories,
  onReclassifyHoldings,
  onSaveAllocationTargets,
}) => {
  const idPrefix = useId();
  const [contribution, setContribution] = useState<string>(String(rebalancing?.contribution_usd ?? 0));
  const [mode, setMode] = useState<RebalancingPlan['mode']>(rebalancing?.mode || 'cash_only');
  const [busy, setBusy] = useState(false);

  const [showCategoryManager, setShowCategoryManager] = useState(false);
  const [showTargetsEditor, setShowTargetsEditor] = useState(false);
  const [targetRows, setTargetRows] = useState<TargetDraftRow[]>([]);
  const [targetEditorError, setTargetEditorError] = useState<string | null>(null);
  const [busySaveTargets, setBusySaveTargets] = useState(false);

  const [expandedCategories, setExpandedCategories] = useState<Set<string>>(() => new Set());
  const [dismissedSingleCatKey, setDismissedSingleCatKey] = useState<string | null>(null);
  const [busyReclassify, setBusyReclassify] = useState(false);
  const [busyTickers, setBusyTickers] = useState<Record<string, boolean>>({});
  const [busyManagerCount, setBusyManagerCount] = useState(0);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const { busyChat, chatError, clearChatError, handoffToChat } = useChatHandoff(bridge);

  const mountedRef = useRef(true);
  const rowIdSeqRef = useRef(1);
  const busyReclassifyRef = useRef(false);
  const busySaveTargetsRef = useRef(false);
  const busyTickersRef = useRef<Set<string>>(new Set());
  const busyManagerCountRef = useRef(0);
  const editTargetsBtnRef = useRef<HTMLButtonElement | null>(null);
  const manageCategoriesBtnRef = useRef<HTMLButtonElement | null>(null);
  const pendingFocusPanelRef = useRef<'targets' | 'categories' | null>(null);
  const busyManager = busyManagerCount > 0;

  const nextRowId = () => `target-row-${rowIdSeqRef.current++}`;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const target = pendingFocusPanelRef.current;
    if (!target) return;
    if (target === 'targets' && !showTargetsEditor) {
      pendingFocusPanelRef.current = null;
      editTargetsBtnRef.current?.focus();
    } else if (target === 'categories' && !showCategoryManager) {
      pendingFocusPanelRef.current = null;
      manageCategoriesBtnRef.current?.focus();
    }
  }, [showTargetsEditor, showCategoryManager]);

  useEffect(() => {
    if (rebalancing) {
      setContribution(String(rebalancing.contribution_usd));
      setMode(rebalancing.mode);
    }
  }, [rebalancing]);

  useEffect(() => {
    if (!canEdit && showTargetsEditor) {
      setShowTargetsEditor(false);
    }
  }, [canEdit, showTargetsEditor]);

  useEffect(() => {
    if (!rebalancing) return;
    const validExpandable = new Set(
      rebalancing.categories.filter((c) => (c.holdings?.length ?? 0) > 0).map((c) => c.category),
    );
    setExpandedCategories((prev) => {
      let changed = false;
      const next = new Set<string>();
      for (const cat of prev) {
        if (validExpandable.has(cat)) {
          next.add(cat);
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [rebalancing]);

  const mergedCategories = useMemo(
    () =>
      mergeInvestmentCategories(
        availableCategories,
        rebalancing?.available_categories,
        tickerCategories.map((m) => m.category),
        rebalancing?.categories.map((c) => c.category),
      ),
    [availableCategories, rebalancing?.available_categories, rebalancing?.categories, tickerCategories],
  );

  const { targetTotalPct, hasInvalidTargetNumber, hasNegativeTarget, positiveTargetSum } = useMemo(() => {
    let total = 0;
    let posSum = 0;
    let hasInvalid = false;
    let hasNeg = false;
    for (const row of targetRows) {
      const trimmed = row.targetPct.trim();
      if (trimmed === '') {
        hasInvalid = true;
        continue;
      }
      const n = Number(trimmed);
      if (!Number.isFinite(n)) {
        hasInvalid = true;
        continue;
      }
      if (n < 0) {
        hasInvalid = true;
        hasNeg = true;
      } else if (n > 100) {
        hasInvalid = true;
      }
      total += n;
      if (n > 0) {
        posSum += n;
      }
    }
    if (!Number.isFinite(total) || !Number.isFinite(posSum)) {
      hasInvalid = true;
    }
    return {
      targetTotalPct: Number.isFinite(total) ? Number(total.toFixed(2)) : Number.NaN,
      hasInvalidTargetNumber: hasInvalid,
      hasNegativeTarget: hasNeg,
      positiveTargetSum: posSum,
    };
  }, [targetRows]);

  const quickAddHeldCategories = useMemo(() => {
    if (!rebalancing) return [];
    const existing = new Set(targetRows.map((r) => r.category.trim().toLowerCase()).filter(Boolean));
    return rebalancing.categories.filter((c) => {
      const lower = c.category.trim().toLowerCase();
      return c.current_value_usd > 0 && lower !== 'uncategorized' && !existing.has(lower);
    });
  }, [rebalancing, targetRows]);

  if (!rebalancing) {
    return <LoadingCard message="Loading Allocation & Rebalancing analysis..." />;
  }

  const fx = resolveFxRates(rebalancing.fx_rates_usd, rebalancing.fx_usd_per_eur);
  const chartData = buildAllocationChartData(rebalancing.categories);
  const isDenseChart = chartData.length > 6;

  // Detect uncategorized holdings or a multi-ticker portfolio collapsed into a single category
  const uncategorizedCategory = rebalancing.categories.find(
    (c) => c.category.trim().toLowerCase() === 'uncategorized' && c.current_value_usd > 0,
  );
  const uncategorizedCount =
    typeof rebalancing.uncategorized_count === 'number'
      ? rebalancing.uncategorized_count
      : (uncategorizedCategory?.holdings_count ?? uncategorizedCategory?.holdings?.length ?? (uncategorizedCategory ? 1 : 0));

  const heldCategories = rebalancing.categories.filter((c) => c.current_value_usd > 0);
  const singleCategoryCollapsed =
    heldCategories.length === 1 &&
    (heldCategories[0].holdings_count ?? heldCategories[0].holdings?.length ?? 0) > 1;
  const singleCategoryHoldingsCount = singleCategoryCollapsed
    ? (heldCategories[0].holdings_count ?? heldCategories[0].holdings?.length ?? 0)
    : 0;
  const singleCategoryKey = singleCategoryCollapsed
    ? `${heldCategories[0].category}:${singleCategoryHoldingsCount}`
    : null;
  const showSingleCategoryHint = singleCategoryCollapsed && dismissedSingleCatKey !== singleCategoryKey;
  const showClassificationHint = uncategorizedCount > 0 || showSingleCategoryHint;

  const handleRecalc = async () => {
    setBusy(true);
    try {
      const parsed = Number(contribution) || 0;
      await onRecalculate(parsed, mode);
    } finally {
      if (mountedRef.current) setBusy(false);
    }
  };

  const handleDiscuss = async () => {
    const context = JSON.stringify({
      mode: rebalancing.mode,
      contribution_usd: rebalancing.contribution_usd,
      drift_alerts: rebalancing.drift_alerts,
      concentration_alerts: rebalancing.concentration_alerts,
      residual_drift_notes: rebalancing.residual_drift_notes,
      actions: rebalancing.categories.filter((c) => c.action !== 'Hold'),
    });
    await handoffToChat(
      `Walk me through this ${rebalancing.mode} rebalancing plan for ${formatMoney(rebalancing.contribution_usd, currency, fx)} and suggest the cleanest tax-aware execution checklist I can perform manually.`,
      `Rebalancing Plan Snapshot: ${context}`,
    );
  };

  const runManagerMutation = async <T,>(fn: () => Promise<T>): Promise<T> => {
    busyManagerCountRef.current += 1;
    setBusyManagerCount((c) => c + 1);
    try {
      return await fn();
    } finally {
      busyManagerCountRef.current = Math.max(0, busyManagerCountRef.current - 1);
      if (mountedRef.current) {
        setBusyManagerCount((c) => Math.max(0, c - 1));
      }
    }
  };

  const handleToggleTargetsEditor = () => {
    if (!canEdit || !onSaveAllocationTargets || busySaveTargetsRef.current) return;
    setTargetEditorError(null);
    if (!showTargetsEditor) {
      setTargetRows(buildInitialTargetRows(rebalancing, nextRowId));
      setShowTargetsEditor(true);
    } else {
      setShowTargetsEditor(false);
    }
  };

  const handleAddTargetRow = (category = '', preferredTicker = '') => {
    setTargetEditorError(null);
    setTargetRows((prev) => [
      ...prev,
      {
        rowId: nextRowId(),
        category,
        targetPct: '0',
        driftBandAbsPct: String(DEFAULT_DRIFT_BAND_ABS_PCT),
        driftBandRelPct: DEFAULT_DRIFT_BAND_REL_PCT,
        preferredTicker,
      },
    ]);
  };

  const handleUpdateTargetRow = (
    rowId: string,
    field: 'category' | 'targetPct' | 'driftBandAbsPct' | 'preferredTicker',
    value: string,
  ) => {
    setTargetEditorError(null);
    setTargetRows((prev) => prev.map((r) => (r.rowId === rowId ? { ...r, [field]: value } : r)));
  };

  const handleRemoveTargetRow = (rowId: string) => {
    setTargetEditorError(null);
    setTargetRows((prev) => prev.filter((r) => r.rowId !== rowId));
  };

  const handleNormalizeTargets = () => {
    setTargetEditorError(null);
    setTargetRows((prev) => {
      const parsed = prev.map((r) => {
        const n = Number(r.targetPct);
        return Number.isFinite(n) && n > 0 ? n : 0;
      });
      const sum = parsed.reduce((acc, v) => acc + v, 0);
      if (!Number.isFinite(sum) || sum <= 0) return prev;

      // Largest Remainder (Hamilton) apportionment over 1,000 integer tenths (0.1% units)
      const exactTenths = parsed.map((v) => (v / sum) * 1000);
      const floors = exactTenths.map((x) => Math.floor(x));
      let remaining = 1000 - floors.reduce((acc, v) => acc + v, 0);

      const positiveOrder = exactTenths
        .map((x, idx) => ({ idx, frac: x - floors[idx], pos: parsed[idx] > 0 }))
        .filter((item) => item.pos)
        .sort((a, b) => (b.frac !== a.frac ? b.frac - a.frac : a.idx - b.idx));

      for (let i = 0; i < remaining && i < positiveOrder.length; i += 1) {
        floors[positiveOrder[i].idx] += 1;
      }
      while (remaining < 0) {
        let decIdx: number | undefined;
        for (let i = positiveOrder.length - 1; i >= 0; i -= 1) {
          if (floors[positiveOrder[i].idx] > 0) {
            decIdx = positiveOrder[i].idx;
            break;
          }
        }
        if (decIdx === undefined) break;
        floors[decIdx] -= 1;
        remaining += 1;
      }

      return prev.map((r, idx) => ({
        ...r,
        targetPct: String(Number((floors[idx] / 10).toFixed(1))),
      }));
    });
  };

  const handleSaveTargets = async (e: React.FormEvent) => {
    e.preventDefault();
    if (
      !canEdit ||
      !onSaveAllocationTargets ||
      busySaveTargetsRef.current ||
      busyReclassifyRef.current ||
      busyTickersRef.current.size > 0 ||
      busyManagerCountRef.current > 0
    ) {
      return;
    }
    setTargetEditorError(null);
    setActionError(null);
    setStatusMessage(null);

    if (targetRows.length === 0) {
      setTargetEditorError('Add at least one target allocation row before saving.');
      return;
    }

    const seen = new Set<string>();
    const payload: AllocationTargetInput[] = [];

    for (let i = 0; i < targetRows.length; i += 1) {
      const row = targetRows[i];
      const catErr = validateInvestmentCategoryInput(row.category);
      if (catErr) {
        setTargetEditorError(`Row ${i + 1}: ${catErr}`);
        return;
      }
      const cleanCat = row.category.trim().replace(/\s+/g, ' ');
      const key = cleanCat.toLowerCase();
      if (seen.has(key)) {
        setTargetEditorError(`Duplicate category "${cleanCat}" — each target category must be unique.`);
        return;
      }
      seen.add(key);

      const pct = Number(row.targetPct);
      if (row.targetPct.trim() === '' || !Number.isFinite(pct) || pct < 0 || pct > 100) {
        setTargetEditorError(`Row ${i + 1} (${cleanCat}): Target % must be a finite number between 0 and 100.`);
        return;
      }

      const absDrift = Number(row.driftBandAbsPct);
      if (row.driftBandAbsPct.trim() === '' || !Number.isFinite(absDrift) || absDrift < 0 || absDrift > 50) {
        setTargetEditorError(`Row ${i + 1} (${cleanCat}): Abs Drift % must be a finite number between 0 and 50.`);
        return;
      }

      if (CONTROL_CHAR_RE.test(row.preferredTicker)) {
        setTargetEditorError(`Row ${i + 1} (${cleanCat}): Preferred ticker is invalid.`);
        return;
      }
      const cleanPref = row.preferredTicker.trim();
      if (cleanPref.length > MAX_PREFERRED_TICKER_LEN) {
        setTargetEditorError(`Row ${i + 1} (${cleanCat}): Preferred ticker is invalid.`);
        return;
      }

      payload.push({
        category: cleanCat,
        target_pct: pct,
        drift_band_abs_pct: absDrift,
        drift_band_rel_pct: Number.isFinite(row.driftBandRelPct)
          ? row.driftBandRelPct
          : DEFAULT_DRIFT_BAND_REL_PCT,
        preferred_ticker: cleanPref || null,
      });
    }

    busySaveTargetsRef.current = true;
    setBusySaveTargets(true);
    try {
      await onSaveAllocationTargets(payload);
      if (!mountedRef.current) return;
      pendingFocusPanelRef.current = 'targets';
      setShowTargetsEditor(false);
      setStatusMessage(`Saved ${payload.length} allocation target${payload.length === 1 ? '' : 's'}.`);
    } catch (err) {
      if (mountedRef.current) {
        setTargetEditorError(errMsg(err));
      }
    } finally {
      busySaveTargetsRef.current = false;
      if (mountedRef.current) setBusySaveTargets(false);
    }
  };

  const handleReclassify = async () => {
    if (
      !canEdit ||
      !onReclassifyHoldings ||
      busyReclassifyRef.current ||
      busySaveTargetsRef.current ||
      busyTickersRef.current.size > 0 ||
      busyManagerCountRef.current > 0
    ) {
      return;
    }
    busyReclassifyRef.current = true;
    setBusyReclassify(true);
    setActionError(null);
    setStatusMessage(null);
    try {
      const res = await onReclassifyHoldings();
      if (!mountedRef.current) return;
      setStatusMessage(
        `Auto-categorized holdings: ${res.updated_count} updated, ${res.unchanged_count} unchanged, ${res.locked_count} sync-locked.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not auto-categorize holdings: ${errMsg(err)}`);
      }
    } finally {
      busyReclassifyRef.current = false;
      if (mountedRef.current) setBusyReclassify(false);
    }
  };

  const handleSelectHoldingCategory = async (ticker: string, category: string) => {
    if (!canEdit || !onSetTickerCategory) return;
    const key = ticker.trim().toUpperCase();
    if (
      !key ||
      busyTickersRef.current.has(key) ||
      busyReclassifyRef.current ||
      busySaveTargetsRef.current ||
      busyManagerCountRef.current > 0
    ) {
      return;
    }
    busyTickersRef.current.add(key);
    setBusyTickers((prev) => ({ ...prev, [key]: true }));
    setActionError(null);
    setStatusMessage(null);
    try {
      const res = await onSetTickerCategory({ ticker, category });
      if (!mountedRef.current) return;
      const finalCat = res.category || category;
      setStatusMessage(
        `Set ${res.normalized_ticker || ticker} → ${finalCat} across ${res.holdings_updated} holding${res.holdings_updated === 1 ? '' : 's'} (sync-locked).`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setActionError(
          `Could not update category for '${ticker}': ${errMsg(err)}`,
        );
      }
      throw err;
    } finally {
      busyTickersRef.current.delete(key);
      if (mountedRef.current) {
        setBusyTickers((prev) => {
          if (!prev[key]) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    }
  };

  const handleResetHoldingCategory = async (ticker: string) => {
    if (!canEdit || !onSetTickerCategory) return;
    const key = ticker.trim().toUpperCase();
    if (
      !key ||
      busyTickersRef.current.has(key) ||
      busyReclassifyRef.current ||
      busySaveTargetsRef.current ||
      busyManagerCountRef.current > 0
    ) {
      return;
    }
    busyTickersRef.current.add(key);
    setBusyTickers((prev) => ({ ...prev, [key]: true }));
    setActionError(null);
    setStatusMessage(null);
    try {
      const res = await onSetTickerCategory({ ticker, reset_to_auto: true });
      if (!mountedRef.current) return;
      const autoLabel = res.new_category ? ` → ${res.new_category}` : '';
      setStatusMessage(`Reset ${res.normalized_ticker || ticker} to automatic classification${autoLabel}.`);
    } catch (err) {
      if (mountedRef.current) {
        setActionError(
          `Could not reset category for '${ticker}': ${errMsg(err)}`,
        );
      }
      throw err;
    } finally {
      busyTickersRef.current.delete(key);
      if (mountedRef.current) {
        setBusyTickers((prev) => {
          if (!prev[key]) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    }
  };

  const toggleCategoryRow = (category: string) => {
    setExpandedCategories((prev) => {
      const next = new Set(prev);
      if (next.has(category)) {
        next.delete(category);
      } else {
        next.add(category);
      }
      return next;
    });
  };

  const categoryDatalistId = `${idPrefix}-cat-datalist`;
  const targetsEditorId = `${idPrefix}-targets-editor`;
  const categoryManagerId = `${idPrefix}-cat-manager`;
  const parentMutationBusy = busyReclassify || busySaveTargets || Object.keys(busyTickers).length > 0;
  const anyMutationBusy = parentMutationBusy || busyManager;
  const targetsTotalBalanced = !hasInvalidTargetNumber && Math.abs(targetTotalPct - 100) <= 0.05;

  const closeTargetsEditor = () => {
    if (busySaveTargetsRef.current) return;
    pendingFocusPanelRef.current = 'targets';
    setShowTargetsEditor(false);
  };

  const closeCategoryManager = () => {
    if (busyManagerCountRef.current > 0) return;
    pendingFocusPanelRef.current = 'categories';
    setShowCategoryManager(false);
  };

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header fp-wrap">
          <h3 className="fp-card-title">Rebalancing Simulator (Strictly Read-Only Checklist)</h3>
          <div className="fp-controls fp-wrap">
            <button
              ref={editTargetsBtnRef}
              type="button"
              className={`fp-btn fp-btn--xs ${showTargetsEditor ? 'fp-btn--primary' : ''}`}
              aria-expanded={showTargetsEditor}
              aria-controls={showTargetsEditor ? targetsEditorId : undefined}
              disabled={!canEdit || !onSaveAllocationTargets || busySaveTargets}
              title={!canEdit ? 'Target editing unavailable: host server tools disabled.' : undefined}
              onClick={handleToggleTargetsEditor}
            >
              <Sliders size={11} aria-hidden="true" /> Edit Targets
            </button>
            <button
              ref={manageCategoriesBtnRef}
              type="button"
              className={`fp-btn fp-btn--xs ${showCategoryManager ? 'fp-btn--primary' : ''}`}
              aria-expanded={showCategoryManager}
              aria-controls={showCategoryManager ? categoryManagerId : undefined}
              disabled={showCategoryManager && busyManager}
              onClick={() => {
                if (showCategoryManager && busyManagerCountRef.current > 0) return;
                setShowCategoryManager((prev) => !prev);
              }}
            >
              <Tags size={11} aria-hidden="true" /> Manage Categories
              {tickerCategories.length > 0 ? ` (${tickerCategories.length})` : ''}
            </button>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={!canEdit || anyMutationBusy || !onReclassifyHoldings}
              title={
                !canEdit
                  ? 'Auto-categorize unavailable: host server tools disabled.'
                  : 'Re-run automatic taxonomy classification on unlocked holdings'
              }
              onClick={() => void handleReclassify()}
            >
              <Sparkles size={11} aria-hidden="true" />{' '}
              {busyReclassify ? 'Auto-Categorizing…' : 'Auto-Categorize'}
            </button>
            <span className="fp-badge fp-badge--readonly">
              <ShieldCheck size={12} aria-hidden="true" /> No Orders Placed
            </span>
          </div>
        </div>
        <div className="fp-form-row">
          <label htmlFor="fp-rebal-contribution">
            Cash Contribution / Withdrawal (USD):{' '}
            <input
              id="fp-rebal-contribution"
              type="number"
              className="fp-input"
              style={{ width: 115 }}
              value={contribution}
              onChange={(e) => setContribution(e.target.value)}
            />
          </label>
          <label htmlFor="fp-rebal-mode">
            Mode:{' '}
            <select
              id="fp-rebal-mode"
              className="fp-select"
              value={mode}
              onChange={(e) => setMode(e.target.value as RebalancingPlan['mode'])}
            >
              <option value="cash_only">Cash-Only (Zero Tax Drag)</option>
              <option value="tax_advantaged_first">Tax-Advantaged First (IRA / Roth / Pension)</option>
              <option value="full_tax_aware">Full Tax-Aware Rebalance</option>
            </select>
          </label>
          <button type="button" className="fp-btn fp-btn--primary" onClick={handleRecalc} disabled={busy}>
            {busy ? 'Calculating...' : 'Recalculate Plan'}
          </button>
          {bridge.canMessage && (
            <button
              type="button"
              className="fp-btn"
              onClick={() => void handleDiscuss()}
              disabled={busyChat}
              aria-busy={busyChat}
            >
              <MessageSquare size={13} aria-hidden="true" /> {busyChat ? 'Opening Chat...' : 'Discuss Plan in Chat'}
            </button>
          )}
        </div>

        <FeedbackBanner
          message={chatError}
          variant="danger"
          dismissLabel="Dismiss chat error"
          onDismiss={clearChatError}
        />

        {statusMessage && (
          <div role="status" className="fp-alert fp-alert--row">
            <span>{statusMessage}</span>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Dismiss allocation status"
              onClick={() => setStatusMessage(null)}
            >
              Dismiss
            </button>
          </div>
        )}

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger fp-alert--row">
            <span>{actionError}</span>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Dismiss allocation error"
              onClick={() => setActionError(null)}
            >
              Dismiss
            </button>
          </div>
        )}
      </div>

      {showClassificationHint && (
        <div role="status" className="fp-alert fp-alert--warn fp-alert--row" data-testid="allocation-category-hint">
          <span className="fp-alert-body">
            <AlertTriangle size={14} aria-hidden="true" className="fp-alert-icon" />
            <span>
              {uncategorizedCount > 0 ? (
                <>
                  <strong>{uncategorizedCount}</strong> holding{uncategorizedCount === 1 ? '' : 's'}{' '}
                  {uncategorizedCount === 1 ? 'is' : 'are'} currently uncategorized. Run Auto-Categorize or set
                  sync-safe ticker overrides to get accurate allocation drift.
                </>
              ) : (
                <>
                  100% of your {singleCategoryHoldingsCount}-ticker portfolio is currently grouped under{' '}
                  <strong>{heldCategories[0].category}</strong>. Run Auto-Categorize or import your Setup tab
                  mappings to break out your actual asset categories.
                </>
              )}
            </span>
          </span>
          <div className="fp-controls fp-wrap">
            {canEdit && onReclassifyHoldings && (
              <button
                type="button"
                className="fp-btn fp-btn--primary fp-btn--xs"
                disabled={anyMutationBusy}
                onClick={() => void handleReclassify()}
              >
                <Sparkles size={11} aria-hidden="true" />{' '}
                {busyReclassify ? 'Auto-Categorizing…' : 'Auto-Categorize'}
              </button>
            )}
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              onClick={() => setShowCategoryManager(true)}
            >
              <Tags size={11} aria-hidden="true" /> Manage Categories
            </button>
            {uncategorizedCount === 0 && singleCategoryKey && (
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                aria-label="Dismiss single-category hint"
                onClick={() => setDismissedSingleCatKey(singleCategoryKey)}
              >
                Dismiss
              </button>
            )}
          </div>
        </div>
      )}

      {showCategoryManager && (
        <TickerCategoryManager
          id={categoryManagerId}
          tickerCategories={tickerCategories}
          availableCategories={mergedCategories}
          canEdit={canEdit}
          externalBusy={parentMutationBusy}
          onSetTickerCategory={
            onSetTickerCategory ? (req) => runManagerMutation(() => onSetTickerCategory(req)) : undefined
          }
          onImportTickerCategories={
            onImportTickerCategories ? (req) => runManagerMutation(() => onImportTickerCategories(req)) : undefined
          }
          onReclassifyHoldings={
            onReclassifyHoldings ? () => runManagerMutation(() => onReclassifyHoldings()) : undefined
          }
          onClose={closeCategoryManager}
        />
      )}

      {showTargetsEditor && canEdit && (
        <section id={targetsEditorId} className="fp-card fp-target-editor" aria-label="Edit Target Allocations">
          <div className="fp-card-header fp-wrap">
            <div className="fp-controls fp-wrap">
              <h3 className="fp-card-title fp-cat-manager-title">
                <Sliders size={13} aria-hidden="true" /> Edit Target Allocations
              </h3>
              <span
                className={`fp-badge ${targetsTotalBalanced ? 'fp-badge--ok' : 'fp-badge--warn'}`}
                data-testid="target-total-badge"
              >
                Total: {Number.isFinite(targetTotalPct) ? `${targetTotalPct.toFixed(1)}%` : 'Invalid'}
                {targetsTotalBalanced ? '' : hasInvalidTargetNumber ? ' (check values)' : ' (target 100%)'}
              </span>
              {!targetsTotalBalanced && (
                <button
                  type="button"
                  className="fp-btn fp-btn--xs"
                  disabled={
                    busySaveTargets ||
                    hasNegativeTarget ||
                    !Number.isFinite(positiveTargetSum) ||
                    positiveTargetSum <= 0
                  }
                  onClick={handleNormalizeTargets}
                >
                  <Scale size={11} aria-hidden="true" /> Normalize to 100%
                </button>
              )}
            </div>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Close target allocation editor"
              disabled={busySaveTargets}
              onClick={closeTargetsEditor}
            >
              <X size={11} aria-hidden="true" /> Close
            </button>
          </div>

          {targetEditorError && (
            <div role="alert" className="fp-alert fp-alert--danger">
              {targetEditorError}
            </div>
          )}

          <datalist id={categoryDatalistId}>
            {mergedCategories.map((cat) => (
              <option key={cat} value={cat} />
            ))}
          </datalist>

          <form noValidate onSubmit={(e) => void handleSaveTargets(e)} aria-label="Target allocations form">
            <div className="fp-target-grid">
              <div className="fp-target-grid-head" aria-hidden="true">
                <span>Category</span>
                <span>Target %</span>
                <span>Abs Drift %</span>
                <span>Preferred Ticker</span>
                <span className="fp-sr-only">Remove</span>
              </div>

              {targetRows.map((row, idx) => {
                const catInputId = `${idPrefix}-${row.rowId}-cat`;
                const pctInputId = `${idPrefix}-${row.rowId}-pct`;
                const driftInputId = `${idPrefix}-${row.rowId}-drift`;
                const tickerInputId = `${idPrefix}-${row.rowId}-ticker`;
                return (
                  <div key={row.rowId} className="fp-target-grid-row">
                    <div className="fp-target-field fp-target-field--cat">
                      <label htmlFor={catInputId} className="fp-target-mobile-label" aria-hidden="true">
                        Category
                      </label>
                      <input
                        id={catInputId}
                        type="text"
                        list={categoryDatalistId}
                        aria-label={`Target category row ${idx + 1}`}
                        className="fp-input"
                        placeholder="e.g. S&P 500"
                        maxLength={80}
                        disabled={busySaveTargets}
                        value={row.category}
                        onChange={(e) => handleUpdateTargetRow(row.rowId, 'category', e.target.value)}
                      />
                    </div>
                    <div className="fp-target-field">
                      <label htmlFor={pctInputId} className="fp-target-mobile-label" aria-hidden="true">
                        Target %
                      </label>
                      <input
                        id={pctInputId}
                        type="number"
                        step="0.1"
                        min="0"
                        max="100"
                        aria-label={`Target percent row ${idx + 1}`}
                        className="fp-input"
                        disabled={busySaveTargets}
                        value={row.targetPct}
                        onChange={(e) => handleUpdateTargetRow(row.rowId, 'targetPct', e.target.value)}
                      />
                    </div>
                    <div className="fp-target-field">
                      <label htmlFor={driftInputId} className="fp-target-mobile-label" aria-hidden="true">
                        Abs Drift %
                      </label>
                      <input
                        id={driftInputId}
                        type="number"
                        step="0.5"
                        min="0"
                        max="50"
                        aria-label={`Abs drift band row ${idx + 1}`}
                        className="fp-input"
                        disabled={busySaveTargets}
                        value={row.driftBandAbsPct}
                        onChange={(e) => handleUpdateTargetRow(row.rowId, 'driftBandAbsPct', e.target.value)}
                      />
                    </div>
                    <div className="fp-target-field">
                      <label htmlFor={tickerInputId} className="fp-target-mobile-label" aria-hidden="true">
                        Preferred Ticker
                      </label>
                      <input
                        id={tickerInputId}
                        type="text"
                        aria-label={`Preferred ticker row ${idx + 1}`}
                        className="fp-input fp-input--mono"
                        placeholder="e.g. VOO"
                        maxLength={MAX_PREFERRED_TICKER_LEN}
                        disabled={busySaveTargets}
                        value={row.preferredTicker}
                        onChange={(e) => handleUpdateTargetRow(row.rowId, 'preferredTicker', e.target.value)}
                      />
                    </div>
                    <button
                      type="button"
                      className="fp-btn fp-btn--xs fp-btn--danger fp-target-remove-btn"
                      aria-label={`Remove target row ${idx + 1}`}
                      disabled={busySaveTargets}
                      onClick={() => handleRemoveTargetRow(row.rowId)}
                    >
                      <Trash2 size={11} aria-hidden="true" />
                    </button>
                  </div>
                );
              })}
            </div>

            {quickAddHeldCategories.length > 0 && (
              <div className="fp-target-quick-add">
                <span className="fp-kpi-sub">Quick-add held categories (currently untargeted):</span>
                <div className="fp-controls fp-wrap">
                  {quickAddHeldCategories.map((cat) => (
                    <button
                      key={cat.category}
                      type="button"
                      className="fp-btn fp-btn--xs"
                      disabled={busySaveTargets}
                      onClick={() => {
                        const candidate = (cat.preferred_ticker || cat.holdings?.[0]?.ticker || '').trim();
                        const safePreferred =
                          candidate.length <= MAX_PREFERRED_TICKER_LEN && !CONTROL_CHAR_RE.test(candidate)
                            ? candidate
                            : '';
                        handleAddTargetRow(cat.category, safePreferred);
                      }}
                    >
                      <Plus size={10} aria-hidden="true" /> {cat.category} ({cat.current_pct.toFixed(1)}%)
                    </button>
                  ))}
                </div>
              </div>
            )}

            <div className="fp-target-editor-footer">
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                disabled={busySaveTargets}
                onClick={() => handleAddTargetRow()}
              >
                <Plus size={11} aria-hidden="true" /> Add Target
              </button>

              <div className="fp-controls fp-wrap">
                <button
                  type="button"
                  className="fp-btn"
                  disabled={busySaveTargets}
                  onClick={closeTargetsEditor}
                >
                  Cancel
                </button>
                <button type="submit" className="fp-btn fp-btn--primary" disabled={anyMutationBusy}>
                  {busySaveTargets ? 'Saving…' : 'Save Targets'}
                </button>
              </div>
            </div>
          </form>
        </section>
      )}

      {(rebalancing.drift_alerts.length > 0 ||
        rebalancing.concentration_alerts.length > 0 ||
        rebalancing.residual_drift_notes.length > 0) && (
        <div className="fp-alert fp-alert--warn">
          {rebalancing.drift_alerts.length > 0 && (
            <div>
              <strong>
                <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Allocation Drift
                Alerts:
              </strong>{' '}
              {rebalancing.drift_alerts.join(' • ')}
            </div>
          )}
          {rebalancing.concentration_alerts.map((ca) => (
            <div key={ca.ticker}>
              <strong>Concentration Alert ({ca.ticker}):</strong> {ca.note}
            </div>
          ))}
          {rebalancing.residual_drift_notes.map((note, idx) => (
            <div key={idx}>
              <strong>Residual Drift Note:</strong> {note}
            </div>
          ))}
        </div>
      )}

      <div className="fp-card">
        <h3 className="fp-card-title">Current vs. Target Allocation (%)</h3>
        <div style={{ width: '100%', height: isDenseChart ? 280 : 220 }} data-dense-chart={isDenseChart ? 'true' : 'false'}>
          <ResponsiveContainer>
            <BarChart
              data={chartData}
              margin={isDenseChart ? { top: 8, right: 12, left: 0, bottom: 20 } : undefined}
            >
              <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
              {isDenseChart ? (
                <XAxis
                  dataKey="name"
                  tick={{ fontSize: 10 }}
                  tickFormatter={truncateDenseAxisLabel}
                  angle={-30}
                  textAnchor="end"
                  height={68}
                  interval={0}
                />
              ) : (
                <XAxis dataKey="name" tick={{ fontSize: 10 }} />
              )}
              <YAxis tick={{ fontSize: 10 }} unit="%" />
              <Tooltip formatter={formatAllocationTooltipValue} itemSorter={keepSeriesOrder} />
              <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
              <Bar dataKey="Current" fill="#0d9488" radius={[4, 4, 0, 0]} />
              <Bar dataKey="Target" fill="#94a3b8" radius={[4, 4, 0, 0]} />
            </BarChart>
          </ResponsiveContainer>
        </div>
      </div>

      <div className="fp-card">
        <div className="fp-card-header fp-wrap">
          <h3 className="fp-card-title">Read-Only Rebalancing Action Checklist</h3>
          <span className="fp-kpi-sub">
            Total Investable: {formatMoney(rebalancing.total_value_usd, currency, fx)} → Post-Trade:{' '}
            {formatMoney(rebalancing.post_trade_total_usd, currency, fx)}
          </span>
        </div>
        <div className="fp-table-wrap">
          <table className="fp-table" aria-label="Rebalancing Action Checklist">
            <thead>
              <tr>
                <th>Category</th>
                <th className="num">Current</th>
                <th className="num">Curr %</th>
                <th className="num">Target %</th>
                <th className="num">Drift</th>
                <th>Action</th>
                <th className="num">Amount</th>
                <th>Ticker</th>
                <th className="num">Est. Shares</th>
                <th>Tax / Execution Note</th>
              </tr>
            </thead>
            <tbody>
              {rebalancing.categories.map((cat, idx) => {
                const holdings = cat.holdings ?? [];
                const holdingsCount = cat.holdings_count ?? holdings.length;
                const isExpandable = holdings.length > 0;
                const isExpanded = isExpandable && expandedCategories.has(cat.category);
                const subRowId = `${idPrefix}-cat-holdings-${idx}`;

                return (
                  <React.Fragment key={cat.category}>
                    <tr>
                      <td>
                        {isExpandable ? (
                          <button
                            type="button"
                            className="fp-alloc-cat-toggle"
                            aria-expanded={isExpanded}
                            aria-controls={isExpanded ? subRowId : undefined}
                            onClick={() => toggleCategoryRow(cat.category)}
                          >
                            {isExpanded ? (
                              <ChevronDown size={13} aria-hidden="true" />
                            ) : (
                              <ChevronRight size={13} aria-hidden="true" />
                            )}
                            <strong>{cat.category}</strong>
                            <span className="fp-badge fp-alloc-count-pill">({holdingsCount})</span>
                          </button>
                        ) : (
                          <span className="fp-alloc-cat-static">
                            <strong>{cat.category}</strong>
                            {holdingsCount > 0 && (
                              <span className="fp-badge fp-alloc-count-pill">({holdingsCount})</span>
                            )}
                          </span>
                        )}
                      </td>
                      <td className="num">{formatMoney(cat.current_value_usd, currency, fx)}</td>
                      <td className="num">{cat.current_pct.toFixed(1)}%</td>
                      <td className="num">
                        {cat.has_target === false ? (
                          <span className="fp-muted">Unset</span>
                        ) : (
                          `${cat.target_pct.toFixed(1)}%`
                        )}
                      </td>
                      <td className="num">
                        {cat.has_target === false ? (
                          <span className="fp-muted">—</span>
                        ) : (
                          <span className={cat.drift_breached ? 'fp-badge fp-badge--warn' : ''}>
                            {cat.drift_abs_pct >= 0 ? '+' : ''}
                            {cat.drift_abs_pct.toFixed(1)}%
                          </span>
                        )}
                      </td>
                      <td>
                        <span
                          className={`fp-badge ${
                            cat.action === 'Buy'
                              ? 'fp-badge--ok'
                              : cat.action === 'Sell'
                                ? 'fp-badge--danger'
                                : ''
                          }`}
                        >
                          {cat.action}
                        </span>
                      </td>
                      <td className="num">{formatMoney(cat.trade_amount_usd, currency, fx)}</td>
                      <td>{cat.preferred_ticker || '—'}</td>
                      <td className="num">
                        {cat.estimated_shares !== null ? cat.estimated_shares.toFixed(2) : '—'}
                      </td>
                      <td className="fp-muted">
                        {cat.tax_note ||
                          (cat.has_target === false
                            ? 'No target configured'
                            : cat.drift_breached
                              ? 'Drift outside band (no trade)'
                              : 'Within band')}
                      </td>
                    </tr>

                    {isExpanded && (
                      <tr id={subRowId} className="fp-alloc-subrow">
                        <td colSpan={10}>
                          <div className="fp-alloc-subtable-wrap">
                            <table
                              className="fp-table fp-table--compact"
                              aria-label={`Holdings in ${cat.category}`}
                            >
                              <thead>
                                <tr>
                                  <th scope="col">Ticker</th>
                                  <th scope="col">Security</th>
                                  <th scope="col" className="num">
                                    Value ({currency})
                                  </th>
                                  <th scope="col" className="num">
                                    % Port
                                  </th>
                                  <th scope="col">Category</th>
                                </tr>
                              </thead>
                              <tbody>
                                {holdings.map((h) => (
                                  <tr key={`${cat.category}-${h.normalized_ticker}-${h.ticker}`}>
                                    <td>
                                      <strong>{h.ticker}</strong>
                                      {h.account_count > 1 && (
                                        <span className="fp-kpi-sub"> ({h.account_count} accts)</span>
                                      )}
                                    </td>
                                    <td className="fp-cell-wrap">{h.name}</td>
                                    <td className="num">{formatMoney(h.value_usd, currency, fx)}</td>
                                    <td className="num">{h.weight_pct.toFixed(1)}%</td>
                                    <td>
                                      <InlineHoldingCategoryCell
                                        ticker={h.ticker}
                                        normalizedTicker={h.normalized_ticker}
                                        category={cat.category}
                                        categoryLocked={Boolean(h.category_locked)}
                                        availableCategories={mergedCategories}
                                        canEdit={canEdit}
                                        busy={
                                          busyReclassify ||
                                          busySaveTargets ||
                                          busyManager ||
                                          Boolean(
                                            busyTickers[(h.normalized_ticker || h.ticker).trim().toUpperCase()],
                                          )
                                        }
                                        suppressServerErrorAlert={true}
                                        onSelectCategory={
                                          onSetTickerCategory ? handleSelectHoldingCategory : undefined
                                        }
                                        onResetToAuto={
                                          onSetTickerCategory ? handleResetHoldingCategory : undefined
                                        }
                                      />
                                    </td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
};
