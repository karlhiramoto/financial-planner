import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  Building2,
  ChevronDown,
  ChevronRight,
  CreditCard,
  Edit3,
  Landmark,
  Lock,
  MessageSquare,
  RotateCcw,
  Search,
  Shield,
  Sparkles,
  Tags,
  Wallet,
} from 'lucide-react';
import {
  ACCOUNT_TYPE_OPTIONS,
  AccountDetailItem,
  AccountHoldingItem,
  AccountType,
  AccountUpdateRequest,
  AccountsGroupFilter,
  AccountsOverviewReport,
  AvailableInstitutionItem,
  BankInstitutionGroup,
  BrokerInstitutionGroup,
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  ImportTickerCategoriesRequest,
  ImportTickerCategoriesResult,
  ReclassifyHoldingsResult,
  RetirementInstitutionGroup,
  SetTickerCategoryRequest,
  SetTickerCategoryResult,
  TAX_BUCKET_OPTIONS,
  TaxBucket,
  TickerCategoryMapping,
  convertUsdToDisplay,
  formatMoney,
  formatSignedCurrency,
} from '../types';
import { CONTROL_CHAR_RE, errMsg, formatFxPairLabel, formatPct, resolveFxRates } from '../lib/format';
import {
  InlineHoldingCategoryCell,
  TickerCategoryManager,
  mergeInvestmentCategories,
} from './TickerCategoryManager';
import { LoadingCard } from './LoadingCard';

type GroupFilter = AccountsGroupFilter;

type InvestmentInstitutionGroup = BrokerInstitutionGroup | RetirementInstitutionGroup;

interface Props {
  overview: AccountsOverviewReport | null;
  currency: CurrencyCode;
  bridge: HostBridge;
  canEdit?: boolean;
  focusInstitutionId?: string | null;
  focusGroup?: GroupFilter;
  focusNonce?: number;
  tickerCategories?: TickerCategoryMapping[];
  availableCategories?: string[];
  onClearFocusInstitution?: () => void;
  onUpdateAccount: (req: AccountUpdateRequest) => Promise<void>;
  onSetTickerCategory?: (req: SetTickerCategoryRequest) => Promise<SetTickerCategoryResult>;
  onImportTickerCategories?: (req: ImportTickerCategoriesRequest) => Promise<ImportTickerCategoriesResult>;
  onReclassifyHoldings?: () => Promise<ReclassifyHoldingsResult>;
  onOpenConnections: () => void;
}

const ACCOUNT_TYPE_LABELS: Record<string, string> = Object.fromEntries(
  ACCOUNT_TYPE_OPTIONS.map((opt) => [opt.value, opt.label]),
);

const DEFAULT_BUCKET_BY_TYPE: Record<string, TaxBucket> = Object.fromEntries(
  ACCOUNT_TYPE_OPTIONS.map((opt) => [opt.value, opt.defaultBucket]),
);

const TAX_BUCKET_LABELS: Record<string, string> = Object.fromEntries(
  TAX_BUCKET_OPTIONS.map((opt) => [opt.value, opt.label]),
);

const SYMBOL_CURRENCIES = new Set(['USD', 'EUR', 'GBP', 'JPY']);

function formatAccountTypeLabel(accountType: string): string {
  return ACCOUNT_TYPE_LABELS[accountType] ?? accountType.replace(/_/g, ' ');
}

function formatTaxBucketLabel(taxBucket: string): string {
  return TAX_BUCKET_LABELS[taxBucket] ?? taxBucket.replace(/_/g, ' ');
}

function formatNativeAmount(amount: number, ccy: string, decimals = 2): string {
  const safe = Number.isFinite(amount) ? amount : 0;
  const code = (ccy || 'USD').toUpperCase();
  const effDecimals = code === 'JPY' ? 0 : decimals;
  const abs = Math.abs(safe).toLocaleString('en-US', {
    minimumFractionDigits: effDecimals,
    maximumFractionDigits: effDecimals,
  });
  const isZero = !/[1-9]/.test(abs);
  const sign = safe < 0 && !isZero ? '-' : '';
  if (code === 'USD') return `${sign}$${abs}`;
  if (code === 'EUR') return `${sign}€${abs}`;
  if (code === 'GBP') return `${sign}£${abs}`;
  if (code === 'JPY') return `${sign}¥${abs}`;
  return `${sign}${code} ${abs}`;
}

function formatDisplayMoney(
  usd: number,
  eur: number | null | undefined,
  currency: CurrencyCode,
  fx: number | FxRatesUsd,
  decimals = 0,
): string {
  if (currency === 'EUR' && typeof eur === 'number' && Number.isFinite(eur)) {
    return formatSignedCurrency(eur, 'EUR', decimals);
  }
  const safeUsd = Number.isFinite(usd) ? usd : 0;
  const val = convertUsdToDisplay(safeUsd, currency, fx);
  return formatSignedCurrency(val, currency, decimals);
}

function formatQty(qty: number): string {
  if (!Number.isFinite(qty)) return '0';
  if (Math.abs(qty - Math.round(qty)) < 1e-6) {
    return Math.round(qty).toLocaleString('en-US');
  }
  return qty.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: 4 });
}

function isZeroBalanceAccount(acct: AccountDetailItem): boolean {
  return (
    Math.abs(acct.total_value_usd) < 0.005 &&
    Math.abs(acct.cash_balance_local) < 0.005 &&
    acct.holdings_count === 0 &&
    acct.holdings.length === 0
  );
}

function countsInNetWorth(acct: AccountDetailItem): boolean {
  return (
    acct.excluded_from_net_worth_reason === null &&
    acct.include_in_net_worth &&
    acct.is_dedup_primary &&
    acct.active
  );
}

function normalizeAvailableInstId(item: AvailableInstitutionItem & { institution_id?: string }): string {
  return item.id || item.institution_id || '';
}

function computeVisibleCurrencyTotals(accounts: AccountDetailItem[]): Record<string, number> {
  const map: Record<string, number> = {};
  for (const acct of accounts) {
    if (!countsInNetWorth(acct)) continue;
    const ccy = (acct.currency || 'USD').toUpperCase();
    if (acct.account_group === 'debt') {
      map[ccy] = (map[ccy] ?? 0) - Math.abs(acct.cash_balance_local);
      continue;
    }
    let hadHoldings = false;
    for (const h of acct.holdings) {
      const hCcy = (h.currency || ccy || 'USD').toUpperCase();
      const mvLocal = Number.isFinite(h.market_value_local) ? h.market_value_local : 0;
      if (mvLocal !== 0) {
        map[hCcy] = (map[hCcy] ?? 0) + mvLocal;
        hadHoldings = true;
      }
    }
    if (Math.abs(acct.cash_balance_local) > 1e-9 || !hadHoldings) {
      map[ccy] = (map[ccy] ?? 0) + acct.cash_balance_local;
    }
  }
  return map;
}

function renderCurrencyPills(currencies: Record<string, number> | string[] | undefined): React.ReactNode {
  if (!currencies) return null;
  if (Array.isArray(currencies)) {
    if (currencies.length === 0) return null;
    return currencies.map((ccy) => (
      <span key={ccy} className="fp-badge">
        {ccy}
      </span>
    ));
  }
  const entries = Object.entries(currencies);
  if (entries.length === 0) return null;
  return entries.map(([ccy, amt]) => {
    const code = ccy.toUpperCase();
    const formatted = formatNativeAmount(amt, code, 0);
    return (
      <span key={code} className="fp-badge">
        {SYMBOL_CURRENCIES.has(code) ? `${code} ${formatted}` : formatted}
      </span>
    );
  });
}

function renderFreshnessBadge(isFresh: boolean, lastSyncedAt: string | null, status: string | null): React.ReactNode {
  if (status && status !== 'ok' && status !== 'skipped_fresh') {
    return <span className="fp-badge fp-badge--warn">{status}</span>;
  }
  if (!lastSyncedAt) {
    return <span className="fp-badge">Not synced</span>;
  }
  if (isFresh) {
    return <span className="fp-badge fp-badge--ok">Fresh (&lt;24h)</span>;
  }
  return <span className="fp-badge fp-badge--warn">Stale (&gt;24h)</span>;
}

function matchesAccountMeta(acct: AccountDetailItem, q: string): boolean {
  const haystacks = [
    acct.effective_name,
    acct.display_name ?? '',
    acct.name,
    acct.account_suffix ?? '',
    acct.external_id ?? '',
    acct.account_type,
    formatAccountTypeLabel(acct.account_type),
    acct.tax_bucket,
    acct.currency,
    acct.institution_name,
  ];
  return haystacks.some((s) => s.toLowerCase().includes(q));
}

function matchesHolding(h: AccountHoldingItem, q: string): boolean {
  const haystacks = [h.ticker, h.normalized_ticker, h.name, h.asset_category, h.currency];
  return haystacks.some((s) => (s || '').toLowerCase().includes(q));
}

function isKnownAccountType(val: string): val is AccountType {
  return ACCOUNT_TYPE_OPTIONS.some((o) => o.value === val);
}

