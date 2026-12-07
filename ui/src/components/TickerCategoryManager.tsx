import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  ClipboardPaste,
  Lock,
  Plus,
  RotateCcw,
  Search,
  Sparkles,
  Tags,
  X,
} from 'lucide-react';
import {
  ImportTickerCategoriesRequest,
  ImportTickerCategoriesResult,
  ReclassifyHoldingsResult,
  STANDARD_INVESTMENT_CATEGORIES,
  SetTickerCategoryRequest,
  SetTickerCategoryResult,
  TickerCategoryMapping,
} from '../types';
import { CONTROL_CHAR_RE } from '../lib/format';

export const CUSTOM_CATEGORY_SENTINEL = '__custom__';
const RESERVED_CATEGORIES = new Set(['__custom__', '__auto__', 'uncategorized']);
const MAX_CATEGORY_LENGTH = 80;
const MAX_TICKER_LENGTH = 64;
const MAX_PASTE_BYTES = 256 * 1024;

export function validateInvestmentCategoryInput(raw: string): string | null {
  if (CONTROL_CHAR_RE.test(raw)) {
    return 'Category cannot contain control characters.';
  }
  const collapsed = raw.trim().replace(/\s+/g, ' ');
  if (!collapsed) return 'Category cannot be blank.';
  if (collapsed.length > MAX_CATEGORY_LENGTH) {
    return `Category must be ${MAX_CATEGORY_LENGTH} characters or fewer.`;
  }
  if (RESERVED_CATEGORIES.has(collapsed.toLowerCase())) {
    return `"${collapsed}" is a reserved label; enter a valid investment category.`;
  }
  return null;
}

export function mergeInvestmentCategories(
  ...lists: Array<readonly (string | null | undefined)[] | undefined>
): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  const push = (raw: string | null | undefined) => {
    const clean = (raw || '').trim().replace(/\s+/g, ' ');
    if (!clean) return;
    const key = clean.toLowerCase();
    if (RESERVED_CATEGORIES.has(key)) return;
    if (!seen.has(key)) {
      seen.add(key);
      out.push(clean);
    }
  };
  for (const list of lists) {
    if (!list) continue;
    for (const item of list) push(item);
  }
  for (const std of STANDARD_INVESTMENT_CATEGORIES) {
    push(std);
  }
  return out;
}

