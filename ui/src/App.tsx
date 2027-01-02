import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  App as McpApp,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import {
  AlertTriangle,
  Building2,
  Compass,
  Landmark,
  LineChart,
  PieChart,
  Plug,
  Receipt,
  RefreshCw,
  Scale,
  Settings,
  ShieldCheck,
  Wallet,
} from 'lucide-react';
import { AccountsTab } from './components/AccountsTab';
import { AllocationTab } from './components/AllocationTab';
import { AnalystTab } from './components/AnalystTab';
import { ConnectionsTab } from './components/ConnectionsTab';
import { ErrorBoundary } from './components/common/ErrorBoundary';
import { HeadlineTotals, InlineSummaryCard } from './components/InlineSummaryCard';
import { OverviewTab } from './components/OverviewTab';
import { PlanningTab } from './components/PlanningTab';
import { RealEstateTab } from './components/RealEstateTab';
import { ProfileSaveSection, SettingsDialog } from './components/SettingsDialog';
import { SpendingTab } from './components/SpendingTab';
import { SyncStatusDrawer } from './components/SyncStatusDrawer';
import { TaxTab } from './components/TaxTab';
import {
  buildAnalystFiltersArg,
  buildTaxFiltersArg,
  buildSpendingFiltersArg,
  extractStandardBenchmarks,
  EXPECTED_TAB_KEYS,
  TAB_LABELS,
  isPlainObject,
  isTabId,
  getMissingTabKeys,
  buildIncompletePayloadMessage,
  extractStructured,
  extractMissingServerTool,
  buildStaleServerMessage,
  detectStaleServerPayload,
} from './lib/dashboardContract';
import { useSyncSession } from './hooks/useSyncSession';
import { errMsg } from './lib/format';
import { DEFAULT_HOST_LAYOUT, HostLayout, resolveHostLayout } from './lib/hostLayout';
import {
  AccountUpdateRequest,
  AccountsGroupFilter,
  AccountsOverviewReport,
  AccumulationPlanReport,
  AllocationTargetInput,
  AnalystTabFilters,
  CURRENCY_META,
  ConnectionsPayload,
  CurrencyCode,
  DrawdownSimulationReport,
  HostBridge,
  ImportTickerCategoriesRequest,
  ImportTickerCategoriesResult,
  NetWorthSummary,
  PlanningTabFilters,
  PluginUpdateStatus,
  PortfolioPerformance,
  RealEstateSummaryReport,
  RebalancingPlan,
  ReclassifyHoldingsResult,
  SetTickerCategoryRequest,
  SetTickerCategoryResult,
  SettingsSectionId,
  SpendingAnalysisReport,
  SpendingTabFilters,
  TabId,
  TaxLossHarvestingReport,
  TaxPlanSimulation,
  TaxTabFilters,
  TickerCategoryMapping,
  UserProfileConfig,
  isCurrencyCode,
  isSafeHttpUrl,
} from './types';
export { isSafeHttpUrl } from './types';
export {
  isTabId,
  getMissingTabKeys,
  buildIncompletePayloadMessage,
  extractStructured,
  EXPECTED_SERVER_API_VERSION,
  REQUIRED_APP_TOOLS,
  RESTART_SERVER_GUIDANCE,
  extractMissingServerTool,
  buildStaleServerMessage,
  detectStaleServerPayload,
} from './lib/dashboardContract';

interface AppProps {
  /** Optional injected bridge for unit testing without an iframe host. */
  testBridge?: HostBridge;
  initialState?: {
    active_tab?: TabId;
    currency?: CurrencyCode;
    data_mode?: 'demo' | 'live';
    plugin_version?: string;
    plugin_update?: PluginUpdateStatus | null;
    net_worth?: NetWorthSummary;
    accounts_overview?: AccountsOverviewReport;
    rebalancing?: RebalancingPlan;
    ticker_categories?: TickerCategoryMapping[];
    available_categories?: string[];
    connections?: ConnectionsPayload;
    analyst?: PortfolioPerformance;
    tlh?: TaxLossHarvestingReport;
    tax_plan?: TaxPlanSimulation;
    spending?: SpendingAnalysisReport;
    real_estate?: RealEstateSummaryReport;
    accumulation?: AccumulationPlanReport;
    drawdown?: DrawdownSimulationReport;
    profile?: UserProfileConfig;
  };
}

const TABS: Array<{ id: TabId; label: string; icon: React.ReactNode }> = [
  { id: 'overview', label: TAB_LABELS.overview, icon: <Landmark size={13} aria-hidden="true" /> },
  { id: 'accounts', label: TAB_LABELS.accounts, icon: <Wallet size={13} aria-hidden="true" /> },
  { id: 'allocation', label: TAB_LABELS.allocation, icon: <PieChart size={13} aria-hidden="true" /> },
  { id: 'connections', label: TAB_LABELS.connections, icon: <Plug size={13} aria-hidden="true" /> },
  { id: 'analyst', label: TAB_LABELS.analyst, icon: <LineChart size={13} aria-hidden="true" /> },
  { id: 'tax', label: TAB_LABELS.tax, icon: <Scale size={13} aria-hidden="true" /> },
  { id: 'spending', label: TAB_LABELS.spending, icon: <Receipt size={13} aria-hidden="true" /> },
  { id: 'real_estate', label: TAB_LABELS.real_estate, icon: <Building2 size={13} aria-hidden="true" /> },
  { id: 'planning', label: TAB_LABELS.planning, icon: <Compass size={13} aria-hidden="true" /> },
];

function normalizeVersionLabel(v: string | null | undefined): string {
  return typeof v === 'string' ? v.trim().replace(/^v/i, '') : '';
}