function isKnownTaxBucket(val: string): val is TaxBucket {
  return TAX_BUCKET_OPTIONS.some((o) => o.value === val);
}

interface InlineEditFormProps {
  account: AccountDetailItem;
  availableInstitutions: Array<{ id: string; name: string }>;
  currency: CurrencyCode;
  canEdit: boolean;
  isSaving: boolean;
  onSave: (req: AccountUpdateRequest) => Promise<void>;
  onCancel: () => void;
}

const InlineAccountEditForm: React.FC<InlineEditFormProps> = ({
  account,
  availableInstitutions,
  currency,
  canEdit,
  isSaving,
  onSave,
  onCancel,
}) => {
  const formIdPrefix = useId();
  const [displayName, setDisplayName] = useState<string>(account.display_name ?? '');
  const [accountType, setAccountType] = useState<AccountType>(
    isKnownAccountType(account.account_type) ? account.account_type : 'other',
  );
  const [taxBucket, setTaxBucket] = useState<TaxBucket>(
    isKnownTaxBucket(account.tax_bucket)
      ? account.tax_bucket
      : (DEFAULT_BUCKET_BY_TYPE[account.account_type] ?? 'taxable'),
  );
  const [institutionId, setInstitutionId] = useState<string>(account.institution_id);
  const [includeInNetWorth, setIncludeInNetWorth] = useState<boolean>(account.include_in_net_worth);
  const [localSaving, setLocalSaving] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const savingRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const nicknameInputRef = useRef<HTMLInputElement | null>(null);

  const saving = isSaving || localSaving;

  useEffect(() => {
    mountedRef.current = true;
    nicknameInputRef.current?.focus();
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const instOptions = useMemo(() => {
    const seen = new Set<string>();
    const list: Array<{ id: string; name: string }> = [];
    for (const item of availableInstitutions) {
      if (item.id && !seen.has(item.id)) {
        seen.add(item.id);
        list.push(item);
      }
    }
    if (account.institution_id && !seen.has(account.institution_id)) {
      list.unshift({ id: account.institution_id, name: account.institution_name || account.institution_id });
    }
    return list;
  }, [availableInstitutions, account.institution_id, account.institution_name]);

  const handleTypeChange = (nextType: AccountType) => {
    setAccountType(nextType);
    const defaultBucket = DEFAULT_BUCKET_BY_TYPE[nextType];
    if (defaultBucket) {
      setTaxBucket(defaultBucket);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || savingRef.current || isSaving) return;
    setErrorMsg(null);

    const trimmedName = displayName.trim();
    if (trimmedName.length > 80) {
      setErrorMsg('Custom nickname must be 80 characters or fewer.');
      return;
    }
    if (CONTROL_CHAR_RE.test(trimmedName)) {
      setErrorMsg('Custom nickname cannot contain control characters.');
      return;
    }

    const req: AccountUpdateRequest = {
      account_id: account.id,
      currency,
    };
    const origDisplay = (account.display_name ?? '').trim();
    let hasChange = false;

    if (trimmedName !== origDisplay) {
      req.display_name = trimmedName;
      hasChange = true;
    }
    const typeChanged = accountType !== account.account_type;
    const bucketChanged = taxBucket !== account.tax_bucket;
    if (typeChanged) {
      req.account_type = accountType;
      hasChange = true;
    }
    if (typeChanged || bucketChanged) {
      req.tax_bucket = taxBucket;
      hasChange = true;
    }
    if (institutionId !== account.institution_id) {
      req.institution_id = institutionId;
      hasChange = true;
    }
    if (includeInNetWorth !== account.include_in_net_worth) {
      req.include_in_net_worth = includeInNetWorth;
      hasChange = true;
    }

    if (!hasChange) {
      onCancel();
      return;
    }

    savingRef.current = true;
    setLocalSaving(true);
    try {
      await onSave(req);
    } catch (err) {
      if (mountedRef.current) {
        setErrorMsg(errMsg(err));
      }
    } finally {
      savingRef.current = false;
      if (mountedRef.current) {
        setLocalSaving(false);
      }
    }
  };

  const handleResetOverrides = async () => {
    if (!canEdit || savingRef.current || isSaving) return;
    setErrorMsg(null);
    savingRef.current = true;
    setLocalSaving(true);
    try {
      await onSave({
        account_id: account.id,
        reset_overrides: true,
        currency,
      });
    } catch (err) {
      if (mountedRef.current) {
        setErrorMsg(errMsg(err));
      }
    } finally {
      savingRef.current = false;
      if (mountedRef.current) {
        setLocalSaving(false);
      }
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      if (savingRef.current || saving) return;
      onCancel();
    }
  };

  const nameId = `${formIdPrefix}-name`;
  const typeId = `${formIdPrefix}-type`;
  const bucketId = `${formIdPrefix}-bucket`;
  const instId = `${formIdPrefix}-inst`;
  const nwId = `${formIdPrefix}-nw`;

  return (
    <form
      className="fp-acct-edit"
      aria-label={`Edit account ${account.effective_name}`}
      onSubmit={(e) => void handleSubmit(e)}
      onKeyDown={handleKeyDown}
    >
      <div className="fp-acct-edit-header">
        <strong>Sync-Safe Account Settings — {account.effective_name}</strong>
        <span className="fp-kpi-sub">
          Synced name: <code>{account.name}</code>
          {account.account_suffix ? ` • ${account.account_suffix}` : ''}
        </span>
      </div>

      {errorMsg && (
        <div role="alert" className="fp-alert fp-alert--danger">
          {errorMsg}
        </div>
      )}

      <div className="fp-acct-edit-grid">
        <div className="fp-acct-edit-field">
          <label htmlFor={nameId}>Custom Nickname</label>
          <input
            ref={nicknameInputRef}
            id={nameId}
            type="text"
            className="fp-input"
            maxLength={80}
            value={displayName}
            placeholder={account.name}
            onChange={(e) => setDisplayName(e.target.value)}
            disabled={saving || !canEdit}
          />
          <span className="fp-kpi-sub">Preserved across syncs. Leave blank to use synced name.</span>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={typeId}>Account Type</label>
          <select
            id={typeId}
            className="fp-select"
            value={accountType}
            onChange={(e) => handleTypeChange(e.target.value as AccountType)}
            disabled={saving || !canEdit}
          >
            {ACCOUNT_TYPE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={bucketId}>Tax Bucket</label>
          <select
            id={bucketId}
            className="fp-select"
            value={taxBucket}
            onChange={(e) => setTaxBucket(e.target.value as TaxBucket)}
            disabled={saving || !canEdit}
          >
            {TAX_BUCKET_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={instId}>Move to Institution</label>
          <select
            id={instId}
            className="fp-select"
            value={institutionId}
            onChange={(e) => setInstitutionId(e.target.value)}
            disabled={saving || !canEdit}
          >
            {instOptions.map((opt) => (
              <option key={opt.id} value={opt.id}>
                {opt.name}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="fp-acct-edit-footer">
        <label htmlFor={nwId} className="fp-acct-checkbox">
          <input
            id={nwId}
            type="checkbox"
            checked={includeInNetWorth}
            onChange={(e) => setIncludeInNetWorth(e.target.checked)}
            disabled={saving || !canEdit}
          />
          <span>Include in Net Worth totals</span>
        </label>

        <div className="fp-controls fp-wrap">
          <button
            type="button"
            className="fp-btn"
            aria-disabled={saving || !canEdit}
            onClick={() => void handleResetOverrides()}
          >
            <RotateCcw size={12} aria-hidden="true" /> Reset Overrides
          </button>
          <button type="button" className="fp-btn" disabled={saving} onClick={onCancel}>
            Cancel
          </button>
          <button type="submit" className="fp-btn fp-btn--primary" aria-disabled={saving || !canEdit}>
            {saving ? 'Saving…' : 'Save'}
          </button>
        </div>
      </div>
    </form>
  );
};

export const AccountsTab: React.FC<Props> = ({
  overview,
  currency,
  bridge,
  canEdit = true,
  focusInstitutionId,
  focusGroup = 'all',
  focusNonce,
  tickerCategories = [],
  availableCategories,
  onClearFocusInstitution,
  onUpdateAccount,
  onSetTickerCategory,
  onImportTickerCategories,
  onReclassifyHoldings,
  onOpenConnections,
}) => {
  const [groupFilter, setGroupFilter] = useState<GroupFilter>(focusInstitutionId ? focusGroup : 'all');
  const [selectedInstitutionId, setSelectedInstitutionId] = useState<string>(focusInstitutionId ?? '');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [hideZeroAccounts, setHideZeroAccounts] = useState<boolean>(false);
  const [collapsedKeys, setCollapsedKeys] = useState<Set<string>>(() => new Set());
  const [searchCollapsedKeys, setSearchCollapsedKeys] = useState<Set<string>>(() => new Set());
  const [editingAccountId, setEditingAccountId] = useState<string | null>(null);
  const [savingAccountId, setSavingAccountId] = useState<string | null>(null);
  const [showCategoryManager, setShowCategoryManager] = useState<boolean>(false);
  const [busyReclassify, setBusyReclassify] = useState<boolean>(false);
  const [busyTickers, setBusyTickers] = useState<Record<string, boolean>>({});
  const [busyManagerCount, setBusyManagerCount] = useState<number>(0);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [chatError, setChatError] = useState<string | null>(null);

  const instSelectId = useId();
  const searchInputId = useId();
  const hideZeroId = useId();
  const categoryManagerId = useId();
  const editButtonRefs = useRef<Record<string, HTMLButtonElement | null>>({});
  const manageCategoriesBtnRef = useRef<HTMLButtonElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);
  const prevFocusNonceRef = useRef<number | undefined>(focusNonce);
  const prevFocusInstRef = useRef<string | null | undefined>(focusInstitutionId);
  const prevFocusGroupRef = useRef<GroupFilter | undefined>(focusGroup);
  // True while the group pill was set by an Overview click-through rather than by the user.
  const groupFromFocusRef = useRef<boolean>(Boolean(focusInstitutionId));
  const editingAccountIdRef = useRef<string | null>(editingAccountId);
  const savingAccountIdRef = useRef<string | null>(savingAccountId);
  const busyReclassifyRef = useRef<boolean>(false);
  const busyTickersRef = useRef<Set<string>>(new Set());
  const busyManagerCountRef = useRef<number>(0);
  const pendingFocusAccountIdRef = useRef<string | null>(null);
  const pendingFocusManageBtnRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);
  const busyManager = busyManagerCount > 0;

  editingAccountIdRef.current = editingAccountId;
  savingAccountIdRef.current = savingAccountId;

  const trimmedQuery = searchQuery.trim().toLowerCase();

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const nonceChanged = focusNonce !== undefined && focusNonce !== prevFocusNonceRef.current;
    const instChanged = focusInstitutionId !== prevFocusInstRef.current;
    const groupChanged = focusGroup !== prevFocusGroupRef.current;
    prevFocusNonceRef.current = focusNonce;
    prevFocusInstRef.current = focusInstitutionId;
    prevFocusGroupRef.current = focusGroup;

    if (focusInstitutionId && (nonceChanged || instChanged || groupChanged)) {
      setSelectedInstitutionId(focusInstitutionId);
      setGroupFilter(focusGroup ?? 'all');
      groupFromFocusRef.current = true;
      setSearchQuery('');
      editingAccountIdRef.current = null;
      setEditingAccountId(null);
      setSearchCollapsedKeys(new Set());
      setCollapsedKeys((prev) => {
        const next = new Set(prev);
        next.delete(`broker:${focusInstitutionId}`);
        next.delete(`retirement:${focusInstitutionId}`);
        next.delete(`bank:${focusInstitutionId}`);
        return next;
      });
    } else if (!focusInstitutionId && nonceChanged) {
      setSelectedInstitutionId('');
      setGroupFilter('all');
      groupFromFocusRef.current = false;
      editingAccountIdRef.current = null;
      setEditingAccountId(null);
    }
  }, [focusInstitutionId, focusGroup, focusNonce]);

  useEffect(() => {
    setSearchCollapsedKeys(new Set());
  }, [trimmedQuery]);

  useEffect(() => {
    if (!canEdit) {
      editingAccountIdRef.current = null;
      setEditingAccountId(null);
    }
  }, [canEdit]);

  useEffect(() => {
    if (!pendingFocusManageBtnRef.current || showCategoryManager) return;
    pendingFocusManageBtnRef.current = false;
    manageCategoriesBtnRef.current?.focus();
  }, [showCategoryManager]);

  useEffect(() => {
    const targetId = pendingFocusAccountIdRef.current;
    if (!targetId || editingAccountId !== null || savingAccountId !== null) return;
    pendingFocusAccountIdRef.current = null;
    const btn = editButtonRefs.current[targetId];
    if (btn && btn.isConnected && !btn.disabled) {
      btn.focus();
    } else {
      searchInputRef.current?.focus();
    }
  }, [editingAccountId, savingAccountId, overview]);

  const brokerInstitutions = overview?.broker_institutions ?? [];
  const retirementInstitutions = overview?.retirement_institutions ?? [];
  const bankInstitutions = overview?.bank_institutions ?? [];

  const mergedCategories = useMemo(() => {
    const holdingCats: string[] = [];
    for (const inst of [...brokerInstitutions, ...retirementInstitutions]) {
      for (const acct of inst.accounts) {
        for (const h of acct.holdings) {
          holdingCats.push(h.asset_category);
        }
      }
    }
    return mergeInvestmentCategories(
      availableCategories,
      overview?.available_categories,
      tickerCategories.map((m) => m.category),
      holdingCats,
    );
  }, [availableCategories, overview?.available_categories, tickerCategories, brokerInstitutions, retirementInstitutions]);

  const availableInstitutions = useMemo(() => {
    const seen = new Set<string>();
    const list: Array<{ id: string; name: string }> = [];
    for (const raw of overview?.available_institutions ?? []) {
      const id = normalizeAvailableInstId(raw as AvailableInstitutionItem & { institution_id?: string });
      if (id && !seen.has(id)) {
        seen.add(id);
        list.push({ id, name: raw.name || id });
      }
    }
    for (const inst of [...brokerInstitutions, ...retirementInstitutions, ...bankInstitutions]) {
      if (inst.institution_id && !seen.has(inst.institution_id)) {
        seen.add(inst.institution_id);
        list.push({ id: inst.institution_id, name: inst.name });
      }
    }
    return list;
  }, [overview?.available_institutions, brokerInstitutions, retirementInstitutions, bankInstitutions]);

  const filterInstitutionOptions = useMemo(() => {
    const seen = new Set<string>();
    const list: Array<{ id: string; name: string }> = [];
    for (const inst of [...brokerInstitutions, ...retirementInstitutions, ...bankInstitutions]) {
      if (inst.institution_id && !seen.has(inst.institution_id)) {
        seen.add(inst.institution_id);
        list.push({ id: inst.institution_id, name: inst.name });
      }
    }
    if (selectedInstitutionId && !seen.has(selectedInstitutionId)) {
      const fallback = availableInstitutions.find((i) => i.id === selectedInstitutionId);
      list.push({ id: selectedInstitutionId, name: fallback?.name ?? selectedInstitutionId });
    }
    return list;
  }, [brokerInstitutions, retirementInstitutions, bankInstitutions, selectedInstitutionId, availableInstitutions]);

  const filterInvestmentGroups = <T extends InvestmentInstitutionGroup>(
    institutions: T[],
    allowedFilter: 'brokers' | 'retirement',
  ) => {
    if (groupFilter !== 'all' && groupFilter !== allowedFilter) return [];
    const results: Array<{
      inst: T;
      accounts: Array<{ acct: AccountDetailItem; holdings: AccountHoldingItem[]; holdingsFiltered: boolean }>;
    }> = [];

    for (const inst of institutions) {
      if (selectedInstitutionId && inst.institution_id !== selectedInstitutionId) continue;

      const instMatches =
        !trimmedQuery ||
        inst.name.toLowerCase().includes(trimmedQuery) ||
        inst.country_group.toLowerCase().includes(trimmedQuery);

      if (inst.accounts.length === 0) {
        if (!hideZeroAccounts && instMatches) {
          results.push({ inst, accounts: [] });
        }
        continue;
      }

      const matchedAccounts: Array<{
        acct: AccountDetailItem;
        holdings: AccountHoldingItem[];
        holdingsFiltered: boolean;
      }> = [];

      for (const acct of inst.accounts) {
        if (hideZeroAccounts && isZeroBalanceAccount(acct)) continue;

        if (!trimmedQuery || instMatches || matchesAccountMeta(acct, trimmedQuery)) {
          matchedAccounts.push({ acct, holdings: acct.holdings, holdingsFiltered: false });
        } else {
          const matchingHoldings = acct.holdings.filter((h) => matchesHolding(h, trimmedQuery));
          if (matchingHoldings.length > 0) {
            matchedAccounts.push({ acct, holdings: matchingHoldings, holdingsFiltered: true });
          }
        }
      }

      if (matchedAccounts.length > 0) {
        results.push({ inst, accounts: matchedAccounts });
      }
    }

    return results;
  };

  const filteredBrokers = useMemo(
    () => filterInvestmentGroups(brokerInstitutions, 'brokers'),
    [brokerInstitutions, groupFilter, selectedInstitutionId, trimmedQuery, hideZeroAccounts],
  );

  const filteredRetirement = useMemo(
    () => filterInvestmentGroups(retirementInstitutions, 'retirement'),
    [retirementInstitutions, groupFilter, selectedInstitutionId, trimmedQuery, hideZeroAccounts],
  );

  const filteredBanks = useMemo(() => {
    if (groupFilter !== 'all' && groupFilter !== 'banks' && groupFilter !== 'debt') return [];
    const results: Array<{
      inst: BankInstitutionGroup;
      accounts: AccountDetailItem[];
    }> = [];

    for (const inst of bankInstitutions) {
      if (selectedInstitutionId && inst.institution_id !== selectedInstitutionId) continue;

      const instMatches =
        !trimmedQuery ||
        inst.name.toLowerCase().includes(trimmedQuery) ||
        inst.country_group.toLowerCase().includes(trimmedQuery);

      if (inst.accounts.length === 0) {
        if (groupFilter !== 'debt' && !hideZeroAccounts && instMatches) {
          results.push({ inst, accounts: [] });
        }
        continue;
      }

      const matchedAccounts = inst.accounts.filter((acct) => {
        if (groupFilter === 'debt' && acct.account_group !== 'debt') return false;
        if (groupFilter === 'banks' && acct.account_group !== 'bank') return false;
        if (hideZeroAccounts && isZeroBalanceAccount(acct)) return false;
        if (!trimmedQuery || instMatches) return true;
        return (
          matchesAccountMeta(acct, trimmedQuery) ||
          acct.holdings.some((h) => matchesHolding(h, trimmedQuery))
        );
      });

      if (matchedAccounts.length > 0) {
        results.push({ inst, accounts: matchedAccounts });
      }
    }

    return results;
  }, [bankInstitutions, groupFilter, selectedInstitutionId, trimmedQuery, hideZeroAccounts]);

  if (!overview) {
    return <LoadingCard message="Loading Accounts & Holdings overview..." />;
  }

  const fx = resolveFxRates(overview.fx_rates_usd, overview.fx_usd_per_eur);
  const totals = overview.totals;
  const totalDebtUsd = (totals.credit_card_debt_usd || 0) + (totals.standalone_loan_debt_usd || 0);
  const isSearching = trimmedQuery.length > 0;
  const activeCollapsedSet = isSearching ? searchCollapsedKeys : collapsedKeys;
  const setActiveCollapsedSet = isSearching ? setSearchCollapsedKeys : setCollapsedKeys;

  const visibleCardKeys = [
    ...filteredBrokers.map(({ inst }) => `broker:${inst.institution_id}`),
    ...filteredRetirement.map(({ inst }) => `retirement:${inst.institution_id}`),
    ...filteredBanks.map(({ inst }) => `bank:${inst.institution_id}`),
  ];

  const isCardExpanded = (key: string) => !activeCollapsedSet.has(key);

  const clearEditingState = () => {
    editingAccountIdRef.current = null;
    setEditingAccountId(null);
  };

  const toggleCard = (key: string, accountIdsInCard: string[]) => {
    const currentlyExpanded = isCardExpanded(key);
    setActiveCollapsedSet((prev) => {
      const next = new Set(prev);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
    if (currentlyExpanded && editingAccountIdRef.current && accountIdsInCard.includes(editingAccountIdRef.current)) {
      clearEditingState();
    }
  };

  const handleExpandAll = () => {
    setActiveCollapsedSet((prev) => {
      const next = new Set(prev);
      for (const k of visibleCardKeys) {
        next.delete(k);
      }
      return next;
    });
  };

  const handleCollapseAll = () => {
    setActiveCollapsedSet((prev) => new Set([...prev, ...visibleCardKeys]));
    clearEditingState();
  };

  const handleCancelEdit = (accountId: string) => {
    if (savingAccountIdRef.current !== null) return;
    pendingFocusAccountIdRef.current = accountId;
    clearEditingState();
  };

  const handleToggleEditAccount = (accountId: string) => {
    if (!canEdit || savingAccountIdRef.current !== null) return;
    setSaveError(null);
    const nextId = editingAccountIdRef.current === accountId ? null : accountId;
    editingAccountIdRef.current = nextId;
    setEditingAccountId(nextId);
  };

  const handleSaveAccount = async (req: AccountUpdateRequest, acct: AccountDetailItem) => {
    if (savingAccountIdRef.current !== null) return;
    savingAccountIdRef.current = acct.id;
    setSavingAccountId(acct.id);
    setSaveError(null);
    setStatusMessage(null);
    try {
      await onUpdateAccount(req);
      if (!mountedRef.current) return;
      if (editingAccountIdRef.current === acct.id) {
        pendingFocusAccountIdRef.current = acct.id;
        editingAccountIdRef.current = null;
        setEditingAccountId((cur) => (cur === acct.id ? null : cur));
      }
      const label = req.reset_overrides
        ? acct.name
        : req.display_name === ''
          ? acct.name
          : req.display_name?.trim() || acct.effective_name;
      setStatusMessage(
        req.reset_overrides
          ? `Reset sync overrides for '${label}'.`
          : `Saved account settings for '${label}'.`,
      );
    } catch (err) {
      if (mountedRef.current && editingAccountIdRef.current !== acct.id) {
        const msg = errMsg(err);
        setSaveError(`Could not save account settings for '${acct.effective_name}': ${msg}`);
      }
      throw err;
    } finally {
      if (savingAccountIdRef.current === acct.id) {
        savingAccountIdRef.current = null;
        if (mountedRef.current) {
          setSavingAccountId(null);
        }
      }
    }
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

  const handleSelectHoldingCategory = async (ticker: string, category: string) => {
    if (!canEdit || !onSetTickerCategory) return;
    const key = ticker.trim().toUpperCase();
    if (!key || busyTickersRef.current.has(key) || busyReclassifyRef.current || busyManagerCountRef.current > 0) return;
    busyTickersRef.current.add(key);
    setBusyTickers((prev) => ({ ...prev, [key]: true }));
    setSaveError(null);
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
        const msg = errMsg(err);
        setSaveError(`Could not update category for '${ticker}': ${msg}`);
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
    if (!key || busyTickersRef.current.has(key) || busyReclassifyRef.current || busyManagerCountRef.current > 0) return;
    busyTickersRef.current.add(key);
    setBusyTickers((prev) => ({ ...prev, [key]: true }));
    setSaveError(null);
    setStatusMessage(null);
    try {
      const res = await onSetTickerCategory({ ticker, reset_to_auto: true });
      if (!mountedRef.current) return;
      const autoLabel = res.new_category ? ` → ${res.new_category}` : '';
      setStatusMessage(
        `Reset ${res.normalized_ticker || ticker} to automatic classification${autoLabel}.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        const msg = errMsg(err);
        setSaveError(`Could not reset category for '${ticker}': ${msg}`);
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

  const handleReclassify = async () => {
    if (
      !canEdit ||
      !onReclassifyHoldings ||
      busyReclassifyRef.current ||
      busyTickersRef.current.size > 0 ||
      busyManagerCountRef.current > 0
    ) {
      return;
    }
    busyReclassifyRef.current = true;
    setBusyReclassify(true);
    setSaveError(null);
    setStatusMessage(null);
    try {
      const res = await onReclassifyHoldings();
      if (!mountedRef.current) return;
      setStatusMessage(
        `Auto-categorized holdings: ${res.updated_count} updated, ${res.unchanged_count} unchanged, ${res.locked_count} sync-locked.`,
      );
    } catch (err) {
      if (mountedRef.current) {
        const msg = errMsg(err);
        setSaveError(`Could not auto-categorize holdings: ${msg}`);
      }
    } finally {
      busyReclassifyRef.current = false;
      if (mountedRef.current) {
        setBusyReclassify(false);
      }
    }
  };

  const handleDiscussInChat = async () => {
    setChatError(null);
    const brokerSummary = brokerInstitutions
      .map(
        (b) =>
          `${b.name} (${b.country_group}): ${formatDisplayMoney(b.total_usd, b.total_eur, currency, fx)} across ${b.accounts_count} acct(s), ${b.holdings_count} holding(s)`,
      )
      .join('; ');
    const retirementSummary = retirementInstitutions
      .map(
        (r) =>
          `${r.name} (${r.country_group}): ${formatDisplayMoney(r.total_usd, r.total_eur, currency, fx)} across ${r.accounts_count} acct(s), ${r.holdings_count} holding(s)`,
      )
      .join('; ');
    const bankSummary = bankInstitutions
      .map(
        (b) =>
          `${b.name} (${b.country_group}): net ${formatDisplayMoney(b.net_usd, b.net_eur, currency, fx)} (cash ${formatMoney(b.gross_cash_usd, currency, fx)}, debt ${formatMoney(b.debt_usd, currency, fx)})`,
      )
      .join('; ');
    const retUsd = totals.retirement_usd ?? 0;
    const retEur = totals.retirement_eur;
    const retAccts = totals.retirement_accounts_count ?? 0;
    const contextText =
      `Accounts & Holdings Overview (${currency}, ${formatFxPairLabel(currency, fx)}, as of ${overview.as_of_date}): ` +
      `Brokers ${formatDisplayMoney(totals.brokers_usd, totals.brokers_eur, currency, fx)} (${totals.broker_accounts_count} accts), ` +
      `Retirement ${formatDisplayMoney(retUsd, retEur, currency, fx)} (${retAccts} accts), ` +
      `${totals.unique_tickers_count} unique tickers total, ` +
      `Banks Gross Cash ${formatDisplayMoney(totals.banks_gross_cash_usd, totals.banks_gross_cash_eur, currency, fx)}, ` +
      `Net Cash ${formatDisplayMoney(totals.net_cash_usd, totals.net_cash_eur, currency, fx)}, ` +
      `Credit Cards & Loans ${formatMoney(totalDebtUsd, currency, fx)}. ` +
      `Brokers: ${brokerSummary || 'None'}. Retirement: ${retirementSummary || 'None'}. Banks: ${bankSummary || 'None'}.`;

    try {
      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(contextText);
      }
      if (bridge.canMessage) {
        await bridge.sendMessage(
          'Review my per-broker and retirement holdings, brokerage cash drag, bank cash balances across currencies, and any institution concentration or tax-location improvements.',
        );
      }
    } catch (err) {
      setChatError(errMsg(err));
    }
  };

  const isLedgerEmpty =
    brokerInstitutions.length === 0 && retirementInstitutions.length === 0 && bankInstitutions.length === 0;
  const hasVisibleResults =
    filteredBrokers.length > 0 || filteredRetirement.length > 0 || filteredBanks.length > 0;
  const editBlocked = !canEdit || savingAccountId !== null;
  const editDisabledTitle = !canEdit
    ? 'Editing unavailable: host server tools disabled.'
    : savingAccountId !== null
      ? 'Wait for the current account save to complete.'
      : undefined;

  const sumInvestmentSection = (
    items: Array<{
      inst: InvestmentInstitutionGroup;
      accounts: Array<{ acct: AccountDetailItem; holdings: AccountHoldingItem[]; holdingsFiltered: boolean }>;
    }>,
  ) => {
    const usd = items.reduce((sum, { inst, accounts }) => {
      const narrowed = accounts.length !== inst.accounts.length;
      if (!narrowed) return sum + inst.total_usd;
      return (
        sum +
        accounts.reduce((accSum, { acct }) => (countsInNetWorth(acct) ? accSum + acct.total_value_usd : accSum), 0)
      );
    }, 0);
    const eur = items.reduce((sum, { inst, accounts }) => {
      const narrowed = accounts.length !== inst.accounts.length;
      if (!narrowed) return sum + inst.total_eur;
      return (
        sum +
        accounts.reduce((accSum, { acct }) => (countsInNetWorth(acct) ? accSum + acct.total_value_eur : accSum), 0)
      );
    }, 0);
    return { usd, eur };
  };

  const brokersSectionTotals = sumInvestmentSection(filteredBrokers);
  const retirementSectionTotals = sumInvestmentSection(filteredRetirement);

  const banksSectionTotalUsd = filteredBanks.reduce((sum, { inst, accounts }) => {
    if (groupFilter === 'debt') {
      return (
        sum +
        accounts.reduce(
          (accSum, acct) => (countsInNetWorth(acct) ? accSum + Math.abs(acct.cash_balance_usd) : accSum),
          0,
        )
      );
    }
    const narrowed = groupFilter === 'banks' || accounts.length !== inst.accounts.length;
    if (!narrowed) return sum + inst.gross_cash_usd;
    return (
      sum +
      accounts.reduce(
        (accSum, acct) =>
          countsInNetWorth(acct) && acct.account_group === 'bank' ? accSum + acct.total_value_usd : accSum,
        0,
      )
    );
  }, 0);

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header fp-accounts-toolbar-header">
          <div className="fp-controls fp-wrap" role="group" aria-label="Account Group Filter">
            {(
              [
                { id: 'all', label: 'All' },
                { id: 'brokers', label: 'Brokers' },
                { id: 'retirement', label: 'Retirement' },
                { id: 'banks', label: 'Banks & Cash' },
                { id: 'debt', label: 'Debt' },
              ] as const
            ).map((pill) => (
              <button
                key={pill.id}
                type="button"
                aria-pressed={groupFilter === pill.id}
                className={`fp-btn ${groupFilter === pill.id ? 'fp-btn--primary' : ''}`}
                onClick={() => {
                  setGroupFilter(pill.id);
                  groupFromFocusRef.current = false;
                  clearEditingState();
                }}
              >
                {pill.label}
              </button>
            ))}
          </div>

          <div className="fp-controls fp-wrap">
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              disabled={
                !canEdit ||
                busyReclassify ||
                busyManager ||
                Object.keys(busyTickers).length > 0 ||
                !onReclassifyHoldings
              }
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
            <button type="button" className="fp-btn fp-btn--xs" onClick={handleExpandAll}>
              Expand All
            </button>
            <button type="button" className="fp-btn fp-btn--xs" onClick={handleCollapseAll}>
              Collapse All
            </button>
            {bridge.canMessage && (
              <button type="button" className="fp-btn" onClick={() => void handleDiscussInChat()}>
                <MessageSquare size={13} aria-hidden="true" /> Discuss Accounts in Chat
              </button>
            )}
          </div>
        </div>

        <div className="fp-accounts-filters">
          <div className="fp-accounts-filter-item">
            <label htmlFor={instSelectId} className="fp-sr-only">
              Filter by Institution
            </label>
            <select
              id={instSelectId}
              aria-label="Filter by Institution"
              className="fp-select"
              value={selectedInstitutionId}
              onChange={(e) => {
                setSelectedInstitutionId(e.target.value);
                if (groupFromFocusRef.current) {
                  groupFromFocusRef.current = false;
                  setGroupFilter('all');
                }
                clearEditingState();
                onClearFocusInstitution?.();
              }}
            >
              <option value="">All Institutions</option>
              {filterInstitutionOptions.map((opt) => (
                <option key={opt.id} value={opt.id}>
                  {opt.name}
                </option>
              ))}
            </select>
          </div>

          <div className="fp-accounts-search-wrap">
            <Search size={13} aria-hidden="true" className="fp-accounts-search-icon" />
            <label htmlFor={searchInputId} className="fp-sr-only">
              Search accounts and holdings
            </label>
            <input
              ref={searchInputRef}
              id={searchInputId}
              type="search"
              className="fp-input fp-accounts-search-input"
              placeholder="Search institutions, accounts, suffixes, or tickers..."
              value={searchQuery}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                clearEditingState();
              }}
            />
          </div>

          <label htmlFor={hideZeroId} className="fp-acct-checkbox">
            <input
              id={hideZeroId}
              type="checkbox"
              checked={hideZeroAccounts}
              onChange={(e) => {
                setHideZeroAccounts(e.target.checked);
                clearEditingState();
              }}
            />
            <span>
              Hide $0 accounts
              {totals.zero_balance_accounts_count > 0 ? ` (${totals.zero_balance_accounts_count})` : ''}
            </span>
          </label>
        </div>

        {statusMessage && (
          <div role="status" className="fp-alert fp-alert--row">
            <span>{statusMessage}</span>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Dismiss account update notice"
              onClick={() => {
                setStatusMessage(null);
                queueMicrotask(() => {
                  searchInputRef.current?.focus();
                });
              }}
            >
              Dismiss
            </button>
          </div>
        )}

        {saveError && (
          <div role="alert" className="fp-alert fp-alert--danger fp-alert--row">
            <span>{saveError}</span>
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              aria-label="Dismiss account save error"
              onClick={() => {
                setSaveError(null);
                queueMicrotask(() => {
                  searchInputRef.current?.focus();
                });
              }}
            >
              Dismiss
            </button>
          </div>
        )}

        {chatError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            Could not send Accounts summary to chat: {chatError}
          </div>
        )}
      </div>

      {showCategoryManager && (
        <TickerCategoryManager
          id={categoryManagerId}
          tickerCategories={tickerCategories}
          availableCategories={mergedCategories}
          canEdit={canEdit}
          externalBusy={busyReclassify || Object.keys(busyTickers).length > 0}
          onSetTickerCategory={
            onSetTickerCategory ? (req) => runManagerMutation(() => onSetTickerCategory(req)) : undefined
          }
          onImportTickerCategories={
            onImportTickerCategories ? (req) => runManagerMutation(() => onImportTickerCategories(req)) : undefined
          }
          onReclassifyHoldings={
            onReclassifyHoldings ? () => runManagerMutation(() => onReclassifyHoldings()) : undefined
          }
          onClose={() => {
            if (busyManagerCountRef.current > 0) return;
            pendingFocusManageBtnRef.current = true;
            setShowCategoryManager(false);
          }}
        />
      )}

      <div className="fp-grid">
        <div className="fp-card">
          <div className="fp-card-title">Brokers</div>
          <div className="fp-kpi-value">
            {formatDisplayMoney(totals.brokers_usd, totals.brokers_eur, currency, fx)}
          </div>
          <div className="fp-kpi-sub">
            Holdings {formatMoney(totals.broker_holdings_usd, currency, fx)} • Cash{' '}
            {formatMoney(totals.broker_cash_usd, currency, fx)} • {totals.broker_accounts_count} accts •{' '}
            {totals.broker_unique_tickers_count ?? totals.unique_tickers_count} tickers
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Retirement</div>
          <div className="fp-kpi-value">
            {formatDisplayMoney(totals.retirement_usd ?? 0, totals.retirement_eur, currency, fx)}
          </div>
          <div className="fp-kpi-sub">
            Holdings {formatMoney(totals.retirement_holdings_usd ?? 0, currency, fx)} • Cash{' '}
            {formatMoney(totals.retirement_cash_usd ?? 0, currency, fx)} • {totals.retirement_accounts_count ?? 0} accts •{' '}
            {totals.retirement_unique_tickers_count ?? 0} tickers
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Banks &amp; Cash</div>
          <div className="fp-kpi-value">
            {formatDisplayMoney(totals.banks_gross_cash_usd, totals.banks_gross_cash_eur, currency, fx)}
          </div>
          <div className="fp-kpi-sub">
            {totals.credit_card_debt_usd > 0
              ? `Net after cards: ${formatDisplayMoney(totals.net_cash_usd, totals.net_cash_eur, currency, fx)} • `
              : ''}
            {totals.bank_accounts_count} bank acct{totals.bank_accounts_count === 1 ? '' : 's'}
            {totals.dedup_excluded_count > 0 ? ` • ${totals.dedup_excluded_count} dedup shadow` : ''}
          </div>
        </div>

        <div className="fp-card">
          <div className="fp-card-title">Credit Cards &amp; Loans</div>
          <div className="fp-kpi-value">{formatMoney(totalDebtUsd, currency, fx)}</div>
          <div className="fp-kpi-sub">
            Cards {formatMoney(totals.credit_card_debt_usd, currency, fx)} • Loans{' '}
            {formatMoney(totals.standalone_loan_debt_usd, currency, fx)} • {totals.debt_accounts_count} debt acct
            {totals.debt_accounts_count === 1 ? '' : 's'}
          </div>
        </div>
      </div>

      {overview.fx_warnings && overview.fx_warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>FX Rate Notice:</strong> {overview.fx_warnings.join(' • ')}
        </div>
      )}

      {overview.needs_review_documents_count > 0 && (
        <div className="fp-alert fp-alert--warn fp-alert--row" role="status">
          <span className="fp-alert-body">
            <AlertTriangle size={14} aria-hidden="true" className="fp-alert-icon" />
            <span>
              <strong>{overview.needs_review_documents_count}</strong> statement document
              {overview.needs_review_documents_count === 1 ? '' : 's'} need review before their balances or holdings
              appear in Accounts.
            </span>
          </span>
          <button type="button" className="fp-btn" onClick={onOpenConnections}>
            Review in Connections
          </button>
        </div>
      )}

      {isLedgerEmpty ? (
        <div className="fp-card">
          <h3 className="fp-card-title">No Accounts Connected Yet</h3>
          <p className="fp-muted" style={{ margin: 0 }}>
            Link your brokers, banks, or Google Drive statement folders in the Connections tab to view per-institution
            balances and holdings here.
          </p>
          <div>
            <button type="button" className="fp-btn fp-btn--primary" onClick={onOpenConnections}>
              Open Connections
            </button>
          </div>
        </div>
      ) : !hasVisibleResults ? (
        <div className="fp-card">
          <p className="fp-muted" style={{ margin: 0 }}>
            No accounts or holdings match your current filter criteria.
          </p>
          <div className="fp-controls">
            <button
              type="button"
              className="fp-btn fp-btn--xs"
              onClick={() => {
                setGroupFilter('all');
                setSelectedInstitutionId('');
                setSearchQuery('');
                setHideZeroAccounts(false);
                clearEditingState();
                onClearFocusInstitution?.();
              }}
            >
              Reset Filters
            </button>
          </div>
        </div>
      ) : (
        <>
          {(
            [
              {
                kind: 'broker' as const,
                ariaLabel: 'Brokers',
                heading: 'Brokers',
                shareSuffix: 'of Brokers',
                items: filteredBrokers,
                sectionTotalUsd: brokersSectionTotals.usd,
                sectionTotalEur: brokersSectionTotals.eur,
              },
              {
                kind: 'retirement' as const,
                ariaLabel: 'Retirement',
                heading: 'Retirement',
                shareSuffix: 'of Retirement',
                items: filteredRetirement,
                sectionTotalUsd: retirementSectionTotals.usd,
                sectionTotalEur: retirementSectionTotals.eur,
              },
            ] as const
          ).map(({ kind, ariaLabel, heading, shareSuffix, items, sectionTotalUsd, sectionTotalEur }) =>
            items.length > 0 ? (
              <section key={kind} className="fp-accounts-section" aria-label={ariaLabel}>
                <div className="fp-section-bar">
                  <h2 className="fp-section-heading">
                    {kind === 'retirement' ? (
                      <Shield size={14} aria-hidden="true" />
                    ) : (
                      <Wallet size={14} aria-hidden="true" />
                    )}{' '}
                    {heading} ({items.length})
                  </h2>
                  <span className="fp-kpi-sub">
                    Total {formatDisplayMoney(sectionTotalUsd, sectionTotalEur, currency, fx)}
                  </span>
                </div>

                {items.map(({ inst, accounts }) => {
                  const cardKey = `${kind}:${inst.institution_id}`;
                  const expanded = isCardExpanded(cardKey);
                  const bodyId = `fp-inst-body-${kind}-${inst.institution_id}`;
                  const narrowed = accounts.length !== inst.accounts.length;
                  const anyHoldingsFiltered = accounts.some((a) => a.holdingsFiltered);
                  const displayedTotalUsd = narrowed
                    ? accounts.reduce((s, { acct }) => (countsInNetWorth(acct) ? s + acct.total_value_usd : s), 0)
                    : inst.total_usd;
                  const displayedTotalEur = narrowed
                    ? accounts.reduce((s, { acct }) => (countsInNetWorth(acct) ? s + acct.total_value_eur : s), 0)
                    : inst.total_eur;
                  const displayedHoldingsCount =
                    narrowed || anyHoldingsFiltered
                      ? accounts.reduce((s, { holdings }) => s + holdings.length, 0)
                      : inst.holdings_count;
                  const cardAccountIds = accounts.map(({ acct }) => acct.id);
                  const sharePct =
                    'share_of_retirement_pct' in inst ? inst.share_of_retirement_pct : inst.share_of_brokers_pct;

                  return (
                    <article key={cardKey} className="fp-card fp-inst-card" data-institution-id={inst.institution_id}>
                      <button
                        type="button"
                        className="fp-inst-header"
                        aria-expanded={expanded}
                        aria-controls={expanded ? bodyId : undefined}
                        onClick={() => toggleCard(cardKey, cardAccountIds)}
                      >
                        <span className="fp-inst-header-left">
                          {expanded ? (
                            <ChevronDown size={15} aria-hidden="true" />
                          ) : (
                            <ChevronRight size={15} aria-hidden="true" />
                          )}
                          <span className="fp-inst-name">{inst.name}</span>
                          <span className="fp-badge">{inst.country_group}</span>
                          {renderFreshnessBadge(inst.is_fresh_24h, inst.last_synced_at, inst.last_sync_status)}
                          <span className="fp-kpi-sub">
                            {narrowed
                              ? `${accounts.length} of ${inst.accounts_count} accts`
                              : `${inst.accounts_count} acct${inst.accounts_count === 1 ? '' : 's'}`}{' '}
                            •{' '}
                            {anyHoldingsFiltered && !narrowed
                              ? `${displayedHoldingsCount} of ${inst.holdings_count} holdings`
                              : `${displayedHoldingsCount} holding${displayedHoldingsCount === 1 ? '' : 's'}`}
                          </span>
                          {!narrowed && (
                            <span className="fp-inst-ccys">{renderCurrencyPills(inst.currencies)}</span>
                          )}
                        </span>
                        <span className="fp-inst-header-right">
                          <strong className="fp-inst-total">
                            {formatDisplayMoney(displayedTotalUsd, displayedTotalEur, currency, fx)}
                          </strong>
                          <span className="fp-kpi-sub">
                            {narrowed ? 'Filtered subtotal' : `${formatPct(sharePct, 1)} ${shareSuffix}`}
                          </span>
                        </span>
                      </button>

                    {expanded && (
                      <div id={bodyId} className="fp-inst-body">
                        {accounts.length === 0 ? (
                          <div className="fp-subacct fp-subacct--empty">
                            <p className="fp-muted" style={{ margin: 0 }}>
                              No accounts synced yet for {inst.name}. Configure credentials, run sync, or import a
                              statement in Connections.
                            </p>
                            <div>
                              <button type="button" className="fp-btn fp-btn--xs" onClick={onOpenConnections}>
                                Open Connections
                              </button>
                            </div>
                          </div>
                        ) : (
                          accounts.map(({ acct, holdings, holdingsFiltered }) => {
                            const showRawSyncedName =
                              Boolean(acct.display_name?.trim()) &&
                              acct.display_name?.trim() !== acct.name.trim();
                            const showSuffix =
                              Boolean(acct.account_suffix) &&
                              !acct.effective_name.includes(acct.account_suffix || '');
                            const isEditing = editingAccountId === acct.id;
                            const asOf = acct.holdings_as_of || acct.balance_as_of;
                            const isInactive = acct.excluded_from_net_worth_reason === 'inactive' || !acct.active;
                            const isExcludedByUser =
                              !isInactive &&
                              (acct.excluded_from_net_worth_reason === 'excluded_by_user' ||
                                (!acct.excluded_from_net_worth_reason && !acct.include_in_net_worth));

                            return (
                              <div key={acct.id} className="fp-subacct" data-account-id={acct.id}>
                                <div className="fp-subacct-header">
                                  <div className="fp-subacct-title-group">
                                    <div className="fp-subacct-title-row">
                                      <strong className="fp-subacct-name">{acct.effective_name}</strong>
                                      {showRawSyncedName && (
                                        <span className="fp-kpi-sub">(synced: {acct.name})</span>
                                      )}
                                      {showSuffix && <span className="fp-badge">{acct.account_suffix}</span>}
                                    </div>
                                    <div className="fp-subacct-badges">
                                      <span className="fp-badge">{formatAccountTypeLabel(acct.account_type)}</span>
                                      <span className="fp-badge">{formatTaxBucketLabel(acct.tax_bucket)}</span>
                                      {(acct.account_type_locked || acct.institution_locked) && (
                                        <span
                                          className="fp-badge"
                                          title="User override preserved across automated syncs"
                                        >
                                          <Lock size={10} aria-hidden="true" /> Sync-Locked
                                        </span>
                                      )}
                                      {isInactive && <span className="fp-badge fp-badge--warn">Inactive</span>}
                                      {!isInactive && acct.excluded_from_net_worth_reason === 'shadow_duplicate' && (
                                        <span className="fp-badge fp-badge--warn">Shadow Duplicate</span>
                                      )}
                                      {isExcludedByUser && (
                                        <span className="fp-badge fp-badge--warn">Excluded from Net Worth</span>
                                      )}
                                      {asOf && <span className="fp-kpi-sub">As of {asOf}</span>}
                                    </div>
                                  </div>

                                  <div className="fp-subacct-right">
                                    <div className="fp-subacct-totals">
                                      <strong>
                                        {formatDisplayMoney(acct.total_value_usd, acct.total_value_eur, currency, fx)}
                                      </strong>
                                      <span className="fp-kpi-sub">
                                        Cash: {formatNativeAmount(acct.cash_balance_local, acct.currency, 2)}
                                      </span>
                                    </div>
                                    <button
                                      ref={(el) => {
                                        editButtonRefs.current[acct.id] = el;
                                      }}
                                      type="button"
                                      className="fp-btn fp-btn--xs"
                                      disabled={editBlocked}
                                      title={editDisabledTitle}
                                      aria-label={`Edit account ${acct.effective_name}`}
                                      aria-expanded={isEditing}
                                      onClick={() => handleToggleEditAccount(acct.id)}
                                    >
                                      <Edit3 size={12} aria-hidden="true" /> Edit
                                    </button>
                                  </div>
                                </div>

                                {isEditing && canEdit && (
                                  <InlineAccountEditForm
                                    key={acct.id}
                                    account={acct}
                                    availableInstitutions={availableInstitutions}
                                    currency={currency}
                                    canEdit={canEdit}
                                    isSaving={savingAccountId === acct.id}
                                    onSave={(req) => handleSaveAccount(req, acct)}
                                    onCancel={() => handleCancelEdit(acct.id)}
                                  />
                                )}

                                {holdings.length > 0 ? (
                                  <>
                                    {holdingsFiltered && (
                                      <div className="fp-kpi-sub">
                                        Showing {holdings.length} of {acct.holdings.length} matching holdings
                                      </div>
                                    )}
                                    <div className="fp-table-wrap">
                                      <table className="fp-table" aria-label={`Holdings in ${acct.effective_name}`}>
                                        <thead>
                                          <tr>
                                            <th scope="col">Ticker</th>
                                            <th scope="col">Security</th>
                                            <th scope="col">Category</th>
                                            <th scope="col" className="num">
                                              Qty
                                            </th>
                                            <th scope="col" className="num">
                                              Price
                                            </th>
                                            <th scope="col" className="num">
                                              Value ({currency})
                                            </th>
                                            <th scope="col" className="num">
                                              % Acct
                                            </th>
                                            <th scope="col" className="num">
                                              % Port
                                            </th>
                                            <th scope="col" className="num">
                                              Unrealized P&amp;L
                                            </th>
                                          </tr>
                                        </thead>
                                        <tbody>
                                          {holdings.map((h) => {
                                            const gainDisplay =
                                              h.unrealized_gain_usd !== null
                                                ? formatMoney(h.unrealized_gain_usd, currency, fx)
                                                : null;
                                            const gainClass =
                                              h.unrealized_gain_usd === null
                                                ? 'fp-muted'
                                                : h.unrealized_gain_usd >= 0
                                                  ? 'fp-pos'
                                                  : 'fp-neg';
                                            return (
                                              <tr key={`${acct.id}-${h.normalized_ticker}-${h.ticker}-${h.currency}`}>
                                                <td>
                                                  <strong>{h.ticker}</strong>
                                                </td>
                                                <td className="fp-cell-wrap">{h.name}</td>
                                                <td>
                                                  <InlineHoldingCategoryCell
                                                    ticker={h.ticker}
                                                    normalizedTicker={h.normalized_ticker}
                                                    category={h.asset_category}
                                                    categoryLocked={Boolean(h.category_locked)}
                                                    availableCategories={mergedCategories}
                                                    canEdit={canEdit}
                                                    busy={
                                                      busyReclassify ||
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
                                                <td className="num">{formatQty(h.quantity)}</td>
                                                <td className="num">
                                                  {formatNativeAmount(h.market_price_local, h.currency, 2)}
                                                </td>
                                                <td className="num">
                                                  <strong>
                                                    {formatDisplayMoney(
                                                      h.market_value_usd,
                                                      h.market_value_eur,
                                                      currency,
                                                      fx,
                                                    )}
                                                  </strong>
                                                </td>
                                                <td className="num">{formatPct(h.account_weight_pct, 1)}</td>
                                                <td className="num">{formatPct(h.portfolio_weight_pct, 1)}</td>
                                                <td className={`num ${gainClass}`}>
                                                  {gainDisplay !== null ? (
                                                    <>
                                                      {h.unrealized_gain_usd !== null && h.unrealized_gain_usd > 0
                                                        ? `+${gainDisplay}`
                                                        : gainDisplay}{' '}
                                                      {h.unrealized_gain_pct !== null
                                                        ? `(${formatPct(h.unrealized_gain_pct, 1, true)})`
                                                        : ''}
                                                    </>
                                                  ) : (
                                                    '—'
                                                  )}
                                                </td>
                                              </tr>
                                            );
                                          })}
                                        </tbody>
                                      </table>
                                    </div>
                                    <div className="fp-subacct-footer">
                                      <span>
                                        Holdings{' '}
                                        <strong>
                                          {formatDisplayMoney(
                                            acct.holdings_value_usd,
                                            acct.holdings_value_eur,
                                            currency,
                                            fx,
                                          )}
                                        </strong>{' '}
                                        + Cash{' '}
                                        <strong>
                                          {formatDisplayMoney(
                                            acct.cash_balance_usd,
                                            acct.cash_balance_eur,
                                            currency,
                                            fx,
                                          )}
                                        </strong>{' '}
                                        = Account Total{' '}
                                        <strong>
                                          {formatDisplayMoney(
                                            acct.total_value_usd,
                                            acct.total_value_eur,
                                            currency,
                                            fx,
                                          )}
                                        </strong>
                                      </span>
                                    </div>
                                  </>
                                ) : (
                                  <div className="fp-kpi-sub">
                                    Cash-only brokerage balance:{' '}
                                    {formatNativeAmount(acct.cash_balance_local, acct.currency, 2)} (
                                    {formatDisplayMoney(acct.cash_balance_usd, acct.cash_balance_eur, currency, fx)}) •
                                    No open security holdings.
                                  </div>
                                )}
                              </div>
                            );
                          })
                        )}
                      </div>
                    )}
                    </article>
                  );
                })}
              </section>
            ) : null,
          )}

          {filteredBanks.length > 0 && (
            <section
              className="fp-accounts-section"
              aria-label={groupFilter === 'debt' ? 'Debt Accounts' : 'Banks and Cash'}
            >
              <div className="fp-section-bar">
                <h2 className="fp-section-heading">
                  {groupFilter === 'debt' ? (
                    <CreditCard size={14} aria-hidden="true" />
                  ) : (
                    <Landmark size={14} aria-hidden="true" />
                  )}{' '}
                  {groupFilter === 'debt' ? 'Credit Cards & Loans' : 'Banks & Cash'} ({filteredBanks.length})
                </h2>
                <span className="fp-kpi-sub">
                  {groupFilter === 'debt'
                    ? `Total Debt ${formatMoney(banksSectionTotalUsd, currency, fx)}`
                    : `Gross Cash ${formatMoney(banksSectionTotalUsd, currency, fx)}`}
                </span>
              </div>

              {filteredBanks.map(({ inst, accounts }) => {
                const cardKey = `bank:${inst.institution_id}`;
                const expanded = isCardExpanded(cardKey);
                const bodyId = `fp-inst-body-bank-${inst.institution_id}`;
                const totalCashAccountsInInst = inst.accounts.filter((a) => a.account_group === 'bank').length;
                const banksSubsetFiltered =
                  groupFilter === 'banks' && accounts.length !== totalCashAccountsInInst;
                const narrowed = groupFilter !== 'all' || accounts.length !== inst.accounts.length;
                const visibleDebtUsd = accounts.reduce(
                  (s, a) =>
                    countsInNetWorth(a) && a.account_group === 'debt' ? s + Math.abs(a.cash_balance_usd) : s,
                  0,
                );
                const visibleGrossCashUsd = accounts.reduce(
                  (s, a) => (countsInNetWorth(a) && a.account_group === 'bank' ? s + a.total_value_usd : s),
                  0,
                );
                const visibleNetUsd = visibleGrossCashUsd - visibleDebtUsd;
                const cardCurrencies = narrowed ? computeVisibleCurrencyTotals(accounts) : inst.currencies;
                const cardAccountIds = accounts.map((a) => a.id);
                const editingBankAcct =
                  canEdit && editingAccountId ? (accounts.find((a) => a.id === editingAccountId) ?? null) : null;

                const headerCountLabel =
                  groupFilter === 'debt'
                    ? `${accounts.length} debt acct${accounts.length === 1 ? '' : 's'}`
                    : groupFilter === 'banks'
                      ? banksSubsetFiltered
                        ? `${accounts.length} of ${totalCashAccountsInInst} bank accts`
                        : `${accounts.length} bank acct${accounts.length === 1 ? '' : 's'}`
                      : accounts.length !== inst.accounts.length
                        ? `${accounts.length} of ${inst.accounts_count} accts`
                        : `${inst.accounts_count} acct${inst.accounts_count === 1 ? '' : 's'}`;

                const headerAmountText =
                  groupFilter === 'debt'
                    ? formatMoney(visibleDebtUsd, currency, fx)
                    : groupFilter === 'banks'
                      ? formatMoney(visibleGrossCashUsd, currency, fx)
                      : narrowed
                        ? formatMoney(visibleNetUsd, currency, fx)
                        : formatDisplayMoney(inst.net_usd, inst.net_eur, currency, fx);

                const headerSubText =
                  groupFilter === 'debt'
                    ? 'Debt'
                    : groupFilter === 'banks'
                      ? banksSubsetFiltered
                        ? 'Filtered subtotal'
                        : `${formatPct(inst.share_of_cash_pct, 1)} of Cash`
                      : narrowed
                        ? 'Filtered subtotal'
                        : `${formatPct(inst.share_of_cash_pct, 1)} of Cash${
                            inst.debt_usd > 0 ? ` • Debt ${formatMoney(inst.debt_usd, currency, fx)}` : ''
                          }`;

                return (
                  <article key={cardKey} className="fp-card fp-inst-card" data-institution-id={inst.institution_id}>
                    <button
                      type="button"
                      className="fp-inst-header"
                      aria-expanded={expanded}
                      aria-controls={expanded ? bodyId : undefined}
                      onClick={() => toggleCard(cardKey, cardAccountIds)}
                    >
                      <span className="fp-inst-header-left">
                        {expanded ? (
                          <ChevronDown size={15} aria-hidden="true" />
                        ) : (
                          <ChevronRight size={15} aria-hidden="true" />
                        )}
                        <Building2 size={14} aria-hidden="true" className="fp-muted" />
                        <span className="fp-inst-name">{inst.name}</span>
                        <span className="fp-badge">{inst.country_group}</span>
                        {renderFreshnessBadge(inst.is_fresh_24h, inst.last_synced_at, inst.last_sync_status)}
                        <span className="fp-kpi-sub">{headerCountLabel}</span>
                        <span className="fp-inst-ccys">{renderCurrencyPills(cardCurrencies)}</span>
                      </span>
                      <span className="fp-inst-header-right">
                        <strong className="fp-inst-total">{headerAmountText}</strong>
                        <span className="fp-kpi-sub">{headerSubText}</span>
                      </span>
                    </button>

                    {expanded && (
                      <div id={bodyId} className="fp-inst-body">
                        {accounts.length === 0 ? (
                          <div className="fp-subacct fp-subacct--empty">
                            <p className="fp-muted" style={{ margin: 0 }}>
                              No accounts synced yet for {inst.name}. Connect or import a statement in Connections.
                            </p>
                            <div>
                              <button type="button" className="fp-btn fp-btn--xs" onClick={onOpenConnections}>
                                Open Connections
                              </button>
                            </div>
                          </div>
                        ) : (
                          <>
                            <div className="fp-table-wrap">
                              <table className="fp-table" aria-label={`Accounts at ${inst.name}`}>
                                <thead>
                                  <tr>
                                    <th scope="col">Account</th>
                                    <th scope="col">Type</th>
                                    <th scope="col" className="num">
                                      Native Balance
                                    </th>
                                    <th scope="col" className="num">
                                      Value ({currency})
                                    </th>
                                    <th scope="col">As Of</th>
                                    <th scope="col">Status</th>
                                    <th scope="col">Action</th>
                                  </tr>
                                </thead>
                                <tbody>
                                  {accounts.map((acct) => {
                                    const isEditing = editingAccountId === acct.id;
                                    const showRawSyncedName =
                                      Boolean(acct.display_name?.trim()) &&
                                      acct.display_name?.trim() !== acct.name.trim();
                                    const showSuffix =
                                      Boolean(acct.account_suffix) &&
                                      !acct.effective_name.includes(acct.account_suffix || '');
                                    const isInactive =
                                      acct.excluded_from_net_worth_reason === 'inactive' || !acct.active;

                                    return (
                                      <tr key={acct.id} data-account-id={acct.id}>
                                        <td className="fp-cell-wrap">
                                          <div className="fp-bank-acct-cell">
                                            <strong>{acct.effective_name}</strong>
                                            {showSuffix && (
                                              <span className="fp-badge">{acct.account_suffix}</span>
                                            )}
                                            {acct.holdings_count > 0 && (
                                              <span className="fp-badge">
                                                + {acct.holdings_count} holding
                                                {acct.holdings_count === 1 ? '' : 's'}
                                              </span>
                                            )}
                                            {showRawSyncedName && (
                                              <span className="fp-kpi-sub">Synced: {acct.name}</span>
                                            )}
                                          </div>
                                        </td>
                                        <td>
                                          <span className="fp-badge">{formatAccountTypeLabel(acct.account_type)}</span>
                                        </td>
                                        <td className="num">
                                          {formatNativeAmount(acct.cash_balance_local, acct.currency, 2)}
                                        </td>
                                        <td className="num">
                                          <strong>
                                            {formatDisplayMoney(
                                              acct.total_value_usd,
                                              acct.total_value_eur,
                                              currency,
                                              fx,
                                            )}
                                          </strong>
                                        </td>
                                        <td>{acct.balance_as_of || '—'}</td>
                                        <td>
                                          <div className="fp-subacct-badges">
                                            {isInactive ? (
                                              <span className="fp-badge fp-badge--warn">Inactive</span>
                                            ) : acct.excluded_from_net_worth_reason === 'shadow_duplicate' ? (
                                              <span className="fp-badge fp-badge--warn">Shadow Duplicate</span>
                                            ) : acct.excluded_from_net_worth_reason === 'excluded_by_user' ||
                                              !acct.include_in_net_worth ? (
                                              <span className="fp-badge fp-badge--warn">Excluded</span>
                                            ) : (
                                              <span className="fp-badge fp-badge--ok">In Net Worth</span>
                                            )}
                                            {(acct.account_type_locked || acct.institution_locked) && (
                                              <span
                                                className="fp-badge"
                                                title="User override preserved across automated syncs"
                                              >
                                                <Lock size={10} aria-hidden="true" /> Locked
                                              </span>
                                            )}
                                          </div>
                                        </td>
                                        <td>
                                          <button
                                            ref={(el) => {
                                              editButtonRefs.current[acct.id] = el;
                                            }}
                                            type="button"
                                            className="fp-btn fp-btn--xs"
                                            disabled={editBlocked}
                                            title={editDisabledTitle}
                                            aria-label={`Edit account ${acct.effective_name}`}
                                            aria-expanded={isEditing}
                                            onClick={() => handleToggleEditAccount(acct.id)}
                                          >
                                            <Edit3 size={12} aria-hidden="true" /> Edit
                                          </button>
                                        </td>
                                      </tr>
                                    );
                                  })}
                                </tbody>
                              </table>
                            </div>

                            {editingBankAcct && (
                              <InlineAccountEditForm
                                key={editingBankAcct.id}
                                account={editingBankAcct}
                                availableInstitutions={availableInstitutions}
                                currency={currency}
                                canEdit={canEdit}
                                isSaving={savingAccountId === editingBankAcct.id}
                                onSave={(req) => handleSaveAccount(req, editingBankAcct)}
                                onCancel={() => handleCancelEdit(editingBankAcct.id)}
                              />
                            )}
                          </>
                        )}
                      </div>
                    )}
                  </article>
                );
              })}
            </section>
          )}
        </>
      )}
    </>
  );
};