export function formatCategorySource(source: string): string {
  const lower = (source || '').trim().toLowerCase();
  if (lower === 'user' || lower === 'manual') return 'Manual';
  if (lower === 'sheets_setup') return 'Sheet Setup';
  if (lower === 'csv_import') return 'CSV Import';
  if (!lower) return 'Manual';
  return lower
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

export interface InlineHoldingCategoryCellProps {
  ticker: string;
  normalizedTicker?: string;
  category: string;
  categoryLocked?: boolean;
  availableCategories: readonly string[];
  canEdit: boolean;
  busy?: boolean;
  suppressServerErrorAlert?: boolean;
  onSelectCategory?: (ticker: string, category: string) => Promise<void>;
  onResetToAuto?: (ticker: string) => Promise<void>;
}

export const InlineHoldingCategoryCell: React.FC<InlineHoldingCategoryCellProps> = ({
  ticker,
  normalizedTicker,
  category,
  categoryLocked = false,
  availableCategories,
  canEdit,
  busy = false,
  suppressServerErrorAlert = false,
  onSelectCategory,
  onResetToAuto,
}) => {
  const [customMode, setCustomMode] = useState(false);
  const [customValue, setCustomValue] = useState('');
  const [inlineError, setInlineError] = useState<string | null>(null);
  const [localBusy, setLocalBusy] = useState(false);

  const mountedRef = useRef(true);
  const submittingRef = useRef(false);
  const selectRef = useRef<HTMLSelectElement | null>(null);
  const pendingFocusSelectRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!canEdit && customMode) {
      setCustomMode(false);
      setCustomValue('');
      setInlineError(null);
    }
  }, [canEdit, customMode]);

  const isBusy = busy || localBusy;
  const effectiveTicker = (normalizedTicker || ticker).trim();
  const currentCategory = (category || 'Uncategorized').trim() || 'Uncategorized';

  useEffect(() => {
    if (!pendingFocusSelectRef.current || customMode || isBusy) return;
    pendingFocusSelectRef.current = false;
    selectRef.current?.focus();
  }, [customMode, isBusy, currentCategory]);

  const options = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    const push = (val: string) => {
      const clean = val.trim();
      if (!clean || clean.toLowerCase() === CUSTOM_CATEGORY_SENTINEL) return;
      const key = clean.toLowerCase();
      if (!seen.has(key)) {
        seen.add(key);
        out.push(clean);
      }
    };
    push(currentCategory);
    for (const c of availableCategories) {
      push(c);
    }
    return out;
  }, [currentCategory, availableCategories]);

  if (!canEdit || !onSelectCategory) {
    return (
      <span
        className="fp-badge"
        title={categoryLocked ? 'Sync-locked ticker override' : undefined}
      >
        {categoryLocked && <Lock size={10} aria-hidden="true" />}
        {currentCategory}
      </span>
    );
  }

  const commitCategory = async (nextCategory: string) => {
    if (submittingRef.current || isBusy) return;
    const validationErr = validateInvestmentCategoryInput(nextCategory);
    if (validationErr) {
      setInlineError(validationErr);
      return;
    }
    const clean = nextCategory.trim().replace(/\s+/g, ' ');
    setInlineError(null);
    submittingRef.current = true;
    setLocalBusy(true);
    try {
      await onSelectCategory(effectiveTicker, clean);
      if (mountedRef.current) {
        if (customMode) {
          pendingFocusSelectRef.current = true;
          setCustomMode(false);
          setCustomValue('');
        }
      }
    } catch (err) {
      if (mountedRef.current && !suppressServerErrorAlert) {
        setInlineError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setLocalBusy(false);
      }
    }
  };

  const handleReset = async () => {
    if (!onResetToAuto || submittingRef.current || isBusy) return;
    setInlineError(null);
    submittingRef.current = true;
    setLocalBusy(true);
    try {
      await onResetToAuto(effectiveTicker);
    } catch (err) {
      if (mountedRef.current && !suppressServerErrorAlert) {
        setInlineError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setLocalBusy(false);
      }
    }
  };

  const exitCustomMode = () => {
    if (isBusy) return;
    pendingFocusSelectRef.current = true;
    setCustomMode(false);
    setCustomValue('');
    setInlineError(null);
  };

  return (
    <div className="fp-inline-cat-cell">
      <div className="fp-inline-cat-wrap">
        {customMode ? (
          <>
            <input
              type="text"
              autoFocus
              aria-label={`Custom category for ${ticker}`}
              className="fp-input fp-input--compact"
              placeholder="New category…"
              maxLength={MAX_CATEGORY_LENGTH}
              disabled={isBusy}
              value={customValue}
              onChange={(e) => {
                setCustomValue(e.target.value);
                if (inlineError) setInlineError(null);
              }}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  void commitCategory(customValue);
                } else if (e.key === 'Escape') {
                  e.preventDefault();
                  e.stopPropagation();
                  exitCustomMode();
                }
              }}
            />
            <button
              type="button"
              className="fp-btn fp-btn--primary fp-btn--xs"
              aria-label={`Save custom category for ${ticker}`}
              disabled={isBusy || !customValue.trim()}
              onClick={() => void commitCategory(customValue)}
            >
              <Check size={10} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label={`Cancel custom category for ${ticker}`}
              disabled={isBusy}
              onClick={exitCustomMode}
            >
              <X size={10} aria-hidden="true" />
            </button>
          </>
        ) : (
          <select
            ref={selectRef}
            aria-label={`Category for ${ticker}`}
            className="fp-select fp-select--compact"
            disabled={isBusy}
            value={currentCategory}
            onChange={(e) => {
              const val = e.target.value;
              setInlineError(null);
              if (val === CUSTOM_CATEGORY_SENTINEL) {
                setCustomMode(true);
                setCustomValue('');
                return;
              }
              if (val && val !== currentCategory) {
                void commitCategory(val);
              }
            }}
          >
            {options.map((cat) => (
              <option key={cat} value={cat}>
                {cat}
              </option>
            ))}
            <option value={CUSTOM_CATEGORY_SENTINEL}>+ Custom category…</option>
          </select>
        )}

        {categoryLocked && !customMode && (
          <>
            <span
              role="img"
              className="fp-cat-lock-indicator"
              title="Sync-locked ticker override"
              aria-label={`Category sync-locked for ${ticker}`}
            >
              <Lock size={10} aria-hidden="true" />
            </span>
            {onResetToAuto && (
              <button
                type="button"
                className="fp-btn fp-btn--xs"
                disabled={isBusy}
                aria-label={`Reset ${ticker} category to auto`}
                title="Reset to automatic classification"
                onClick={() => void handleReset()}
              >
                <RotateCcw size={10} aria-hidden="true" />
              </button>
            )}
          </>
        )}
      </div>
      {inlineError && (
        <div role="alert" className="fp-error-inline">
          {inlineError}
        </div>
      )}
    </div>
  );
};