function formatClockTime(d: Date): string {
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

interface ErrorBannerState {
  message: string;
  source: 'payload' | 'action' | 'connection';
  tab?: TabId;
  retryAction?: () => Promise<unknown>;
  retryLabel?: string;
}

interface StaleServerNoticeState {
  message: string;
  missingTool?: string;
}

/** What a mutation handler captured before its server call; see `beginMutation`. */
interface MutationToken {
  startMode: 'demo' | 'live';
  reqCurrency: CurrencyCode;
  seq: number;
}

/**
 * How to treat a mutation response: `dropped` (unmounted or the data mode changed: ignore it),
 * `stale` (a newer request, currency or extra condition superseded it: refetch instead), or
 * `current` (apply it).
 */
type MutationOutcome = 'dropped' | 'stale' | 'current';

const DEFAULT_ANALYST_FILTERS: AnalystTabFilters = {
  timeframe: '1Y',
  benchmarks: ['^GSPC', '^NDX'],
  risk_free_rate: 0.04,
  primary_benchmark: null,
  custom_benchmark: null,
};

const DEFAULT_TAX_FILTERS: TaxTabFilters = {
  min_loss_usd: 500,
  min_loss_pct: 5,
  tax_residency_pack: '',
  roth_conversion_usd: 0,
  gain_harvest_target_usd: 0,
};

const DEFAULT_PLANNING_FILTERS: PlanningTabFilters = {
  mode: 'accumulation',
  monthly_surplus_usd: 3500,
  horizon_years: 10,
  extra_mortgage_usd: 0,
  retirement_age: 55,
  life_expectancy: 92,
  annual_spend: 90000,
  annual_spend_currency: 'USD',
  strategy: 'guardrails',
  runs: 2000,
  fx_stress_pct: 0,
};

export const App: React.FC<AppProps> = ({ testBridge, initialState }) => {
  const [activeTab, setActiveTab] = useState<TabId>(initialState?.active_tab || 'overview');
  const [currency, setCurrency] = useState<CurrencyCode>(initialState?.currency || 'USD');
  const [dataMode, setDataMode] = useState<'demo' | 'live'>(initialState?.data_mode || 'live');
  const [serverPluginVersion, setServerPluginVersion] = useState<string | null>(
    initialState?.plugin_version?.trim() || null,
  );
  const [pluginUpdate, setPluginUpdate] = useState<PluginUpdateStatus | null>(
    initialState?.plugin_update ?? initialState?.connections?.plugin_update ?? null,
  );
  const [netWorth, setNetWorth] = useState<NetWorthSummary | null>(initialState?.net_worth || null);
  const [accountsOverview, setAccountsOverview] = useState<AccountsOverviewReport | null>(
    initialState?.accounts_overview || null,
  );
  const [accountsFocusInstitutionId, setAccountsFocusInstitutionId] = useState<string | null>(null);
  const [accountsFocusGroup, setAccountsFocusGroup] = useState<AccountsGroupFilter>('all');
  const [accountsFocusNonce, setAccountsFocusNonce] = useState<number>(0);
  const [rebalancing, setRebalancing] = useState<RebalancingPlan | null>(initialState?.rebalancing || null);
  const [tickerCategories, setTickerCategories] = useState<TickerCategoryMapping[]>(
    initialState?.ticker_categories || [],
  );
  const [availableCategories, setAvailableCategories] = useState<string[]>(
    initialState?.available_categories ||
      initialState?.accounts_overview?.available_categories ||
      initialState?.rebalancing?.available_categories ||
      [],
  );
  const [connections, setConnections] = useState<ConnectionsPayload | null>(initialState?.connections || null);
  const [analyst, setAnalyst] = useState<PortfolioPerformance | null>(initialState?.analyst || null);
  const [tlh, setTlh] = useState<TaxLossHarvestingReport | null>(initialState?.tlh || null);
  const [taxPlan, setTaxPlan] = useState<TaxPlanSimulation | null>(initialState?.tax_plan || null);
  const [spending, setSpending] = useState<SpendingAnalysisReport | null>(initialState?.spending || null);
  const [realEstate, setRealEstate] = useState<RealEstateSummaryReport | null>(
    initialState?.real_estate || null,
  );
  const [realEstatePeriod, setRealEstatePeriod] = useState<string>(
    initialState?.real_estate?.period || 'TTM',
  );
  const [accumulation, setAccumulation] = useState<AccumulationPlanReport | null>(
    initialState?.accumulation || null,
  );
  const [drawdown, setDrawdown] = useState<DrawdownSimulationReport | null>(
    initialState?.drawdown || null,
  );
  const [profile, setProfile] = useState<UserProfileConfig | null>(initialState?.profile || null);
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [settingsSection, setSettingsSection] = useState<SettingsSectionId>('general');
  const [allocationFilters, setAllocationFilters] = useState<{
    contribution_usd: number;
    mode: RebalancingPlan['mode'];
  }>({
    contribution_usd: initialState?.rebalancing?.contribution_usd ?? 0,
    mode: initialState?.rebalancing?.mode ?? 'cash_only',
  });
  const [analystFilters, setAnalystFilters] = useState<AnalystTabFilters>(() => {
    const initBench = extractStandardBenchmarks(initialState?.analyst?.benchmarks);
    const initRf =
      typeof initialState?.analyst?.risk_free_rate_pct === 'number' &&
      Number.isFinite(initialState.analyst.risk_free_rate_pct)
        ? initialState.analyst.risk_free_rate_pct / 100
        : 0.04;
    return {
      timeframe: initialState?.analyst?.timeframe ?? '1Y',
      benchmarks: initBench.length > 0 ? initBench : ['^GSPC', '^NDX'],
      risk_free_rate: initRf,
      primary_benchmark: initialState?.analyst?.primary_benchmark?.trim().toUpperCase() || null,
      custom_benchmark: null,
    };
  });
  const analystFiltersRef = useRef<AnalystTabFilters>(analystFilters);
  const analystFilterSeqRef = useRef(0);
  const [taxFilters, setTaxFilters] = useState<TaxTabFilters>(() => ({
    min_loss_usd: initialState?.tlh?.min_loss_usd ?? 500,
    min_loss_pct: initialState?.tlh?.min_loss_pct ?? 5,
    tax_residency_pack:
      initialState?.tlh?.tax_residency_pack ?? initialState?.tax_plan?.tax_residency_pack ?? '',
    roth_conversion_usd:
      initialState?.tax_plan?.roth_conversion_plan?.requested_conversion_usd ?? 0,
    gain_harvest_target_usd: 0,
  }));
  const taxFiltersRef = useRef<TaxTabFilters>(taxFilters);
  const committedTaxFiltersRef = useRef<TaxTabFilters>(taxFilters);
  const taxFilterSeqRef = useRef(0);
  const [spendingFilters, setSpendingFilters] = useState<SpendingTabFilters>(() => {
    const initCat =
      typeof initialState?.spending?.active_category_filter === 'string' &&
      initialState.spending.active_category_filter.trim()
        ? initialState.spending.active_category_filter.trim()
        : undefined;
    return {
      window: '90D',
      include_pending: initialState?.spending?.include_pending ?? false,
      ...(initCat ? { category: initCat } : {}),
    };
  });
  const [planningFilters, setPlanningFilters] = useState<PlanningTabFilters>({
    mode: 'accumulation',
    monthly_surplus_usd:
      typeof initialState?.accumulation?.inputs?.monthly_surplus_usd === 'number'
        ? initialState.accumulation.inputs.monthly_surplus_usd
        : 3500,
    horizon_years:
      typeof initialState?.accumulation?.inputs?.horizon_years === 'number'
        ? initialState.accumulation.inputs.horizon_years
        : 10,
    extra_mortgage_usd:
      typeof initialState?.accumulation?.inputs?.extra_mortgage_usd === 'number'
        ? initialState.accumulation.inputs.extra_mortgage_usd
        : 0,
    retirement_age:
      typeof initialState?.drawdown?.inputs?.retirement_age === 'number'
        ? initialState.drawdown.inputs.retirement_age
        : 55,
    life_expectancy:
      typeof initialState?.drawdown?.inputs?.life_expectancy === 'number'
        ? initialState.drawdown.inputs.life_expectancy
        : 92,
    annual_spend:
      typeof initialState?.drawdown?.inputs?.annual_spend === 'number'
        ? initialState.drawdown.inputs.annual_spend
        : 90000,
    annual_spend_currency: isCurrencyCode(initialState?.drawdown?.inputs?.annual_spend_currency)
      ? initialState.drawdown.inputs.annual_spend_currency
      : 'USD',
    strategy:
      initialState?.drawdown?.inputs?.strategy === 'fixed_real' ||
      initialState?.drawdown?.inputs?.strategy === 'guardrails' ||
      initialState?.drawdown?.inputs?.strategy === 'vpw'
        ? initialState.drawdown.inputs.strategy
        : 'guardrails',
    runs:
      typeof initialState?.drawdown?.inputs?.runs === 'number'
        ? initialState.drawdown.inputs.runs
        : 2000,
    fx_stress_pct:
      typeof initialState?.drawdown?.inputs?.fx_stress_pct === 'number'
        ? initialState.drawdown.inputs.fx_stress_pct
        : 0,
  });
  const [canMessage, setCanMessage] = useState<boolean>(testBridge?.canMessage ?? false);
  const [canUpdateContext, setCanUpdateContext] = useState<boolean>(testBridge?.canUpdateContext ?? false);
  const [canOpenLinks, setCanOpenLinks] = useState<boolean>(testBridge?.canOpenLinks ?? false);
  const [canCallServerTools, setCanCallServerTools] = useState<boolean>(Boolean(testBridge));
  const [connected, setConnected] = useState<boolean>(Boolean(testBridge));
  const [hostLayout, setHostLayout] = useState<HostLayout>(DEFAULT_HOST_LAYOUT);
  const hostLayoutRef = useRef<HostLayout>(DEFAULT_HOST_LAYOUT);
  const layoutSeqRef = useRef<number>(0);
  const grantedDisplayModeRef = useRef<'fullscreen' | null>(null);
  const [expandDeclined, setExpandDeclined] = useState<boolean>(false);
  const [isExpanding, setIsExpanding] = useState<boolean>(false);
  const expandingRef = useRef<boolean>(false);
  const applyHostLayout = useCallback((next: HostLayout) => {
    hostLayoutRef.current = next;
    setHostLayout(next);
  }, []);
  const [leanHeadline, setLeanHeadline] = useState<{ mode: 'demo' | 'live'; headline: HeadlineTotals } | null>(null);
  const [errorBanner, setErrorBanner] = useState<ErrorBannerState | null>(null);
  const [staleServerNotice, setStaleServerNotice] = useState<StaleServerNoticeState | null>(null);
  const [profileReloadWarning, setProfileReloadWarning] = useState<string | null>(null);
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);
  const [dataModeResetSeq, setDataModeResetSeq] = useState<number>(0);
  const [modeSwitching, setModeSwitching] = useState<boolean>(false);
  const [lastRefreshedAtByTab, setLastRefreshedAtByTab] = useState<Partial<Record<TabId, string>>>({});

  const refreshDescId = useId();
  const refreshButtonRef = useRef<HTMLButtonElement | null>(null);
  const tabButtonRefs = useRef<(HTMLButtonElement | null)[]>([]);
  const appRef = useRef<McpApp | null>(null);
  const mountedRef = useRef<boolean>(true);
  const requestSeqRef = useRef<number>(0);
  const refreshReqIdRef = useRef<number | null>(null);
  const isRefreshingRef = useRef<boolean>(false);
  const staleServerNoticeRef = useRef<StaleServerNoticeState | null>(null);
  const staleNoticeDismissedRef = useRef<boolean>(false);
  const activeTabRef = useRef<TabId>(activeTab);
  const currencyRef = useRef<CurrencyCode>(currency);
  const dataModeRef = useRef<'demo' | 'live'>(dataMode);
  const modeSwitchingRef = useRef<boolean>(false);
  const connectionsRef = useRef<ConnectionsPayload | null>(connections);
  const currencyInitializedRef = useRef<boolean>(Boolean(initialState?.currency));
  const connectedRef = useRef<boolean>(Boolean(testBridge));
  const serverToolsAvailableRef = useRef<boolean>(Boolean(testBridge));
  const planningUserEditedRef = useRef<boolean>(false);
  const planningFilterSeqRef = useRef<number>(0);
  const receivedToolResultRef = useRef<boolean>(
    Boolean(
      initialState?.net_worth ||
        initialState?.accounts_overview ||
        initialState?.rebalancing ||
        initialState?.connections ||
        initialState?.analyst ||
        initialState?.tlh ||
        initialState?.tax_plan ||
        initialState?.spending ||
        initialState?.real_estate ||
        initialState?.accumulation ||
        initialState?.drawdown,
    ),
  );
  const fetchTabStateRef = useRef<
    (
      tab: TabId,
      ccy: CurrencyCode | null,
      filters?: Record<string, unknown>,
      options?: { manualRefresh?: boolean; rethrowOnError?: boolean; onRetry?: () => Promise<unknown> },
    ) => Promise<boolean>
  >(async () => false);
  const spendingFiltersRef = useRef<SpendingTabFilters>(spendingFilters);
  const spendingFilterSeqRef = useRef<number>(0);
  const realEstatePeriodRef = useRef<string>(realEstatePeriod);
  const realEstatePeriodSeqRef = useRef<number>(0);
  const allocationFiltersRef = useRef(allocationFilters);

  activeTabRef.current = activeTab;
  currencyRef.current = currency;
  spendingFiltersRef.current = spendingFilters;
  realEstatePeriodRef.current = realEstatePeriod;
  allocationFiltersRef.current = allocationFilters;
  dataModeRef.current = dataMode;
  connectionsRef.current = connections;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  /** Drops the Spending category filter for a mode change, keeping the window and pending toggle. */
  const resetSpendingFilters = useCallback(
    (windowOverride?: SpendingTabFilters['window']): SpendingTabFilters => {
      const clearedSpending: SpendingTabFilters = {
        window: windowOverride ?? spendingFiltersRef.current.window,
        include_pending: spendingFiltersRef.current.include_pending,
      };
      spendingFilterSeqRef.current += 1;
      spendingFiltersRef.current = clearedSpending;
      setSpendingFilters(clearedSpending);
      return clearedSpending;
    },
    [],
  );

  /** Returns Real Estate to the default TTM period and drops the loaded summary. */
  const resetRealEstate = useCallback(() => {
    realEstatePeriodSeqRef.current += 1;
    realEstatePeriodRef.current = 'TTM';
    setRealEstatePeriod('TTM');
    setRealEstate(null);
  }, []);

  /** Returns the Allocation simulator to a zero cash-only contribution. */
  const resetAllocationFilters = useCallback(() => {
    const clearedAllocation: { contribution_usd: number; mode: RebalancingPlan['mode'] } = {
      contribution_usd: 0,
      mode: 'cash_only',
    };
    allocationFiltersRef.current = clearedAllocation;
    setAllocationFilters(clearedAllocation);
  }, []);

  /** Resets Tax & TLH filters to defaults and invalidates any in-flight tax filter request. */
  const resetTaxFilters = useCallback(() => {
    taxFilterSeqRef.current += 1;
    taxFiltersRef.current = DEFAULT_TAX_FILTERS;
    committedTaxFiltersRef.current = DEFAULT_TAX_FILTERS;
    setTaxFilters(DEFAULT_TAX_FILTERS);
  }, []);

  /** Resets Portfolio Analyst filters to defaults and invalidates any in-flight analyst filter request. */
  const resetAnalystFilters = useCallback(() => {
    analystFilterSeqRef.current += 1;
    analystFiltersRef.current = DEFAULT_ANALYST_FILTERS;
    setAnalystFilters(DEFAULT_ANALYST_FILTERS);
  }, []);

  const clearManualRefresh = useCallback(() => {
    refreshReqIdRef.current = null;
    isRefreshingRef.current = false;
    if (mountedRef.current) {
      setIsRefreshing(false);
    }
  }, []);

  /**
   * Shared start of every dashboard mutation handler: throws `unavailableMessage` unless the host
   * is connected with server tools, then claims a new request sequence, cancels any manual
   * refresh, and returns the mode/currency/sequence snapshot `mutationOutcome` checks later.
   */
  const beginMutation = useCallback(
    (unavailableMessage: string, currencyOverride?: CurrencyCode): MutationToken => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error(unavailableMessage);
      }
      const startMode = dataModeRef.current;
      const reqCurrency = currencyOverride ?? currencyRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();
      return { startMode, reqCurrency, seq };
    },
    [clearManualRefresh],
  );

  const mutationOutcome = useCallback((token: MutationToken, extraStale = false): MutationOutcome => {
    if (!mountedRef.current || dataModeRef.current !== token.startMode) return 'dropped';
    if (token.seq !== requestSeqRef.current || currencyRef.current !== token.reqCurrency || extraStale) {
      return 'stale';
    }
    return 'current';
  }, []);

  /** After a stale mutation response, reload the active tab if it shows data the mutation touched. */
  const refetchActiveTabIf = useCallback((tabs: readonly TabId[]) => {
    if (tabs.includes(activeTabRef.current)) {
      void fetchTabStateRef.current(activeTabRef.current, currencyRef.current);
    }
  }, []);

  const updateStaleServerNotice = useCallback((next: StaleServerNoticeState | null) => {
    staleServerNoticeRef.current = next;
    if (mountedRef.current) {
      setStaleServerNotice(next);
    }
  }, []);

  const markTabLoaded = useCallback((tab: TabId) => {
    const now = formatClockTime(new Date());
    if (mountedRef.current) {
      setLastRefreshedAtByTab((prev) => ({ ...prev, [tab]: now }));
    }
  }, []);

  const evaluateServerStatus = useCallback(
    (data: Record<string, unknown>, source: 'dashboard_state' | 'tool_result') => {
      const status = detectStaleServerPayload(data, source);
      if (status === 'unknown') return;
      if (status === 'current') {
        const prev = staleServerNoticeRef.current;
        if (prev?.missingTool) {
          const tools = Array.isArray(data.server_app_tools) ? data.server_app_tools : null;
          if (!tools || !tools.includes(prev.missingTool)) {
            return;
          }
        }
        staleNoticeDismissedRef.current = false;
        if (prev !== null) {
          updateStaleServerNotice(null);
        }
        return;
      }
      if (!staleNoticeDismissedRef.current && !staleServerNoticeRef.current?.missingTool) {
        updateStaleServerNotice({ message: status });
      }
    },
    [updateStaleServerNotice],
  );

  const reportMissingToolIfDetected = useCallback(
    (err: unknown, attemptedTool: string): Error => {
      const missingTool = extractMissingServerTool(err, attemptedTool);
      const baseErr = err instanceof Error ? err : new Error(String(err));
      if (!missingTool) {
        return baseErr;
      }
      const staleMsg = buildStaleServerMessage(
        `Tool "${missingTool}" is not registered on the running MCP server (the UI bundle is newer than the server process).`,
      );
      if (mountedRef.current) {
        staleNoticeDismissedRef.current = false;
        updateStaleServerNotice({ message: staleMsg, missingTool });
      }
      return baseErr;
    },
    [updateStaleServerNotice],
  );

  const bridge: HostBridge = useMemo(() => {
    if (testBridge) {
      return {
        ...testBridge,
        callServerTool: async (name, args) => {
          try {
            return await testBridge.callServerTool(name, args);
          } catch (err) {
            throw reportMissingToolIfDetected(err, name);
          }
        },
        openLink: async (url) => {
          if (!isSafeHttpUrl(url)) {
            throw new Error(
              'Blocked unsafe external URL: only http:// and https:// URLs without credentials are allowed.',
            );
          }
          await testBridge.openLink(url);
        },
      };
    }
    return {
      canMessage,
      canUpdateContext,
      canOpenLinks,
      callServerTool: async (name, args) => {
        if (!appRef.current) throw new Error('Host not connected');
        try {
          const res = await appRef.current.callServerTool({ name, arguments: args });
          return extractStructured(res);
        } catch (err) {
          throw reportMissingToolIfDetected(err, name);
        }
      },
      sendMessage: async (text) => {
        if (!appRef.current || !canMessage) return;
        const res = await appRef.current.sendMessage({ role: 'user', content: [{ type: 'text', text }] });
        if (res && typeof res === 'object' && (res as { isError?: boolean }).isError) {
          throw new Error('Could not send message to conversation.');
        }
      },
      updateModelContext: async (text) => {
        if (!appRef.current || !canUpdateContext) return;
        await appRef.current.updateModelContext({ content: [{ type: 'text', text }] });
      },
      openLink: async (url) => {
        if (!appRef.current || !canOpenLinks) return;
        if (!isSafeHttpUrl(url)) {
          throw new Error('Blocked unsafe external URL: only http:// and https:// URLs without credentials are allowed.');
        }
        const res = await appRef.current.openLink({ url });
        if (res && typeof res === 'object' && (res as { isError?: boolean }).isError) {
          throw new Error(`Could not open external URL: ${url}`);
        }
      },
    };
  }, [testBridge, canMessage, canUpdateContext, canOpenLinks, reportMissingToolIfDetected]);

  const {
    syncSession,
    syncDrawerExpanded,
    setSyncDrawerExpanded,
    isSyncRequestPending,
    browserSyncPendingId,
    drawerBrowserSyncNotice,
    clearSyncSession,
    handleRunCountrySync,
    handleRunInstitutionSync,
    handleDismissSyncDrawer,
    handleStartBrowserSync,
    handleDrawerBrowserSync,
    browserSyncEligibleIds,
    institutionNames,
    institutionConnectors,
  } = useSyncSession({
    bridge,
    connections,
    mountedRef,
    connectedRef,
    serverToolsAvailableRef,
    dataModeRef,
    currencyRef,
    currencyInitializedRef,
    activeTabRef,
    connectionsRef,
    fetchTabStateRef,
    refreshButtonRef,
    setErrorBanner,
  });

  /** Drops state tied to the previous data mode so stale figures never leak across Demo <-> Live switches. */
  const clearModeScopedState = useCallback(
    (nextMode: 'demo' | 'live') => {
      dataModeRef.current = nextMode;
      planningUserEditedRef.current = false;
      planningFilterSeqRef.current += 1;
      clearSyncSession();
      setSettingsOpen(false);
      setProfile(null);
      setNetWorth(null);
      setLeanHeadline(null);
      setAccountsOverview(null);
      setAccountsFocusInstitutionId(null);
      setAccountsFocusGroup('all');
      setRebalancing(null);
      setTickerCategories([]);
      setAvailableCategories([]);
      setAnalyst(null);
      setTlh(null);
      setTaxPlan(null);
      setSpending(null);
      setAccumulation(null);
      setDrawdown(null);
      setPlanningFilters(DEFAULT_PLANNING_FILTERS);
      resetTaxFilters();
      resetAnalystFilters();
      resetAllocationFilters();
      setDataModeResetSeq((n) => n + 1);
    },
    [clearSyncSession, resetAllocationFilters, resetAnalystFilters, resetTaxFilters],
  );

  const applyPayload = useCallback(
    (data: Record<string, unknown>, source: 'dashboard_state' | 'tool_result' = 'dashboard_state') => {
      if (isTabId(data.active_tab)) {
        activeTabRef.current = data.active_tab;
        setActiveTab(data.active_tab);
      }
      if (isCurrencyCode(data.currency)) {
        currencyRef.current = data.currency;
        currencyInitializedRef.current = true;
        setCurrency(data.currency);
      }
      if (source === 'tool_result') {
        setAccountsFocusInstitutionId(null);
        setAccountsFocusGroup('all');
        setAccountsFocusNonce((n) => n + 1);
      }
      if (data.data_mode === 'demo' || data.data_mode === 'live') {
        if (data.data_mode !== dataModeRef.current) {
          clearModeScopedState(data.data_mode);
          resetSpendingFilters(source === 'tool_result' ? '90D' : undefined);
          resetRealEstate();
        }
        setDataMode(data.data_mode);
      }
      if (typeof data.plugin_version === 'string' && data.plugin_version.trim()) {
        setServerPluginVersion(data.plugin_version.trim());
      }
      if (isPlainObject(data.plugin_update)) {
        setPluginUpdate(data.plugin_update as unknown as PluginUpdateStatus);
      }
      if (isPlainObject(data.net_worth)) {
        setNetWorth(data.net_worth as unknown as NetWorthSummary);
        setLeanHeadline(null);
      }
      if (isPlainObject(data.accounts_overview)) {
        const acctOv = data.accounts_overview as unknown as AccountsOverviewReport;
        setAccountsOverview(acctOv);
        if (!Array.isArray(data.available_categories) && Array.isArray(acctOv.available_categories)) {
          setAvailableCategories(acctOv.available_categories.filter((c): c is string => typeof c === 'string'));
        }
      }
      if (isPlainObject(data.rebalancing)) {
        const r = data.rebalancing as unknown as RebalancingPlan;
        setRebalancing(r);
        const nextAlloc = { contribution_usd: r.contribution_usd, mode: r.mode };
        allocationFiltersRef.current = nextAlloc;
        setAllocationFilters(nextAlloc);
        if (!Array.isArray(data.available_categories) && Array.isArray(r.available_categories)) {
          setAvailableCategories(r.available_categories.filter((c): c is string => typeof c === 'string'));
        }
      }
      if (Array.isArray(data.ticker_categories)) {
        setTickerCategories(
          data.ticker_categories.filter((item): item is TickerCategoryMapping => isPlainObject(item)) as TickerCategoryMapping[],
        );
      }
      if (Array.isArray(data.available_categories)) {
        setAvailableCategories(data.available_categories.filter((c): c is string => typeof c === 'string'));
      }
      if (isPlainObject(data.connections)) {
        const conn = data.connections as unknown as ConnectionsPayload;
        connectionsRef.current = conn;
        setConnections(conn);
        if (!isPlainObject(data.plugin_update) && isPlainObject(conn.plugin_update)) {
          setPluginUpdate(conn.plugin_update);
        }
      }
      if (isPlainObject(data.analyst)) {
        const perf = data.analyst as unknown as PortfolioPerformance;
        setAnalyst(perf);
        const prev = analystFiltersRef.current;
        const stdBench = extractStandardBenchmarks(perf.benchmarks);
        const hasCustom = perf.benchmarks.some((b) => b.symbol.trim().toUpperCase() === 'CUSTOM');
        const normalizedPrimary =
          typeof perf.primary_benchmark === 'string' && perf.primary_benchmark.trim()
            ? perf.primary_benchmark.trim().toUpperCase()
            : perf.primary_benchmark === null
              ? null
              : undefined;
        const nextRf =
          typeof perf.risk_free_rate_pct === 'number' && Number.isFinite(perf.risk_free_rate_pct)
            ? perf.risk_free_rate_pct / 100
            : prev.risk_free_rate;
        const nextAnalystFilters: AnalystTabFilters =
          perf.benchmarks.length === 0
            ? {
                timeframe: perf.timeframe,
                benchmarks: source === 'tool_result' ? DEFAULT_ANALYST_FILTERS.benchmarks : prev.benchmarks,
                risk_free_rate: nextRf,
                primary_benchmark: source === 'tool_result' ? null : prev.primary_benchmark ?? null,
                custom_benchmark: source === 'tool_result' ? null : prev.custom_benchmark ?? null,
              }
            : {
                timeframe: perf.timeframe,
                benchmarks: stdBench.length > 0 ? stdBench : prev.benchmarks,
                risk_free_rate: nextRf,
                primary_benchmark:
                  normalizedPrimary !== undefined ? normalizedPrimary : prev.primary_benchmark ?? null,
                custom_benchmark: hasCustom ? prev.custom_benchmark ?? null : null,
              };
        analystFiltersRef.current = nextAnalystFilters;
        setAnalystFilters(nextAnalystFilters);
      }
      const hasCompleteTaxPayload = isPlainObject(data.tlh) && isPlainObject(data.tax_plan);
      const isTaxPayload = isPlainObject(data.tlh) || isPlainObject(data.tax_plan);
      if (isPlainObject(data.tlh)) {
        const report = data.tlh as unknown as TaxLossHarvestingReport;
        setTlh(report);
        const prevTax = taxFiltersRef.current;
        if (!prevTax.tax_residency_pack && report.tax_residency_pack) {
          const nextTax: TaxTabFilters = {
            ...prevTax,
            tax_residency_pack: report.tax_residency_pack,
          };
          taxFiltersRef.current = nextTax;
          setTaxFilters(nextTax);
        }
      }
      if (isPlainObject(data.tax_plan)) {
        const plan = data.tax_plan as unknown as TaxPlanSimulation;
        setTaxPlan(plan);
        const prevTax = taxFiltersRef.current;
        if (!prevTax.tax_residency_pack && plan.tax_residency_pack) {
          const nextTax: TaxTabFilters = {
            ...prevTax,
            tax_residency_pack: plan.tax_residency_pack,
          };
          taxFiltersRef.current = nextTax;
          setTaxFilters(nextTax);
        }
      }
      if (
        (hasCompleteTaxPayload || (source === 'tool_result' && isTaxPayload)) &&
        !committedTaxFiltersRef.current.tax_residency_pack
      ) {
        const authoritativePack =
          (isPlainObject(data.tlh)
            ? (data.tlh as unknown as TaxLossHarvestingReport).tax_residency_pack
            : undefined) ||
          (isPlainObject(data.tax_plan)
            ? (data.tax_plan as unknown as TaxPlanSimulation).tax_residency_pack
            : undefined);
        if (authoritativePack) {
          committedTaxFiltersRef.current = {
            ...committedTaxFiltersRef.current,
            tax_residency_pack: authoritativePack,
          };
        }
      }
      if (isPlainObject(data.spending)) {
        const sp = data.spending as unknown as SpendingAnalysisReport;
        setSpending({ ...sp });
        const prev = spendingFiltersRef.current;
        const next: SpendingTabFilters = {
          window: source === 'tool_result' ? '90D' : prev.window,
          include_pending:
            typeof sp.include_pending === 'boolean' ? sp.include_pending : prev.include_pending,
        };
        if (typeof sp.active_category_filter === 'string' && sp.active_category_filter.trim()) {
          next.category = sp.active_category_filter.trim();
        } else if (sp.active_category_filter === undefined && source !== 'tool_result' && prev.category) {
          next.category = prev.category;
        }
        spendingFiltersRef.current = next;
        setSpendingFilters(next);
      }
      if (isPlainObject(data.real_estate)) {
        const re = data.real_estate as unknown as RealEstateSummaryReport;
        setRealEstate(re);
        if (typeof re.period === 'string' && re.period.trim()) {
          realEstatePeriodRef.current = re.period.trim().toUpperCase();
          setRealEstatePeriod(re.period.trim().toUpperCase());
        }
      }
      if (isPlainObject(data.profile)) {
        setProfile(data.profile as unknown as UserProfileConfig);
      }
      if (isPlainObject(data.accumulation)) {
        const acc = data.accumulation as unknown as AccumulationPlanReport;
        setAccumulation(acc);
        if (!planningUserEditedRef.current && acc.inputs) {
          setPlanningFilters((prev) => ({
            ...prev,
            monthly_surplus_usd:
              typeof acc.inputs.monthly_surplus_usd === 'number'
                ? acc.inputs.monthly_surplus_usd
                : prev.monthly_surplus_usd,
            horizon_years:
              typeof acc.inputs.horizon_years === 'number' ? acc.inputs.horizon_years : prev.horizon_years,
            extra_mortgage_usd:
              typeof acc.inputs.extra_mortgage_usd === 'number'
                ? acc.inputs.extra_mortgage_usd
                : prev.extra_mortgage_usd,
          }));
        }
      }
      if (isPlainObject(data.drawdown)) {
        const dd = data.drawdown as unknown as DrawdownSimulationReport;
        setDrawdown(dd);
        if (!planningUserEditedRef.current && dd.inputs) {
          setPlanningFilters((prev) => ({
            ...prev,
            retirement_age:
              typeof dd.inputs.retirement_age === 'number' ? dd.inputs.retirement_age : prev.retirement_age,
            life_expectancy:
              typeof dd.inputs.life_expectancy === 'number' ? dd.inputs.life_expectancy : prev.life_expectancy,
            annual_spend:
              typeof dd.inputs.annual_spend === 'number' ? dd.inputs.annual_spend : prev.annual_spend,
            annual_spend_currency: isCurrencyCode(dd.inputs.annual_spend_currency)
              ? dd.inputs.annual_spend_currency
              : prev.annual_spend_currency,
            strategy:
              dd.inputs.strategy === 'fixed_real' ||
              dd.inputs.strategy === 'guardrails' ||
              dd.inputs.strategy === 'vpw'
                ? dd.inputs.strategy
                : prev.strategy,
            runs: typeof dd.inputs.runs === 'number' ? dd.inputs.runs : prev.runs,
            fx_stress_pct:
              typeof dd.inputs.fx_stress_pct === 'number' ? dd.inputs.fx_stress_pct : prev.fx_stress_pct,
          }));
        }
      }
    },
    [clearModeScopedState, resetSpendingFilters, resetRealEstate],
  );

  const fetchTabState = useCallback(
    async (
      tab: TabId,
      ccy: CurrencyCode | null,
      filters?: Record<string, unknown>,
      options?: { manualRefresh?: boolean; rethrowOnError?: boolean; onRetry?: () => Promise<unknown> },
    ): Promise<boolean> => {
      const reqId = ++requestSeqRef.current;
      const isManual = Boolean(options?.manualRefresh);
      if (isManual) {
        refreshReqIdRef.current = reqId;
        isRefreshingRef.current = true;
        setIsRefreshing(true);
      } else {
        clearManualRefresh();
      }
      let applied = false;
      let incompleteErr: Error | null = null;
      try {
        setErrorBanner((prev) => (prev?.source === 'payload' ? null : prev));
        const effectiveFilters =
          filters ??
          (tab === 'allocation'
            ? { ...allocationFiltersRef.current }
            : tab === 'analyst'
              ? buildAnalystFiltersArg(analystFiltersRef.current)
              : tab === 'tax'
                ? buildTaxFiltersArg(taxFiltersRef.current)
                : tab === 'spending'
                  ? buildSpendingFiltersArg(spendingFiltersRef.current)
                  : tab === 'real_estate'
                    ? { period: realEstatePeriodRef.current }
                    : tab === 'planning'
                      ? planningUserEditedRef.current
                        ? { ...planningFilters }
                        : {}
                      : {});
        const args: Record<string, unknown> = { tab, filters: effectiveFilters };
        if (ccy) args.currency = ccy;
        const data = await bridge.callServerTool('app_get_dashboard_state', args);
        if (!mountedRef.current || reqId !== requestSeqRef.current) return false;
        const missingKeys = getMissingTabKeys(tab, data);
        if (tab === 'tax' && missingKeys.length > 0 && options?.rethrowOnError) {
          evaluateServerStatus(data, 'dashboard_state');
          const incompleteMsg = buildIncompletePayloadMessage(tab, missingKeys);
          setErrorBanner({
            message: incompleteMsg,
            source: 'payload',
            tab,
            retryAction: options?.onRetry ?? (() => fetchTabStateRef.current(tab, ccy, filters)),
            retryLabel: `Retry loading ${TAB_LABELS[tab]}`,
          });
          throw new Error(incompleteMsg);
        }
        applyPayload(data);
        evaluateServerStatus(data, 'dashboard_state');
        if (typeof data.profile_reload_warning === 'string' && data.profile_reload_warning.trim()) {
          setProfileReloadWarning(data.profile_reload_warning);
        } else {
          setProfileReloadWarning(null);
        }
        if (missingKeys.length > 0) {
          const incompleteMsg = buildIncompletePayloadMessage(tab, missingKeys);
          setErrorBanner({
            message: incompleteMsg,
            source: 'payload',
            tab,
            retryAction: options?.onRetry ?? (() => fetchTabStateRef.current(tab, ccy, filters)),
            retryLabel: `Retry loading ${TAB_LABELS[tab]}`,
          });
          if (tab === 'tax') {
            taxFiltersRef.current = committedTaxFiltersRef.current;
            setTaxFilters(committedTaxFiltersRef.current);
          }
          if (options?.rethrowOnError) {
            incompleteErr = new Error(incompleteMsg);
          }
        } else {
          if (tab === 'tax') {
            committedTaxFiltersRef.current = taxFiltersRef.current;
          }
          markTabLoaded(tab);
          applied = true;
        }
      } catch (err) {
        if (!mountedRef.current || reqId !== requestSeqRef.current) return false;
        if (tab === 'tax') {
          taxFiltersRef.current = committedTaxFiltersRef.current;
          setTaxFilters(committedTaxFiltersRef.current);
        }
        setErrorBanner({
          message: `Unable to load ${TAB_LABELS[tab]} data: ${errMsg(err)}`,
          source: 'payload',
          tab,
          retryAction: options?.onRetry ?? (() => fetchTabStateRef.current(tab, ccy, filters)),
          retryLabel: `Retry loading ${TAB_LABELS[tab]}`,
        });
        if (options?.rethrowOnError) {
          throw err;
        }
      } finally {
        if (refreshReqIdRef.current === reqId) {
          clearManualRefresh();
        }
      }
      if (incompleteErr) {
        throw incompleteErr;
      }
      return applied;
    },
    [
      bridge,
      applyPayload,
      clearManualRefresh,
      evaluateServerStatus,
      markTabLoaded,
      planningFilters,
    ],
  );
  fetchTabStateRef.current = fetchTabState;

  useEffect(() => {
    if (testBridge) return;
    let disposed = false;
    let emptyToolResultBeforeConnect = false;
    const mcpApp = new McpApp(
      { name: 'Financial Planner', version: __APP_VERSION__ },
      { availableDisplayModes: ['inline', 'fullscreen'] },
    );
    appRef.current = mcpApp;

    // Register handlers BEFORE connecting so no host notifications are missed.
    mcpApp.ontoolinput = () => {
      if (!disposed) setErrorBanner((prev) => (prev?.source === 'payload' ? null : prev));
    };
    mcpApp.ontoolresult = (result) => {
      if (disposed) return;
      try {
        const parsed = extractStructured(result);
        const isLean = parsed.lean === true;
        if (isLean) {
          applyPayload(parsed, 'tool_result');
          evaluateServerStatus(parsed, 'tool_result');
          const totals = parsed.totals;
          const headlineMode: 'demo' | 'live' =
            parsed.data_mode === 'demo' || parsed.data_mode === 'live' ? parsed.data_mode : dataModeRef.current;
          // Clear any older netWorth snapshot so fresh lean totals (or fallback ready text) take precedence until Overview reloads.
          setNetWorth(null);
          if (isPlainObject(totals) && typeof totals.total_usd === 'number' && Number.isFinite(totals.total_usd)) {
            setLeanHeadline({ mode: headlineMode, headline: parsed as unknown as HeadlineTotals });
          } else {
            setLeanHeadline(null);
          }
        }
        // A lean result only says which tab to open, so load it exactly like a text-only result.
        if (isLean || Object.keys(parsed).length === 0) {
          if (!connectedRef.current) {
            emptyToolResultBeforeConnect = true;
            return;
          }
          receivedToolResultRef.current = true;
          if (serverToolsAvailableRef.current) {
            const effectiveCcy = currencyInitializedRef.current ? currencyRef.current : null;
            void fetchTabStateRef.current(activeTabRef.current, effectiveCcy);
            return;
          }
          requestSeqRef.current += 1;
          clearManualRefresh();
          const targetTab = activeTabRef.current;
          setErrorBanner({
            message: buildIncompletePayloadMessage(targetTab, [...EXPECTED_TAB_KEYS[targetTab]]),
            source: 'payload',
            tab: targetTab,
          });
          return;
        }
        requestSeqRef.current += 1;
        clearManualRefresh();
        receivedToolResultRef.current = true;
        applyPayload(parsed, 'tool_result');
        evaluateServerStatus(parsed, 'tool_result');
        const targetTab: TabId = isTabId(parsed.active_tab) ? parsed.active_tab : activeTabRef.current;
        const missingKeys = getMissingTabKeys(targetTab, parsed);
        if (missingKeys.length > 0) {
          setErrorBanner({
            message: buildIncompletePayloadMessage(targetTab, missingKeys),
            source: 'payload',
            tab: targetTab,
            retryAction: () => fetchTabStateRef.current(targetTab, currencyRef.current),
            retryLabel: `Retry loading ${TAB_LABELS[targetTab]}`,
          });
        } else {
          setErrorBanner((prev) => (prev?.source === 'payload' ? null : prev));
          markTabLoaded(targetTab);
        }
      } catch (err) {
        requestSeqRef.current += 1;
        clearManualRefresh();
        receivedToolResultRef.current = true;
        const targetTab = activeTabRef.current;
        setErrorBanner({
          message: errMsg(err),
          source: 'payload',
          tab: targetTab,
          retryAction: () => fetchTabStateRef.current(targetTab, currencyRef.current),
          retryLabel: `Retry loading ${TAB_LABELS[targetTab]}`,
        });
      }
    };
    mcpApp.onhostcontextchanged = (ctx) => {
      if (disposed) return;
      if (ctx?.theme) applyDocumentTheme(ctx.theme);
      if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
      // Only recompute layout when a layout-affecting field actually changed; theme-only updates
      // and partial container/capability notifications without `displayMode` must not overwrite
      // a display mode granted via requestDisplayMode() (which does not update getHostContext()).
      if (
        ctx &&
        ('displayMode' in ctx || 'containerDimensions' in ctx || 'availableDisplayModes' in ctx)
      ) {
        if ('displayMode' in ctx) {
          grantedDisplayModeRef.current = null;
        }
        const prevLayout = hostLayoutRef.current;
        const rawCtx = mcpApp.getHostContext();
        const effectiveCtx = grantedDisplayModeRef.current
          ? { ...(rawCtx ?? {}), displayMode: grantedDisplayModeRef.current }
          : rawCtx;
        const nextLayout = resolveHostLayout(effectiveCtx);
        if (
          nextLayout.clippedInline !== prevLayout.clippedInline ||
          nextLayout.canExpand !== prevLayout.canExpand
        ) {
          layoutSeqRef.current += 1;
        }
        applyHostLayout(nextLayout);
        if (!nextLayout.clippedInline) {
          setExpandDeclined(false);
        }
      }
    };

    mcpApp
      .connect()
      .then(async () => {
        if (disposed) return;
        connectedRef.current = true;
        setConnected(true);
        const ctx = mcpApp.getHostContext();
        if (ctx?.theme) applyDocumentTheme(ctx.theme);
        if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
        grantedDisplayModeRef.current = null;
        layoutSeqRef.current += 1;
        applyHostLayout(resolveHostLayout(ctx));

        const caps = mcpApp.getHostCapabilities() as Record<string, unknown> | undefined;
        const serverToolsAvailable = caps?.serverTools !== false;
        serverToolsAvailableRef.current = serverToolsAvailable;
        setCanMessage(Boolean(caps?.message));
        setCanUpdateContext(Boolean(caps?.updateModelContext));
        setCanOpenLinks(Boolean(caps?.openLinks));
        setCanCallServerTools(serverToolsAvailable);

        // Only fallback-fetch if host didn't already deliver state via ontoolresult
        if (!receivedToolResultRef.current) {
          const targetTab = activeTabRef.current;
          if (serverToolsAvailable) {
            const reqId = ++requestSeqRef.current;
            try {
              const initial = await mcpApp.callServerTool({
                name: 'app_get_dashboard_state',
                arguments: {
                  tab: targetTab,
                  filters: {},
                  ...(currencyInitializedRef.current ? { currency: currencyRef.current } : {}),
                },
              });
              if (!disposed && !receivedToolResultRef.current && reqId === requestSeqRef.current) {
                const parsed = extractStructured(initial);
                applyPayload(parsed);
                evaluateServerStatus(parsed, 'dashboard_state');
                if (typeof parsed.profile_reload_warning === 'string' && parsed.profile_reload_warning.trim()) {
                  setProfileReloadWarning(parsed.profile_reload_warning);
                }
                const missingKeys = getMissingTabKeys(targetTab, parsed);
                if (missingKeys.length > 0) {
                  setErrorBanner({
                    message: buildIncompletePayloadMessage(targetTab, missingKeys),
                    source: 'payload',
                    tab: targetTab,
                    retryAction: () =>
                      fetchTabStateRef.current(
                        targetTab,
                        currencyInitializedRef.current ? currencyRef.current : null,
                      ),
                    retryLabel: `Retry loading ${TAB_LABELS[targetTab]}`,
                  });
                } else {
                  markTabLoaded(targetTab);
                }
              }
            } catch (err) {
              if (!disposed && !receivedToolResultRef.current && reqId === requestSeqRef.current) {
                const enriched = reportMissingToolIfDetected(err, 'app_get_dashboard_state');
                setErrorBanner({
                  message: `Unable to load ${TAB_LABELS[targetTab]} data: ${enriched.message}`,
                  source: 'payload',
                  tab: targetTab,
                  retryAction: () =>
                    fetchTabStateRef.current(
                      targetTab,
                      currencyInitializedRef.current ? currencyRef.current : null,
                    ),
                  retryLabel: `Retry loading ${TAB_LABELS[targetTab]}`,
                });
              }
            }
          } else if (emptyToolResultBeforeConnect) {
            setErrorBanner({
              message: buildIncompletePayloadMessage(targetTab, [...EXPECTED_TAB_KEYS[targetTab]]),
              source: 'payload',
              tab: targetTab,
            });
          }
        }
      })
      .catch((err) => {
        if (!disposed) {
          setErrorBanner({
            message: `Host connection failed: ${errMsg(err)}`,
            source: 'connection',
          });
        }
      });

    return () => {
      disposed = true;
      connectedRef.current = false;
      serverToolsAvailableRef.current = false;
      grantedDisplayModeRef.current = null;
      appRef.current = null;
      if (typeof mcpApp.close === 'function') {
        void mcpApp.close().catch(() => {});
      }
    };
  }, [
    testBridge,
    applyHostLayout,
    applyPayload,
    clearManualRefresh,
    evaluateServerStatus,
    markTabLoaded,
    reportMissingToolIfDetected,
  ]);

  const handleExpand = async () => {
    if (expandingRef.current) return;
    expandingRef.current = true;
    setIsExpanding(true);
    const startLayoutSeq = layoutSeqRef.current;
    try {
      const res = await appRef.current?.requestDisplayMode({ mode: 'fullscreen' });
      if (!mountedRef.current) return;
      if (res?.mode === 'fullscreen') {
        if (layoutSeqRef.current === startLayoutSeq) {
          grantedDisplayModeRef.current = 'fullscreen';
          setExpandDeclined(false);
          applyHostLayout({ ...hostLayoutRef.current, clippedInline: false });
        }
      } else if (layoutSeqRef.current === startLayoutSeq && hostLayoutRef.current.clippedInline) {
        // Never strand the user on the card: show the full dashboard inline if the host says no.
        setExpandDeclined(true);
      }
    } catch {
      if (!mountedRef.current) return;
      if (layoutSeqRef.current === startLayoutSeq && hostLayoutRef.current.clippedInline) {
        setExpandDeclined(true);
      }
    } finally {
      expandingRef.current = false;
      if (mountedRef.current) setIsExpanding(false);
    }
  };

  const handleRefresh = async () => {
    if (!connectedRef.current || !serverToolsAvailableRef.current || isRefreshingRef.current) return;
    staleNoticeDismissedRef.current = false;
    const effectiveCcy = currencyInitializedRef.current ? currencyRef.current : null;
    await fetchTabStateRef.current(activeTabRef.current, effectiveCcy, undefined, { manualRefresh: true });
  };

  const handleSelectTab = async (tab: TabId) => {
    setAccountsFocusInstitutionId(null);
    setAccountsFocusGroup('all');
    activeTabRef.current = tab;
    setActiveTab(tab);
    if (connected && canCallServerTools) {
      await fetchTabState(tab, currency);
    }
  };

  const handleSelectInstitutionFromOverview = useCallback(
    (institutionId: string, group: AccountsGroupFilter = 'all') => {
      setAccountsFocusInstitutionId(institutionId);
      setAccountsFocusGroup(group);
      setAccountsFocusNonce((n) => n + 1);
      activeTabRef.current = 'accounts';
      setActiveTab('accounts');
      if (connectedRef.current && serverToolsAvailableRef.current) {
        void fetchTabStateRef.current('accounts', currencyRef.current);
      }
    },
    [],
  );

  const handleUpdateAccount = useCallback(
    async (req: AccountUpdateRequest) => {
      const token = beginMutation(
        'Account editing is unavailable because host server tools are disabled.',
        req.currency,
      );

      const args: Record<string, unknown> = {
        account_id: req.account_id,
        currency: token.reqCurrency,
      };
      if (req.display_name !== undefined) args.display_name = req.display_name;
      if (req.account_type !== undefined) args.account_type = req.account_type;
      if (req.tax_bucket !== undefined) args.tax_bucket = req.tax_bucket;
      if (req.institution_id !== undefined) args.institution_id = req.institution_id;
      if (req.include_in_net_worth !== undefined) args.include_in_net_worth = req.include_in_net_worth;
      if (req.reset_overrides !== undefined) args.reset_overrides = req.reset_overrides;

      const res = await bridge.callServerTool('app_update_account', args);
      const outcome = mutationOutcome(token);
      if (outcome === 'dropped') return;
      if (outcome === 'stale') {
        refetchActiveTabIf(['accounts', 'overview']);
        return;
      }

      if (isPlainObject(res.profile)) {
        setProfile(res.profile as unknown as UserProfileConfig);
      }
      let updatedAccounts = false;
      if (isPlainObject(res.accounts_overview)) {
        setAccountsOverview(res.accounts_overview as unknown as AccountsOverviewReport);
        updatedAccounts = true;
      }
      if (isPlainObject(res.net_worth)) {
        setNetWorth(res.net_worth as unknown as NetWorthSummary);
      }
      if (!updatedAccounts && activeTabRef.current === 'accounts') {
        await fetchTabStateRef.current('accounts', currencyRef.current);
      }
    },
    [bridge, beginMutation, mutationOutcome, refetchActiveTabIf],
  );

  const handleRealEstateMutation = useCallback(
    async (toolName: string, args: Record<string, unknown>): Promise<Record<string, unknown>> => {
      const token = beginMutation('Real estate editing is unavailable because host server tools are disabled.');
      const reqPeriod = realEstatePeriodRef.current;

      const res = await bridge.callServerTool(toolName, {
        ...args,
        currency: token.reqCurrency,
        period: reqPeriod,
      });
      const outcome = mutationOutcome(token, realEstatePeriodRef.current !== reqPeriod);
      if (outcome === 'dropped') return res;
      if (outcome === 'stale') {
        refetchActiveTabIf(['real_estate', 'overview']);
        return res;
      }

      let updatedRealEstate = false;
      if (isPlainObject(res.real_estate)) {
        const nextRe = res.real_estate as unknown as RealEstateSummaryReport;
        setRealEstate(nextRe);
        if (typeof nextRe.period === 'string' && nextRe.period.trim()) {
          realEstatePeriodRef.current = nextRe.period.trim().toUpperCase();
          setRealEstatePeriod(nextRe.period.trim().toUpperCase());
        }
        updatedRealEstate = true;
      }
      if (isPlainObject(res.net_worth)) {
        setNetWorth(res.net_worth as unknown as NetWorthSummary);
      }
      if (!updatedRealEstate && activeTabRef.current === 'real_estate') {
        await fetchTabStateRef.current('real_estate', currencyRef.current, { period: realEstatePeriodRef.current });
      }
      return res;
    },
    [bridge, beginMutation, mutationOutcome, refetchActiveTabIf],
  );

  const applyCategoryMutationResponse = useCallback(
    async (res: Record<string, unknown>, token: MutationToken) => {
      const outcome = mutationOutcome(token);
      if (outcome === 'dropped') return;
      if (outcome === 'stale') {
        refetchActiveTabIf(['accounts', 'allocation']);
        return;
      }

      if (isPlainObject(res.profile)) {
        setProfile(res.profile as unknown as UserProfileConfig);
      }
      let updatedAccounts = false;
      let updatedRebalancing = false;
      if (isPlainObject(res.accounts_overview)) {
        const acctOv = res.accounts_overview as unknown as AccountsOverviewReport;
        setAccountsOverview(acctOv);
        updatedAccounts = true;
        if (!Array.isArray(res.available_categories) && Array.isArray(acctOv.available_categories)) {
          setAvailableCategories(acctOv.available_categories.filter((c): c is string => typeof c === 'string'));
        }
      }
      if (isPlainObject(res.rebalancing)) {
        const r = res.rebalancing as unknown as RebalancingPlan;
        setRebalancing(r);
        const nextAlloc = { contribution_usd: r.contribution_usd, mode: r.mode };
        allocationFiltersRef.current = nextAlloc;
        setAllocationFilters(nextAlloc);
        updatedRebalancing = true;
        if (!Array.isArray(res.available_categories) && Array.isArray(r.available_categories)) {
          setAvailableCategories(r.available_categories.filter((c): c is string => typeof c === 'string'));
        }
      }
      if (Array.isArray(res.ticker_categories)) {
        setTickerCategories(
          res.ticker_categories.filter((item): item is TickerCategoryMapping => isPlainObject(item)) as TickerCategoryMapping[],
        );
      }
      if (Array.isArray(res.available_categories)) {
        setAvailableCategories(res.available_categories.filter((c): c is string => typeof c === 'string'));
      }

      if (activeTabRef.current === 'accounts' && !updatedAccounts) {
        await fetchTabStateRef.current('accounts', currencyRef.current);
      } else if (activeTabRef.current === 'allocation' && !updatedRebalancing) {
        await fetchTabStateRef.current('allocation', currencyRef.current);
      }
    },
    [mutationOutcome, refetchActiveTabIf],
  );

  const handleSetTickerCategory = useCallback(
    async (req: SetTickerCategoryRequest): Promise<SetTickerCategoryResult> => {
      const token = beginMutation('Category editing is unavailable because host server tools are disabled.');

      const args: Record<string, unknown> = {
        ticker: req.ticker,
        currency: token.reqCurrency,
        allocation_filters: { ...allocationFiltersRef.current },
      };
      if (req.category !== undefined) args.category = req.category;
      if (req.reset_to_auto !== undefined) args.reset_to_auto = req.reset_to_auto;

      const res = await bridge.callServerTool('app_set_ticker_category', args);
      await applyCategoryMutationResponse(res, token);

      const mapping = isPlainObject(res.mapping) ? res.mapping : {};
      return {
        normalized_ticker:
          typeof mapping.normalized_ticker === 'string' && mapping.normalized_ticker
            ? mapping.normalized_ticker
            : req.ticker.trim().toUpperCase(),
        category: typeof mapping.category === 'string' ? mapping.category : req.category ?? null,
        new_category: typeof mapping.new_category === 'string' ? mapping.new_category : null,
        deleted: typeof mapping.deleted === 'boolean' ? mapping.deleted : undefined,
        holdings_updated: typeof mapping.holdings_updated === 'number' ? mapping.holdings_updated : 0,
      };
    },
    [bridge, beginMutation, applyCategoryMutationResponse],
  );

  const handleImportTickerCategories = useCallback(
    async (req: ImportTickerCategoriesRequest): Promise<ImportTickerCategoriesResult> => {
      const token = beginMutation('Category import is unavailable because host server tools are disabled.');

      const args: Record<string, unknown> = {
        apply_auto_reclassify: Boolean(req.apply_auto_reclassify),
        currency: token.reqCurrency,
        allocation_filters: { ...allocationFiltersRef.current },
      };
      if (req.mappings !== undefined) args.mappings = req.mappings;
      if (req.raw_text !== undefined) args.raw_text = req.raw_text;

      const res = await bridge.callServerTool('app_import_ticker_categories', args);
      await applyCategoryMutationResponse(res, token);

      return {
        imported_count: typeof res.imported_count === 'number' ? res.imported_count : 0,
        holdings_updated: typeof res.holdings_updated === 'number' ? res.holdings_updated : 0,
        skipped_rows: typeof res.skipped_rows === 'number' ? res.skipped_rows : 0,
        warnings: Array.isArray(res.warnings) ? res.warnings.map((w) => String(w)) : [],
        reclassified_count: typeof res.reclassified_count === 'number' ? res.reclassified_count : 0,
      };
    },
    [bridge, beginMutation, applyCategoryMutationResponse],
  );

  const handleReclassifyHoldings = useCallback(async (): Promise<ReclassifyHoldingsResult> => {
    const token = beginMutation('Auto-categorize is unavailable because host server tools are disabled.');

    const res = await bridge.callServerTool('app_reclassify_holdings', {
      currency: token.reqCurrency,
      allocation_filters: { ...allocationFiltersRef.current },
    });
    await applyCategoryMutationResponse(res, token);

    return {
      updated_count: typeof res.updated_count === 'number' ? res.updated_count : 0,
      unchanged_count: typeof res.unchanged_count === 'number' ? res.unchanged_count : 0,
      locked_count: typeof res.locked_count === 'number' ? res.locked_count : 0,
      changes: Array.isArray(res.changes)
        ? res.changes.filter((c): c is Record<string, unknown> => isPlainObject(c))
        : [],
    };
  }, [bridge, beginMutation, applyCategoryMutationResponse]);

  const handleSaveAllocationTargets = useCallback(
    async (targets: AllocationTargetInput[]): Promise<void> => {
      const token = beginMutation('Saving allocation targets is unavailable because host server tools are disabled.');

      const res = await bridge.callServerTool('app_save_profile_settings', {
        section: 'allocation_targets',
        payload: {
          targets,
          allocation_filters: { ...allocationFiltersRef.current },
        },
      });
      await applyCategoryMutationResponse(res, token);
    },
    [bridge, beginMutation, applyCategoryMutationResponse],
  );

  const handleSaveProfileSection = useCallback(
    async (section: ProfileSaveSection, payload: Record<string, unknown>): Promise<boolean> => {
      const token = beginMutation('Saving settings is unavailable because host server tools are disabled.');

      let res: Record<string, unknown>;
      try {
        res = await bridge.callServerTool('app_save_profile_settings', {
          section,
          payload,
        });
      } catch (err) {
        if (mutationOutcome(token) === 'dropped') return false;
        throw err;
      }
      const outcome = mutationOutcome(token);
      if (outcome === 'dropped') return false;
      if (outcome === 'stale') {
        void fetchTabStateRef.current(activeTabRef.current, currencyRef.current);
        return true;
      }

      const structured = extractStructured(res);
      let nextPlanningForFetch: PlanningTabFilters | null = null;
      let nextCurrencyForFetch: CurrencyCode = currencyRef.current;
      if (isPlainObject(structured.profile)) {
        const prevBaseCcy = profile?.base_currency;
        const nextProfile = structured.profile as unknown as UserProfileConfig;
        setProfile(nextProfile);
        if (section === 'planning_assumptions' && nextProfile.planning_assumptions) {
          const pa = nextProfile.planning_assumptions;
          nextPlanningForFetch = {
            ...planningFilters,
            retirement_age: pa.retirement_age,
            life_expectancy: pa.life_expectancy,
            annual_spend: pa.annual_spend,
            annual_spend_currency: isCurrencyCode(pa.annual_spend_currency) ? pa.annual_spend_currency : 'USD',
            strategy: pa.withdrawal_strategy,
          };
          planningFilterSeqRef.current += 1;
          setPlanningFilters(nextPlanningForFetch);
        }
        if (section === 'general') {
          taxFilterSeqRef.current += 1;
          const clearedTax = { ...taxFiltersRef.current, tax_residency_pack: '' };
          taxFiltersRef.current = clearedTax;
          committedTaxFiltersRef.current = clearedTax;
          setTaxFilters(clearedTax);
          const nextBase: CurrencyCode = isCurrencyCode(nextProfile.base_currency)
            ? nextProfile.base_currency
            : 'USD';
          const nextSecondary: CurrencyCode = isCurrencyCode(nextProfile.secondary_currency)
            ? nextProfile.secondary_currency
            : 'EUR';
          const baseChanged = prevBaseCcy !== undefined && prevBaseCcy !== nextBase;
          const activeDropped = currencyRef.current !== nextBase && currencyRef.current !== nextSecondary;
          if (baseChanged || activeDropped) {
            nextCurrencyForFetch = nextBase;
            currencyRef.current = nextBase;
            currencyInitializedRef.current = true;
            setCurrency(nextBase);
          }
        }
      }

      const currentTab = activeTabRef.current;
      let nextFilters: Record<string, unknown> | undefined;
      if (section === 'planning_assumptions' && currentTab === 'planning') {
        nextFilters = nextPlanningForFetch
          ? { ...nextPlanningForFetch }
          : {
              mode: planningFilters.mode,
              monthly_surplus_usd: planningFilters.monthly_surplus_usd,
              horizon_years: planningFilters.horizon_years,
              extra_mortgage_usd: planningFilters.extra_mortgage_usd,
              runs: planningFilters.runs,
              fx_stress_pct: planningFilters.fx_stress_pct,
            };
      } else if (section === 'general' && currentTab === 'tax') {
        nextFilters = buildTaxFiltersArg({ ...taxFiltersRef.current, tax_residency_pack: '' });
      }
      await fetchTabStateRef.current(currentTab, nextCurrencyForFetch, nextFilters);
      return true;
    },
    [bridge, beginMutation, mutationOutcome, planningFilters, profile],
  );

  const handleRebuildHistory = useCallback(
    async (startDate = '2020-01-01'): Promise<Record<string, unknown> | void> => {
      const token = beginMutation('Rebuilding net worth history is unavailable because host server tools are disabled.');
      let res: Record<string, unknown>;
      try {
        res = await bridge.callServerTool('app_rebuild_net_worth_history', {
          start_date: startDate,
          fetch_market_history: true,
          overwrite_bootstrap: false,
          currency: token.reqCurrency,
        });
      } catch (err) {
        if (mutationOutcome(token) === 'dropped') return;
        throw err;
      }
      const outcome = mutationOutcome(token);
      if (outcome === 'dropped') return;
      if (res.status === 'stale_lease') {
        refetchActiveTabIf(['overview', 'analyst']);
        return { status: 'stale_lease' };
      }
      if (outcome === 'stale') {
        refetchActiveTabIf(['overview', 'analyst']);
        return res;
      }
      if (isPlainObject(res.net_worth)) {
        setNetWorth(res.net_worth as unknown as NetWorthSummary);
        markTabLoaded('overview');
      }
      setAnalyst(null);
      return res;
    },
    [bridge, beginMutation, mutationOutcome, refetchActiveTabIf, markTabLoaded],
  );

  const handleUpsertBalanceCheckpoint = useCallback(
    async (payload: {
      account_id: string;
      as_of_date: string;
      total_local: number;
      currency?: string;
    }): Promise<boolean> => {
      const token = beginMutation('Recording balance checkpoints is unavailable because host server tools are disabled.');
      let res: Record<string, unknown>;
      try {
        res = await bridge.callServerTool('app_upsert_balance_checkpoint', {
          account_id: payload.account_id,
          as_of_date: payload.as_of_date,
          total_local: payload.total_local,
          ...(payload.currency ? { currency: payload.currency } : {}),
          display_currency: token.reqCurrency,
        });
      } catch (err) {
        if (mutationOutcome(token) === 'dropped') return false;
        throw err;
      }
      const outcome = mutationOutcome(token);
      if (outcome === 'dropped') return false;
      if (outcome === 'stale') {
        refetchActiveTabIf(['overview', 'analyst']);
        return false;
      }
      if (isPlainObject(res.net_worth)) {
        setNetWorth(res.net_worth as unknown as NetWorthSummary);
        markTabLoaded('overview');
      }
      setAnalyst(null);
      return true;
    },
    [bridge, beginMutation, mutationOutcome, refetchActiveTabIf, markTabLoaded],
  );

  const handleTabKeyDown = (e: React.KeyboardEvent, idx: number) => {
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight') {
      nextIdx = (idx + 1) % TABS.length;
    } else if (e.key === 'ArrowLeft') {
      nextIdx = (idx - 1 + TABS.length) % TABS.length;
    } else if (e.key === 'Home') {
      nextIdx = 0;
    } else if (e.key === 'End') {
      nextIdx = TABS.length - 1;
    }
    if (nextIdx === null) return;
    e.preventDefault();
    const next = TABS[nextIdx];
    const btn = tabButtonRefs.current[nextIdx];
    btn?.focus();
    btn?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
    void handleSelectTab(next.id);
  };

  const handleToggleCurrency = async (next: CurrencyCode) => {
    currencyRef.current = next;
    currencyInitializedRef.current = true;
    setCurrency(next);
    if (connected && canCallServerTools) {
      await fetchTabState(activeTab, next);
    }
  };

  const switchDataMode = async (target: 'demo' | 'live') => {
    if (modeSwitchingRef.current) return;
    modeSwitchingRef.current = true;
    setModeSwitching(true);
    try {
      setErrorBanner(null);
      if (target === 'demo') {
        await bridge.callServerTool('load_demo_data', { reset: true });
      } else {
        await bridge.callServerTool('switch_data_mode', { mode: 'live' });
      }
      const clearedSpending = resetSpendingFilters();
      resetRealEstate();
      clearModeScopedState(target);
      setDataMode(target);
      await fetchTabStateRef.current(
        activeTabRef.current,
        currencyRef.current,
        activeTabRef.current === 'spending' ? buildSpendingFiltersArg(clearedSpending) : undefined,
      );
    } catch (err) {
      setErrorBanner({
        message:
          target === 'demo'
            ? `Could not load demo dataset: ${errMsg(err)}`
            : `Could not switch to live ledger: ${errMsg(err)}`,
        source: 'action',
        retryAction: () => switchDataMode(target),
        retryLabel:
          target === 'demo' ? 'Retry loading demo dataset' : 'Retry switching to live ledger',
      });
    } finally {
      modeSwitchingRef.current = false;
      if (mountedRef.current) setModeSwitching(false);
    }
  };

  const handleLoadDemo = () => switchDataMode('demo');

  const handleSwitchToLive = () => switchDataMode('live');

  const handleBackupImported = async (mode: 'full' | 'connections_only' | 'credentials_only') => {
    if (mode === 'full' || mode === 'connections_only') {
      planningUserEditedRef.current = false;
      planningFilterSeqRef.current += 1;
      setProfile(null);
      setAccountsOverview(null);
      setAccountsFocusInstitutionId(null);
      setAccountsFocusGroup('all');
      setRebalancing(null);
      setTlh(null);
      setTaxPlan(null);
      setAccumulation(null);
      setDrawdown(null);
      setAvailableCategories([]);
      if (mode === 'connections_only') {
        taxFilterSeqRef.current += 1;
        const clearedTax = { ...taxFiltersRef.current, tax_residency_pack: '' };
        taxFiltersRef.current = clearedTax;
        committedTaxFiltersRef.current = clearedTax;
        setTaxFilters(clearedTax);
      }
    }
    if (mode === 'full') {
      resetTaxFilters();
      resetSpendingFilters();
      clearSyncSession();
      setNetWorth(null);
      setLeanHeadline(null);
      setAnalyst(null);
      resetAnalystFilters();
      setSpending(null);
      resetRealEstate();
      setTickerCategories([]);
      resetAllocationFilters();
    }
    await fetchTabStateRef.current('connections', currencyRef.current);
  };

  const autoUpdateCheckedRef = useRef(false);

  const effectivePluginUpdate = pluginUpdate ?? connections?.plugin_update ?? null;

  useEffect(() => {
    if (
      autoUpdateCheckedRef.current ||
      !connected ||
      !canCallServerTools ||
      modeSwitching ||
      dataMode !== 'live' ||
      !effectivePluginUpdate?.should_auto_check
    ) {
      return;
    }
    autoUpdateCheckedRef.current = true;
    let cancelled = false;
    let settled = false;
    void bridge
      .callServerTool('app_check_plugin_updates', { force: false })
      .then((res) => {
        settled = true;
        if (
          cancelled ||
          !mountedRef.current ||
          dataModeRef.current !== 'live' ||
          !isPlainObject(res) ||
          !isPlainObject(res.plugin_update)
        ) {
          return;
        }
        const nextStatus = res.plugin_update as unknown as PluginUpdateStatus;
        setPluginUpdate(nextStatus);
        setConnections((prev) => (prev ? { ...prev, plugin_update: nextStatus } : prev));
      })
      .catch(() => {
        settled = true;
        // Silent offline fallback for background update checks.
      });
    return () => {
      cancelled = true;
      if (!settled) {
        autoUpdateCheckedRef.current = false;
      }
    };
  }, [bridge, canCallServerTools, connected, effectivePluginUpdate?.should_auto_check, dataMode, modeSwitching]);

  const handlePluginUpdateChange = useCallback((next: PluginUpdateStatus) => {
    setPluginUpdate(next);
    setConnections((prev) => (prev ? { ...prev, plugin_update: next } : prev));
    if (dataModeRef.current === 'live') {
      setProfile((prev) => (prev ? { ...prev, auto_check_updates: next.auto_check_updates } : prev));
    }
  }, []);

  const pendingRestartVersion = normalizeVersionLabel(effectivePluginUpdate?.pending_restart_version);
  const latestVersion = normalizeVersionLabel(effectivePluginUpdate?.latest_version);
  const hasPluginUpdateBadge = Boolean(effectivePluginUpdate?.update_available || pendingRestartVersion);
  const pluginUpdateBadgeLabel = pendingRestartVersion
    ? `Plugin v${pendingRestartVersion} installed; restart required`
    : latestVersion
      ? `Plugin update available (v${latestVersion})`
      : 'Plugin update available';
  const displayVersion = normalizeVersionLabel(
    effectivePluginUpdate?.running_version?.trim() ||
      serverPluginVersion?.trim() ||
      (typeof __APP_VERSION__ === 'string' ? __APP_VERSION__.trim() : ''),
  );
  const versionTooltip = pendingRestartVersion
    ? `Financial Planner v${displayVersion} (v${pendingRestartVersion} installed — restart required)`
    : effectivePluginUpdate?.update_available && latestVersion
      ? `Financial Planner v${displayVersion} (v${latestVersion} available on GitHub)`
      : `Financial Planner v${displayVersion}`;

  const activeTabHasData =
    (activeTab === 'overview' && Boolean(netWorth)) ||
    (activeTab === 'accounts' && Boolean(accountsOverview)) ||
    (activeTab === 'allocation' && Boolean(rebalancing)) ||
    (activeTab === 'connections' && Boolean(connections)) ||
    (activeTab === 'analyst' && Boolean(analyst)) ||
    (activeTab === 'tax' && Boolean(tlh || taxPlan)) ||
    (activeTab === 'spending' && Boolean(spending)) ||
    (activeTab === 'real_estate' && Boolean(realEstate)) ||
    (activeTab === 'planning' && Boolean(accumulation || drawdown));
  const isActiveTabLoadError =
    errorBanner !== null &&
    (errorBanner.source === 'connection' ||
      (errorBanner.source === 'payload' && (errorBanner.tab === undefined || errorBanner.tab === activeTab)));
  const showErrorBanner =
    errorBanner !== null && (errorBanner.source !== 'payload' || isActiveTabLoadError);
  const suppressEmptyLoading = isActiveTabLoadError && !activeTabHasData;

  const refreshDisabled = !connected || !canCallServerTools || isRefreshing;
  const activeTabLastLoaded = lastRefreshedAtByTab[activeTab];
  const refreshStatusDescription = !connected
    ? 'Connecting to host…'
    : !canCallServerTools
      ? 'Refresh unavailable: host server tools disabled.'
      : isRefreshing
        ? `Reloading ${TAB_LABELS[activeTab]} data from local ledger.`
        : activeTabLastLoaded
          ? `Reload ${TAB_LABELS[activeTab]} data from local ledger (last loaded ${activeTabLastLoaded}).`
          : `Reload ${TAB_LABELS[activeTab]} data from local ledger.`;

  const configuredBaseCcy: CurrencyCode = isCurrencyCode(profile?.base_currency)
    ? profile.base_currency
    : 'USD';
  const configuredSecCcy: CurrencyCode = isCurrencyCode(profile?.secondary_currency)
    ? profile.secondary_currency
    : 'EUR';
  const alternateSubtitleCcy: CurrencyCode =
    currency === configuredBaseCcy
      ? configuredSecCcy
      : configuredBaseCcy;

  const showInlineCard = hostLayout.clippedInline && hostLayout.canExpand && !expandDeclined;
  const prevShowInlineCardRef = useRef<boolean>(showInlineCard);

  // Close the top-layer modal <dialog> when collapsing into InlineSummaryCard so the hidden modal
  // inside `.fp-shell[hidden]` never keeps the inline card inert.
  useEffect(() => {
    if (showInlineCard) {
      setSettingsOpen(false);
    }
  }, [showInlineCard]);

  useEffect(() => {
    const wasShowingCard = prevShowInlineCardRef.current;
    prevShowInlineCardRef.current = showInlineCard;
    if (wasShowingCard && !showInlineCard && typeof document !== 'undefined') {
      const activeEl = document.activeElement;
      if (!activeEl || activeEl === document.body || activeEl === document.documentElement) {
        const target =
          document.getElementById(`fp-tab-${activeTabRef.current}`) ?? refreshButtonRef.current;
        target?.focus();
      }
    }
  }, [showInlineCard]);

  return (
    <>
    {showInlineCard && (
      <InlineSummaryCard
        netWorth={netWorth ?? (leanHeadline?.mode === dataMode ? leanHeadline.headline : null)}
        currency={currency}
        tabLabel={TAB_LABELS[activeTab]}
        isDemo={dataMode === 'demo'}
        expanding={isExpanding}
        error={showErrorBanner && errorBanner ? errorBanner.message : null}
        onRetry={
          connected && canCallServerTools && showErrorBanner && errorBanner?.retryAction
            ? () => void errorBanner.retryAction?.()
            : undefined
        }
        retryLabel={
          connected && canCallServerTools && showErrorBanner ? errorBanner?.retryLabel : undefined
        }
        onExpand={() => void handleExpand()}
      />
    )}
    {/* Hidden rather than unmounted, so half-filled forms survive collapsing to the card. */}
    <div className={`fp-shell${hostLayout.clippedInline ? ' fp-shell--inline' : ''}`} hidden={showInlineCard}>
      <header className="fp-header">
        <div className="fp-brand">
          <span>Financial Planner</span>
          <span className="fp-badge fp-badge--readonly">
            <ShieldCheck size={12} aria-hidden="true" /> Read-Only
          </span>
          {displayVersion && (
            <span
              className="fp-badge fp-badge--version"
              data-testid="header-version-badge"
              title={versionTooltip}
            >
              v{displayVersion}
            </span>
          )}
          {dataMode === 'live' && hasPluginUpdateBadge && (
            <button
              type="button"
              className="fp-badge fp-badge--warn fp-badge--action"
              data-testid="header-update-badge"
              title={`${pluginUpdateBadgeLabel} — click to open Connections`}
              aria-label={`${pluginUpdateBadgeLabel}. Open Connections tab`}
              onClick={() => void handleSelectTab('connections')}
            >
              {pendingRestartVersion
                ? `Restart for v${pendingRestartVersion}`
                : latestVersion
                  ? `Update available (v${latestVersion})`
                  : 'Update available'}
            </button>
          )}
          {dataMode === 'demo' ? (
            <span
              className="fp-badge fp-badge--warn"
              data-testid="header-data-mode-badge"
              title="Viewing isolated synthetic demo dataset (demo_ledger.db)"
            >
              Demo Mode (Isolated)
            </span>
          ) : (
            <span
              className="fp-badge"
              data-testid="header-data-mode-badge"
              title="Viewing your private local live ledger (ledger.db)"
            >
              Live Ledger
            </span>
          )}
        </div>
        <div className="fp-header-actions">
          <button
            ref={refreshButtonRef}
            type="button"
            className="fp-btn"
            aria-disabled={refreshDisabled}
            aria-busy={isRefreshing}
            aria-describedby={refreshDescId}
            aria-label={
              isRefreshing ? `Refreshing ${TAB_LABELS[activeTab]} data` : `Refresh ${TAB_LABELS[activeTab]} data`
            }
            title={refreshStatusDescription}
            onClick={() => {
              if (refreshDisabled) return;
              void handleRefresh();
            }}
          >
            <RefreshCw size={13} aria-hidden="true" className={isRefreshing ? 'fp-spin' : undefined} />
            {isRefreshing ? 'Refreshing…' : 'Refresh'}
          </button>
          <span id={refreshDescId} className="fp-sr-only">
            {refreshStatusDescription}
          </span>
          <button
            type="button"
            className="fp-btn"
            data-testid="open-settings-btn"
            aria-label="Open settings and assumptions"
            title="Settings & Planning Assumptions"
            onClick={() => {
              setSettingsSection(activeTab === 'planning' ? 'planning' : 'general');
              setSettingsOpen(true);
            }}
          >
            <Settings size={13} aria-hidden="true" />
            Settings
          </button>
          <div className="fp-controls" role="group" aria-label="Display Currency">
            {(() => {
              const toggleCurrencies: CurrencyCode[] = [configuredBaseCcy];
              if (!toggleCurrencies.includes(configuredSecCcy)) {
                toggleCurrencies.push(configuredSecCcy);
              }
              if (!toggleCurrencies.includes(currency)) {
                toggleCurrencies.push(currency);
              }
              return toggleCurrencies.map((ccy) => (
                <button
                  key={ccy}
                  type="button"
                  aria-pressed={currency === ccy}
                  className={`fp-btn ${currency === ccy ? 'fp-btn--primary' : ''}`}
                  onClick={() => handleToggleCurrency(ccy)}
                >
                  {CURRENCY_META[ccy].label}
                </button>
              ));
            })()}
          </div>
        </div>
      </header>

      <nav className="fp-tabs" role="tablist" aria-label="Financial Planner Sections">
        {TABS.map((t, idx) => (
          <button
            key={t.id}
            ref={(el) => {
              tabButtonRefs.current[idx] = el;
            }}
            id={`fp-tab-${t.id}`}
            type="button"
            role="tab"
            tabIndex={activeTab === t.id ? 0 : -1}
            aria-selected={activeTab === t.id}
            aria-controls={`fp-panel-${t.id}`}
            aria-describedby={t.id === 'connections' && hasPluginUpdateBadge ? 'fp-connections-update-desc' : undefined}
            title={t.id === 'connections' && hasPluginUpdateBadge ? pluginUpdateBadgeLabel : undefined}
            className={`fp-tab ${activeTab === t.id ? 'fp-tab--active' : ''}`}
            onClick={() => handleSelectTab(t.id)}
            onKeyDown={(e) => handleTabKeyDown(e, idx)}
          >
            {t.icon}
            {t.label}
            {t.id === 'connections' && hasPluginUpdateBadge && (
              <span
                aria-hidden="true"
                data-testid="connections-update-dot"
                style={{
                  display: 'inline-block',
                  width: 7,
                  height: 7,
                  borderRadius: '50%',
                  backgroundColor: 'var(--fp-warning, #d97706)',
                  marginLeft: 4,
                  verticalAlign: 'middle',
                }}
              />
            )}
          </button>
        ))}
      </nav>
      {hasPluginUpdateBadge && (
        <span id="fp-connections-update-desc" className="fp-sr-only">
          {pluginUpdateBadgeLabel}
        </span>
      )}

      <main className="fp-main">
        {staleServerNotice && (
          <div
            role="alert"
            aria-atomic="true"
            className="fp-alert fp-alert--warn fp-alert--row"
            data-testid="stale-server-banner"
          >
            <span className="fp-alert-body">
              <AlertTriangle size={14} aria-hidden="true" className="fp-alert-icon" />
              <span>{staleServerNotice.message}</span>
            </span>
            <div className="fp-controls">
              {connected && canCallServerTools && (
                <button
                  type="button"
                  className="fp-btn"
                  aria-disabled={isRefreshing}
                  aria-busy={isRefreshing}
                  aria-label="Re-check MCP server status"
                  onClick={() => {
                    if (isRefreshing) return;
                    void handleRefresh();
                  }}
                >
                  Re-check
                </button>
              )}
              <button
                type="button"
                className="fp-btn"
                aria-label="Dismiss server restart notice"
                onClick={() => {
                  staleNoticeDismissedRef.current = true;
                  updateStaleServerNotice(null);
                  refreshButtonRef.current?.focus();
                }}
              >
                Dismiss
              </button>
            </div>
          </div>
        )}

        {profileReloadWarning && (
          <div
            role="status"
            className="fp-alert fp-alert--warn fp-alert--row"
            data-testid="profile-reload-warning"
          >
            <span className="fp-alert-body">
              <AlertTriangle size={14} aria-hidden="true" className="fp-alert-icon" />
              <span>{profileReloadWarning}</span>
            </span>
            <div className="fp-controls">
              <button
                type="button"
                className="fp-btn"
                aria-label="Dismiss profile warning"
                onClick={() => {
                  setProfileReloadWarning(null);
                  refreshButtonRef.current?.focus();
                }}
              >
                Dismiss
              </button>
            </div>
          </div>
        )}

        {showErrorBanner && errorBanner && (
          <div role="alert" className="fp-alert fp-alert--danger fp-alert--row">
            <span>{errorBanner.message}</span>
            {((connected && canCallServerTools && errorBanner.retryAction) ||
              errorBanner.source === 'action') && (
              <div className="fp-controls">
                {connected && canCallServerTools && errorBanner.retryAction && (
                  <button
                    type="button"
                    className="fp-btn"
                    aria-label={errorBanner.retryLabel || 'Retry'}
                    onClick={() => void errorBanner.retryAction?.()}
                  >
                    Retry
                  </button>
                )}
                {errorBanner.source === 'action' && (
                  <button
                    type="button"
                    className="fp-btn"
                    aria-label="Dismiss error"
                    onClick={() => setErrorBanner(null)}
                  >
                    Dismiss
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        <div
          id={`fp-panel-${activeTab}`}
          role="tabpanel"
          aria-labelledby={`fp-tab-${activeTab}`}
          className="fp-tabpanel"
        >
        <ErrorBoundary resetKey={`${dataMode}:${activeTab}`}>
        {!suppressEmptyLoading && activeTab === 'overview' && (
          <OverviewTab
            key={dataMode}
            netWorth={netWorth}
            currency={currency}
            secondaryCurrency={alternateSubtitleCcy}
            bridge={bridge}
            dataModeResetSeq={dataModeResetSeq}
            onLoadDemo={handleLoadDemo}
            canRebuildHistory={connected && canCallServerTools}
            onRebuildHistory={connected && canCallServerTools ? handleRebuildHistory : undefined}
            onAddBalanceCheckpoint={connected && canCallServerTools ? handleUpsertBalanceCheckpoint : undefined}
            onSelectInstitution={
              (connected && canCallServerTools) || Boolean(accountsOverview)
                ? handleSelectInstitutionFromOverview
                : undefined
            }
          />
        )}

        {!suppressEmptyLoading && activeTab === 'accounts' && (
          <AccountsTab
            key={dataMode}
            overview={accountsOverview}
            currency={currency}
            bridge={bridge}
            canEdit={connected && canCallServerTools}
            focusInstitutionId={accountsFocusInstitutionId}
            focusGroup={accountsFocusGroup}
            focusNonce={accountsFocusNonce}
            tickerCategories={tickerCategories}
            availableCategories={availableCategories}
            onClearFocusInstitution={() => {
              setAccountsFocusInstitutionId(null);
              setAccountsFocusGroup('all');
            }}
            onUpdateAccount={handleUpdateAccount}
            onSetTickerCategory={handleSetTickerCategory}
            onImportTickerCategories={handleImportTickerCategories}
            onReclassifyHoldings={handleReclassifyHoldings}
            onOpenConnections={() => void handleSelectTab('connections')}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'allocation' && (
          <AllocationTab
            key={dataMode}
            rebalancing={rebalancing}
            currency={currency}
            bridge={bridge}
            canEdit={connected && canCallServerTools}
            tickerCategories={tickerCategories}
            availableCategories={availableCategories}
            onRecalculate={async (contributionUsd, mode) => {
              const nextAlloc = { contribution_usd: contributionUsd, mode };
              allocationFiltersRef.current = nextAlloc;
              setAllocationFilters(nextAlloc);
              await fetchTabState('allocation', currency, nextAlloc);
            }}
            onSetTickerCategory={handleSetTickerCategory}
            onImportTickerCategories={handleImportTickerCategories}
            onReclassifyHoldings={handleReclassifyHoldings}
            onSaveAllocationTargets={handleSaveAllocationTargets}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'connections' && (
          <ConnectionsTab
            connections={connections}
            bridge={bridge}
            dataMode={dataMode}
            dataModeResetSeq={dataModeResetSeq}
            modeSwitching={modeSwitching}
            canSync={connected && canCallServerTools}
            syncPending={isSyncRequestPending}
            syncingCountry={
              syncSession?.phase === 'running' && (syncSession.scopeType ?? 'country') === 'country'
                ? syncSession.country
                : null
            }
            syncingInstitutionId={
              syncSession?.phase === 'running' && syncSession.scopeType === 'institution'
                ? (syncSession.institutionId ?? null)
                : null
            }
            browserSyncPendingId={browserSyncPendingId}
            onStartBrowserSync={bridge.canMessage ? handleStartBrowserSync : undefined}
            onSyncCountry={handleRunCountrySync}
            onSyncInstitution={handleRunInstitutionSync}
            onRefresh={(options) =>
              fetchTabState(
                'connections',
                currency,
                options?.recheckKeyring ? { recheck_keyring: true } : undefined,
              )
            }
            onBackupImported={handleBackupImported}
            onPluginUpdateChange={handlePluginUpdateChange}
            onLoadDemo={handleLoadDemo}
            onSwitchToLive={handleSwitchToLive}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'analyst' && (
          <AnalystTab
            key={dataMode}
            performance={analyst}
            currency={currency}
            timeframe={analystFilters.timeframe}
            selectedBenchmarks={analystFilters.benchmarks}
            riskFreeRate={analystFilters.risk_free_rate}
            primaryBenchmark={analystFilters.primary_benchmark ?? null}
            customBenchmark={analystFilters.custom_benchmark ?? null}
            bridge={bridge}
            onChangeFilters={async (timeframe, benchmarks, extras) => {
              const applyAnalystFilters = async (target: AnalystTabFilters): Promise<boolean> => {
                const prev = analystFiltersRef.current;
                const startMode = dataModeRef.current;
                const seq = ++analystFilterSeqRef.current;
                analystFiltersRef.current = target;
                setAnalystFilters(target);
                try {
                  const applied = await fetchTabStateRef.current(
                    'analyst',
                    currencyRef.current,
                    buildAnalystFiltersArg(target),
                    {
                      rethrowOnError: true,
                      onRetry: async () => {
                        try {
                          await applyAnalystFilters(target);
                        } catch {
                          // Error banner is already updated by fetchTabStateRef.current
                        }
                      },
                    },
                  );
                  if (
                    !applied &&
                    mountedRef.current &&
                    dataModeRef.current === startMode &&
                    analystFilterSeqRef.current === seq &&
                    analystFiltersRef.current === target
                  ) {
                    analystFiltersRef.current = prev;
                    setAnalystFilters(prev);
                  }
                  return applied;
                } catch (err) {
                  if (
                    mountedRef.current &&
                    dataModeRef.current === startMode &&
                    analystFilterSeqRef.current === seq &&
                    analystFiltersRef.current === target
                  ) {
                    analystFiltersRef.current = prev;
                    setAnalystFilters(prev);
                  }
                  throw err;
                }
              };
              const prev = analystFiltersRef.current;
              const next: AnalystTabFilters = {
                timeframe,
                benchmarks,
                risk_free_rate:
                  extras && extras.risk_free_rate !== undefined ? extras.risk_free_rate : prev.risk_free_rate,
                primary_benchmark:
                  extras && 'primary_benchmark' in extras ? extras.primary_benchmark : prev.primary_benchmark ?? null,
                custom_benchmark:
                  extras && 'custom_benchmark' in extras ? extras.custom_benchmark : prev.custom_benchmark ?? null,
              };
              return await applyAnalystFilters(next);
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'tax' && (
          <TaxTab
            key={dataMode}
            tlh={tlh}
            taxPlan={taxPlan}
            currency={currency}
            filters={taxFilters}
            bridge={bridge}
            onRecalculate={async (next) => {
              const applyTaxFilters = async (target: TaxTabFilters): Promise<void> => {
                const seq = ++taxFilterSeqRef.current;
                const startMode = dataModeRef.current;
                taxFiltersRef.current = target;
                setTaxFilters(target);
                try {
                  const applied = await fetchTabStateRef.current(
                    'tax',
                    currencyRef.current,
                    buildTaxFiltersArg(target),
                    {
                      rethrowOnError: true,
                      onRetry: async () => {
                        try {
                          await applyTaxFilters(target);
                        } catch {
                          // Error banner is already updated by fetchTabStateRef.current
                        }
                      },
                    },
                  );
                  // Roll back to live committed filters if superseded/abandoned before settling
                  // (whether user left the tab or an authoritative host tool_result superseded it).
                  if (
                    !applied &&
                    mountedRef.current &&
                    dataModeRef.current === startMode &&
                    taxFilterSeqRef.current === seq &&
                    taxFiltersRef.current === target &&
                    committedTaxFiltersRef.current !== target
                  ) {
                    const fallback = committedTaxFiltersRef.current;
                    taxFiltersRef.current = fallback;
                    setTaxFilters(fallback);
                  }
                } catch (err) {
                  if (
                    mountedRef.current &&
                    dataModeRef.current === startMode &&
                    taxFilterSeqRef.current === seq &&
                    taxFiltersRef.current === target
                  ) {
                    const fallback = committedTaxFiltersRef.current;
                    taxFiltersRef.current = fallback;
                    setTaxFilters(fallback);
                  }
                  throw err;
                }
              };
              await applyTaxFilters(next);
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'spending' && (
          <SpendingTab
            key={dataMode}
            spending={spending}
            currency={currency}
            secondaryCurrency={alternateSubtitleCcy}
            filters={spendingFilters}
            bridge={bridge}
            onChangeFilters={async (next) => {
              const applySpendingFilters = async (target: SpendingTabFilters): Promise<void> => {
                const prev = spendingFiltersRef.current;
                const seq = ++spendingFilterSeqRef.current;
                spendingFiltersRef.current = target;
                setSpendingFilters(target);
                try {
                  await fetchTabStateRef.current(
                    'spending',
                    currencyRef.current,
                    buildSpendingFiltersArg(target),
                    {
                      rethrowOnError: true,
                      onRetry: async () => {
                        try {
                          await applySpendingFilters(target);
                        } catch {
                          // Error banner is already updated by fetchTabStateRef.current
                        }
                      },
                    },
                  );
                } catch (err) {
                  if (mountedRef.current && spendingFilterSeqRef.current === seq) {
                    spendingFiltersRef.current = prev;
                    setSpendingFilters(prev);
                  }
                  throw err;
                }
              };
              await applySpendingFilters(next);
            }}
            onRefresh={async () => {
              if (activeTabRef.current !== 'spending') return;
              await fetchTabStateRef.current(
                'spending',
                currencyRef.current,
                buildSpendingFiltersArg(spendingFiltersRef.current),
                { rethrowOnError: true },
              );
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'real_estate' && (
          <RealEstateTab
            key={dataMode}
            realEstate={realEstate}
            currency={currency}
            bridge={bridge}
            period={realEstatePeriod}
            canEdit={connected && canCallServerTools}
            onChangePeriod={async (nextPeriod) => {
              const applyPeriod = async (targetPeriod: string): Promise<void> => {
                const prev = realEstatePeriodRef.current;
                const seq = ++realEstatePeriodSeqRef.current;
                realEstatePeriodRef.current = targetPeriod;
                setRealEstatePeriod(targetPeriod);
                try {
                  await fetchTabStateRef.current(
                    'real_estate',
                    currencyRef.current,
                    { period: targetPeriod },
                    {
                      rethrowOnError: true,
                      onRetry: async () => {
                        try {
                          await applyPeriod(targetPeriod);
                        } catch {
                          // Error banner already updated by fetchTabStateRef.current
                        }
                      },
                    },
                  );
                } catch (err) {
                  if (mountedRef.current && realEstatePeriodSeqRef.current === seq) {
                    realEstatePeriodRef.current = prev;
                    setRealEstatePeriod(prev);
                  }
                  throw err;
                }
              };
              await applyPeriod(nextPeriod);
            }}
            onMutateRealEstate={handleRealEstateMutation}
            onDataUpdated={(nextRe, nextNw) => {
              setRealEstate(nextRe);
              if (typeof nextRe.period === 'string' && nextRe.period.trim()) {
                realEstatePeriodRef.current = nextRe.period.trim().toUpperCase();
                setRealEstatePeriod(nextRe.period.trim().toUpperCase());
              }
              if (nextNw) setNetWorth(nextNw);
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'planning' && (
          <PlanningTab
            key={dataMode}
            accumulation={accumulation}
            drawdown={drawdown}
            currency={currency}
            filters={planningFilters}
            bridge={bridge}
            dataMode={dataMode}
            modeSwitching={modeSwitching}
            onLoadDemo={handleLoadDemo}
            onGoConnections={() => void handleSelectTab('connections')}
            onOpenSettings={(sec) => {
              setSettingsSection(sec);
              setSettingsOpen(true);
            }}
            onRecalculate={async (next) => {
              const applyPlanningFilters = async (target: PlanningTabFilters): Promise<boolean> => {
                const startMode = dataModeRef.current;
                const seq = ++planningFilterSeqRef.current;
                const applied = await fetchTabStateRef.current(
                  'planning',
                  currencyRef.current,
                  { ...target },
                  {
                    rethrowOnError: true,
                    onRetry: async () => {
                      try {
                        await applyPlanningFilters(target);
                      } catch {
                        // Error banner is already updated by fetchTabStateRef.current
                      }
                    },
                  },
                );
                if (
                  applied &&
                  mountedRef.current &&
                  dataModeRef.current === startMode &&
                  planningFilterSeqRef.current === seq
                ) {
                  planningUserEditedRef.current = true;
                  setPlanningFilters(target);
                  return true;
                }
                return false;
              };
              return applyPlanningFilters(next);
            }}
          />
        )}
        </ErrorBoundary>
        </div>
      </main>

      {syncSession && (
        <SyncStatusDrawer
          session={syncSession}
          expanded={syncDrawerExpanded}
          institutionNames={institutionNames}
          institutionConnectors={institutionConnectors}
          browserSyncEligibleIds={browserSyncEligibleIds}
          browserSyncPendingId={browserSyncPendingId}
          browserSyncNotice={drawerBrowserSyncNotice}
          onStartBrowserSync={bridge.canMessage ? handleDrawerBrowserSync : undefined}
          onToggleExpanded={() => setSyncDrawerExpanded((v) => !v)}
          onDismiss={handleDismissSyncDrawer}
        />
      )}

      <SettingsDialog
        open={settingsOpen && !showInlineCard}
        initialSection={settingsSection}
        profile={profile}
        dataMode={dataMode}
        canEdit={connected && canCallServerTools}
        onClose={() => setSettingsOpen(false)}
        onSaveSection={handleSaveProfileSection}
        onSaveError={(message) => setErrorBanner({ message, source: 'action' })}
        onNavigateTab={(tab) => {
          void handleSelectTab(tab);
        }}
      />
    </div>
    </>
  );
};