export interface TickerCategoryManagerProps {
  id?: string;
  tickerCategories: TickerCategoryMapping[];
  availableCategories: readonly string[];
  canEdit: boolean;
  externalBusy?: boolean;
  onSetTickerCategory?: (req: SetTickerCategoryRequest) => Promise<SetTickerCategoryResult>;
  onImportTickerCategories?: (req: ImportTickerCategoriesRequest) => Promise<ImportTickerCategoriesResult>;
  onReclassifyHoldings?: () => Promise<ReclassifyHoldingsResult>;
  onClose?: () => void;
}

export const TickerCategoryManager: React.FC<TickerCategoryManagerProps> = ({
  id,
  tickerCategories,
  availableCategories,
  canEdit,
  externalBusy = false,
  onSetTickerCategory,
  onImportTickerCategories,
  onReclassifyHoldings,
  onClose,
}) => {
  const idPrefix = useId();
  const [tickerInput, setTickerInput] = useState('');
  const [selectedCategory, setSelectedCategory] = useState<string>(
    availableCategories[0] || STANDARD_INVESTMENT_CATEGORIES[0],
  );
  const [customCategory, setCustomCategory] = useState('');
  const [busySave, setBusySave] = useState(false);

  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteText, setPasteText] = useState('');
  const [autoReclassifyAfterImport, setAutoReclassifyAfterImport] = useState(false);
  const [busyImport, setBusyImport] = useState(false);
  const [importWarnings, setImportWarnings] = useState<string[]>([]);

  const [busyReclassify, setBusyReclassify] = useState(false);
  const [busyResetTicker, setBusyResetTicker] = useState<string | null>(null);
  const [searchQuery, setSearchQuery] = useState('');
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const mountedRef = useRef(true);
  const anyBusyRef = useRef(false);
  const categorySelectRef = useRef<HTMLSelectElement | null>(null);
  const pendingFocusCategorySelectRef = useRef(false);

  const internalBusy = busySave || busyImport || busyReclassify || busyResetTicker !== null;
  const anyBusy = externalBusy || internalBusy;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!pendingFocusCategorySelectRef.current || selectedCategory === CUSTOM_CATEGORY_SENTINEL || anyBusy) {
      return;
    }
    pendingFocusCategorySelectRef.current = false;
    categorySelectRef.current?.focus();
  }, [selectedCategory, anyBusy]);

  const mergedCategories = useMemo(
    () =>
      mergeInvestmentCategories(
        availableCategories,
        tickerCategories.map((m) => m.category),
      ),
    [availableCategories, tickerCategories],
  );

  useEffect(() => {
    if (
      selectedCategory !== CUSTOM_CATEGORY_SENTINEL &&
      mergedCategories.length > 0 &&
      !mergedCategories.includes(selectedCategory)
    ) {
      setSelectedCategory(mergedCategories[0]);
    }
  }, [mergedCategories, selectedCategory]);

  const filteredMappings = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return tickerCategories;
    return tickerCategories.filter(
      (item) =>
        item.normalized_ticker.toLowerCase().includes(q) ||
        item.category.toLowerCase().includes(q) ||
        formatCategorySource(item.source).toLowerCase().includes(q),
    );
  }, [tickerCategories, searchQuery]);

  const handleSaveOverride = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || !onSetTickerCategory || anyBusyRef.current || externalBusy) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setImportWarnings([]);

    if (CONTROL_CHAR_RE.test(tickerInput)) {
      setErrorMessage('Ticker symbol is invalid.');
      return;
    }
    const cleanTicker = tickerInput.trim();
    if (!cleanTicker) {
      setErrorMessage('Enter a ticker symbol (e.g. VOO, QQQ, BRK-B).');
      return;
    }
    if (cleanTicker.length > MAX_TICKER_LENGTH) {
      setErrorMessage('Ticker symbol is invalid.');
      return;
    }

    const rawCat = selectedCategory === CUSTOM_CATEGORY_SENTINEL ? customCategory : selectedCategory;
    if (CONTROL_CHAR_RE.test(rawCat)) {
      setErrorMessage('Category cannot contain control characters.');
      return;
    }
    const catErr = validateInvestmentCategoryInput(rawCat);
    if (catErr) {
      setErrorMessage(catErr);
      return;
    }
    const cleanCat = rawCat.trim().replace(/\s+/g, ' ');

    anyBusyRef.current = true;
    setBusySave(true);
    try {
      const res = await onSetTickerCategory({ ticker: cleanTicker, category: cleanCat });
      if (!mountedRef.current) return;
      setTickerInput('');
      if (selectedCategory === CUSTOM_CATEGORY_SENTINEL) {
        pendingFocusCategorySelectRef.current = true;
        setCustomCategory('');
        setSelectedCategory(res.category || cleanCat);
      }
      setStatusMessage(
        `Saved override ${res.normalized_ticker} → ${res.category || cleanCat} (${res.holdings_updated} holding${res.holdings_updated === 1 ? '' : 's'} updated).`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      anyBusyRef.current = false;
      if (mountedRef.current) setBusySave(false);
    }
  };

  const handleImportPaste = async () => {
    if (!canEdit || !onImportTickerCategories || anyBusyRef.current || externalBusy) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setImportWarnings([]);

    const trimmed = pasteText.trim();
    if (!trimmed) {
      setErrorMessage('Paste at least one row of ticker → category mappings before importing.');
      return;
    }
    if (new TextEncoder().encode(trimmed).length > MAX_PASTE_BYTES) {
      setErrorMessage('Pasted text exceeds the 256 KB import limit.');
      return;
    }

    anyBusyRef.current = true;
    setBusyImport(true);
    try {
      const res = await onImportTickerCategories({
        raw_text: trimmed,
        apply_auto_reclassify: autoReclassifyAfterImport,
      });
      if (!mountedRef.current) return;
      const parts = [
        `Imported ${res.imported_count} ticker mapping${res.imported_count === 1 ? '' : 's'}`,
        `${res.holdings_updated} holding${res.holdings_updated === 1 ? '' : 's'} updated`,
      ];
      if (res.skipped_rows > 0) {
        parts.push(`${res.skipped_rows} row${res.skipped_rows === 1 ? '' : 's'} skipped`);
      }
      if (res.reclassified_count > 0) {
        parts.push(`${res.reclassified_count} unlocked holding${res.reclassified_count === 1 ? '' : 's'} auto-categorized`);
      }
      setStatusMessage(`${parts.join(' • ')}.`);
      setImportWarnings(res.warnings || []);
      if (res.imported_count > 0) {
        setPasteText('');
      }
    } catch (err) {
      if (mountedRef.current) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      anyBusyRef.current = false;
      if (mountedRef.current) setBusyImport(false);
    }
  };

  const handleAutoCategorize = async () => {
    if (!canEdit || !onReclassifyHoldings || anyBusyRef.current || externalBusy) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setImportWarnings([]);

    anyBusyRef.current = true;
    setBusyReclassify(true);
    try {
      const res = await onReclassifyHoldings();
      if (!mountedRef.current) return;
      setStatusMessage(
        `Auto-categorized unlocked holdings: ${res.updated_count} updated, ${res.unchanged_count} unchanged, ${res.locked_count} sync-locked.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      anyBusyRef.current = false;
      if (mountedRef.current) setBusyReclassify(false);
    }
  };

  const handleResetMapping = async (normalizedTicker: string) => {
    if (!canEdit || !onSetTickerCategory || anyBusyRef.current || externalBusy) return;
    setErrorMessage(null);
    setStatusMessage(null);
    setImportWarnings([]);

    anyBusyRef.current = true;
    setBusyResetTicker(normalizedTicker);
    try {
      const res = await onSetTickerCategory({ ticker: normalizedTicker, reset_to_auto: true });
      if (!mountedRef.current) return;
      const autoLabel = res.new_category ? ` → ${res.new_category}` : '';
      setStatusMessage(
        `Reset ${res.normalized_ticker} to automatic classification${autoLabel} (${res.holdings_updated} holding${res.holdings_updated === 1 ? '' : 's'} updated).`,
      );
    } catch (err) {
      if (mountedRef.current) {
        setErrorMessage(err instanceof Error ? err.message : String(err));
      }
    } finally {
      anyBusyRef.current = false;
      if (mountedRef.current) setBusyResetTicker(null);
    }
  };

  const tickerFieldId = `${idPrefix}-ticker`;
  const catFieldId = `${idPrefix}-category`;
  const customCatFieldId = `${idPrefix}-custom-cat`;
  const pasteAreaId = `${idPrefix}-paste-area`;
  const pasteHintId = `${idPrefix}-paste-hint`;
  const pasteAutoId = `${idPrefix}-paste-auto`;
  const pasteBodyId = `${idPrefix}-paste-body`;
  const searchFieldId = `${idPrefix}-search`;

  return (
    <section id={id} className="fp-card fp-cat-manager" aria-label="Ticker Category Overrides">
      <div className="fp-card-header fp-wrap">
        <div className="fp-controls fp-wrap">
          <h3 className="fp-card-title fp-cat-manager-title">
            <Tags size={13} aria-hidden="true" /> Ticker Category Overrides
          </h3>
          <span className="fp-badge">
            <Lock size={10} aria-hidden="true" /> {tickerCategories.length} locked
          </span>
        </div>

        <div className="fp-controls fp-wrap">
          <button
            type="button"
            className="fp-btn fp-btn--xs"
            disabled={!canEdit || anyBusy || !onReclassifyHoldings}
            title={!canEdit ? 'Editing unavailable: host server tools disabled.' : undefined}
            onClick={() => void handleAutoCategorize()}
          >
            <Sparkles size={11} aria-hidden="true" />{' '}
            {busyReclassify ? 'Auto-Categorizing…' : 'Auto-Categorize Unlocked Holdings'}
          </button>
          {onClose && (
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Close ticker category manager"
              disabled={internalBusy}
              onClick={() => {
                if (internalBusy || anyBusyRef.current) return;
                onClose();
              }}
            >
              <X size={11} aria-hidden="true" /> Close
            </button>
          )}
        </div>
      </div>

      <p className="fp-kpi-sub" style={{ margin: 0 }}>
        Overrides are sync-safe: broker syncs, statement imports, and daily market refreshes preserve every saved
        ticker → category mapping.
      </p>

      {statusMessage && (
        <div role="status" className="fp-alert fp-alert--row">
          <span>{statusMessage}</span>
          <button
            type="button"
            className="fp-btn fp-btn--xs"
            aria-label="Dismiss category manager status"
            onClick={() => setStatusMessage(null)}
          >
            Dismiss
          </button>
        </div>
      )}

      {errorMessage && (
        <div role="alert" className="fp-alert fp-alert--danger fp-alert--row">
          <span>{errorMessage}</span>
          <button
            type="button"
            className="fp-btn fp-btn--xs"
            aria-label="Dismiss category manager error"
            onClick={() => setErrorMessage(null)}
          >
            Dismiss
          </button>
        </div>
      )}

      {importWarnings.length > 0 && (
        <div role="status" className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={12} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Import Warnings (
            {importWarnings.length}):
          </strong>
          <ul className="fp-cat-warnings-list">
            {importWarnings.map((w, idx) => (
              <li key={idx}>{w}</li>
            ))}
          </ul>
        </div>
      )}

      <form
        noValidate
        className="fp-subpanel"
        aria-label="Add or update ticker category override"
        onSubmit={(e) => void handleSaveOverride(e)}
      >
        <div className="fp-form-row">
          <div className="fp-cat-field">
            <label htmlFor={tickerFieldId}>Ticker</label>
            <input
              id={tickerFieldId}
              type="text"
              className="fp-input fp-input--mono"
              style={{ width: 120 }}
              maxLength={MAX_TICKER_LENGTH}
              placeholder="e.g. QQQ"
              disabled={!canEdit || anyBusy || !onSetTickerCategory}
              value={tickerInput}
              onChange={(e) => setTickerInput(e.target.value)}
            />
          </div>

          <div className="fp-cat-field">
            <label htmlFor={catFieldId}>Category</label>
            <select
              ref={categorySelectRef}
              id={catFieldId}
              className="fp-select"
              disabled={!canEdit || anyBusy || !onSetTickerCategory}
              value={selectedCategory}
              onChange={(e) => {
                setSelectedCategory(e.target.value);
                if (e.target.value !== CUSTOM_CATEGORY_SENTINEL) {
                  setCustomCategory('');
                }
              }}
            >
              {mergedCategories.map((cat) => (
                <option key={cat} value={cat}>
                  {cat}
                </option>
              ))}
              <option value={CUSTOM_CATEGORY_SENTINEL}>+ Custom category…</option>
            </select>
          </div>

          {selectedCategory === CUSTOM_CATEGORY_SENTINEL && (
            <div className="fp-cat-field">
              <label htmlFor={customCatFieldId}>Custom Category</label>
              <input
                id={customCatFieldId}
                type="text"
                autoFocus
                className="fp-input"
                maxLength={MAX_CATEGORY_LENGTH}
                placeholder="Enter custom category…"
                disabled={!canEdit || anyBusy || !onSetTickerCategory}
                value={customCategory}
                onChange={(e) => setCustomCategory(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Escape') {
                    e.preventDefault();
                    e.stopPropagation();
                    pendingFocusCategorySelectRef.current = true;
                    setSelectedCategory(mergedCategories[0] || STANDARD_INVESTMENT_CATEGORIES[0]);
                    setCustomCategory('');
                  }
                }}
              />
            </div>
          )}

          <div className="fp-cat-field fp-cat-field--action">
            <button
              type="submit"
              className="fp-btn fp-btn--primary"
              disabled={!canEdit || anyBusy || !onSetTickerCategory}
            >
              <Plus size={12} aria-hidden="true" /> {busySave ? 'Saving…' : 'Save Override'}
            </button>
          </div>
        </div>
      </form>

      <div className="fp-subpanel">
        <button
          type="button"
          className="fp-cat-collapse-btn"
          aria-expanded={pasteOpen}
          aria-controls={pasteOpen ? pasteBodyId : undefined}
          onClick={() => setPasteOpen((prev) => !prev)}
        >
          {pasteOpen ? (
            <ChevronDown size={13} aria-hidden="true" />
          ) : (
            <ChevronRight size={13} aria-hidden="true" />
          )}
          <ClipboardPaste size={13} aria-hidden="true" />
          <span>Paste from Spreadsheet (Setup Tab)</span>
        </button>

        {pasteOpen && (
          <div id={pasteBodyId} className="fp-cat-paste-body">
            <label htmlFor={pasteAreaId} className="fp-cat-paste-label">
              Paste ticker category mappings
            </label>
            <p id={pasteHintId} className="fp-kpi-sub" style={{ margin: 0 }}>
              Copy-paste TSV or CSV rows (<code>Ticker&#9;Currency&#9;Category</code> or <code>Ticker,Category</code>)
              directly from Google Sheets or Excel.
            </p>
            <textarea
              id={pasteAreaId}
              aria-describedby={pasteHintId}
              className="fp-input fp-input--mono fp-cat-textarea"
              rows={5}
              placeholder={'VOO\tUSD\tS&P 500\nQQQ\tUSD\tTech\nVEA\tUSD\tInternational Equity'}
              disabled={!canEdit || anyBusy || !onImportTickerCategories}
              value={pasteText}
              onChange={(e) => setPasteText(e.target.value)}
            />
            <div className="fp-form-row" style={{ justifyContent: 'space-between' }}>
              <label htmlFor={pasteAutoId} className="fp-acct-checkbox">
                <input
                  id={pasteAutoId}
                  type="checkbox"
                  checked={autoReclassifyAfterImport}
                  disabled={!canEdit || anyBusy || !onImportTickerCategories}
                  onChange={(e) => setAutoReclassifyAfterImport(e.target.checked)}
                />
                <span>Also auto-categorize remaining unlocked holdings</span>
              </label>

              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={!canEdit || anyBusy || !pasteText.trim() || !onImportTickerCategories}
                onClick={() => void handleImportPaste()}
              >
                {busyImport ? 'Importing…' : 'Import Mappings'}
              </button>
            </div>
          </div>
        )}
      </div>

      <div className="fp-cat-table-header">
        <div className="fp-accounts-search-wrap">
          <Search size={13} aria-hidden="true" className="fp-accounts-search-icon" />
          <label htmlFor={searchFieldId} className="fp-sr-only">
            Search saved ticker overrides
          </label>
          <input
            id={searchFieldId}
            type="search"
            className="fp-input fp-accounts-search-input"
            placeholder="Search saved overrides by ticker or category…"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
          />
        </div>
        <span className="fp-kpi-sub">
          Showing {filteredMappings.length} of {tickerCategories.length}
        </span>
      </div>

      {tickerCategories.length === 0 ? (
        <p className="fp-muted" style={{ margin: 0 }}>
          No custom ticker category overrides saved yet. Holdings use automatic taxonomy classification until overridden.
        </p>
      ) : filteredMappings.length === 0 ? (
        <p className="fp-muted" style={{ margin: 0 }}>
          No saved ticker overrides match your search.
        </p>
      ) : (
        <div className="fp-table-wrap">
          <table className="fp-table" aria-label="Saved ticker category overrides">
            <thead>
              <tr>
                <th scope="col">Ticker</th>
                <th scope="col">Category</th>
                <th scope="col">Source</th>
                <th scope="col">Updated</th>
                <th scope="col">Action</th>
              </tr>
            </thead>
            <tbody>
              {filteredMappings.map((item) => {
                const isRowBusy = busyResetTicker === item.normalized_ticker;
                return (
                  <tr key={item.normalized_ticker}>
                    <td>
                      <strong>{item.normalized_ticker}</strong>
                    </td>
                    <td>
                      <span className="fp-badge">{item.category}</span>
                    </td>
                    <td>
                      <span className="fp-badge">{formatCategorySource(item.source)}</span>
                    </td>
                    <td className="fp-muted">{(item.updated_at || '').slice(0, 10) || '—'}</td>
                    <td>
                      <button
                        type="button"
                        className="fp-btn fp-btn--xs"
                        aria-label={`Reset ${item.normalized_ticker} override to auto`}
                        disabled={!canEdit || anyBusy || !onSetTickerCategory}
                        onClick={() => void handleResetMapping(item.normalized_ticker)}
                      >
                        <RotateCcw size={11} aria-hidden="true" />{' '}
                        {isRowBusy ? 'Resetting…' : 'Reset to Auto'}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
};
