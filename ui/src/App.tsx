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
  ShieldCheck,
  Wallet,
} from 'lucide-react';
import { AccountsTab } from './components/AccountsTab';
import { AllocationTab } from './components/AllocationTab';
import { AnalystTab } from './components/AnalystTab';
import { ConnectionsTab } from './components/ConnectionsTab';
import { buildBrowserSyncPrompt } from './components/institutionGuides';
import { OverviewTab } from './components/OverviewTab';
import { PlanningTab } from './components/PlanningTab';
import { RealEstateTab } from './components/RealEstateTab';
import { SpendingTab } from './components/SpendingTab';
import { SyncStatusDrawer, parseSyncResponse } from './components/SyncStatusDrawer';
import { TaxTab } from './components/TaxTab';
import {
  AccountUpdateRequest,
  AccountsOverviewReport,
  AccumulationPlanReport,
  AllocationTargetInput,
  ConnectionsPayload,
  CurrencyCode,
  DrawdownSimulationReport,
  HostBridge,
  ImportTickerCategoriesRequest,
  ImportTickerCategoriesResult,
  NetWorthSummary,
  PlanningTabFilters,
  PortfolioPerformance,
  RealEstateSummaryReport,
  RebalancingPlan,
  ReclassifyHoldingsResult,
  SetTickerCategoryRequest,
  SetTickerCategoryResult,
  SpendingAnalysisReport,
  SpendingTabFilters,
  SyncSessionState,
  SyncTargetPreview,
  TabId,
  TaxLossHarvestingReport,
  TaxPlanSimulation,
  TaxTabFilters,
  TickerCategoryMapping,
  TimeframeId,
  isSafeHttpUrl,
} from './types';
export { isSafeHttpUrl } from './types';

interface AppProps {
  /** Optional injected bridge for unit testing without an iframe host. */
  testBridge?: HostBridge;
  initialState?: {
    active_tab?: TabId;
    currency?: CurrencyCode;
    data_mode?: 'demo' | 'live';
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
  };
}

function buildTaxFiltersArg(f: TaxTabFilters): Record<string, unknown> {
  const out: Record<string, unknown> = {
    min_loss_usd: f.min_loss_usd,
    min_loss_pct: f.min_loss_pct,
    roth_conversion_usd: f.roth_conversion_usd,
    gain_harvest_target_usd: f.gain_harvest_target_usd,
  };
  if (f.tax_residency_pack) {
    out.tax_residency_pack = f.tax_residency_pack;
  }
  return out;
}

function buildSpendingFiltersArg(f: SpendingTabFilters): Record<string, unknown> {
  const out: Record<string, unknown> = {
    window: f.window,
    include_pending: f.include_pending,
  };
  if (f.category && f.category.trim()) {
    out.category = f.category.trim();
  }
  return out;
}

const TABS: Array<{ id: TabId; label: string; icon: React.ReactNode }> = [
  { id: 'overview', label: 'Overview', icon: <Landmark size={13} aria-hidden="true" /> },
  { id: 'accounts', label: 'Accounts', icon: <Wallet size={13} aria-hidden="true" /> },
  { id: 'allocation', label: 'Allocation', icon: <PieChart size={13} aria-hidden="true" /> },
  { id: 'connections', label: 'Connections', icon: <Plug size={13} aria-hidden="true" /> },
  { id: 'analyst', label: 'Analyst', icon: <LineChart size={13} aria-hidden="true" /> },
  { id: 'tax', label: 'Tax & TLH', icon: <Scale size={13} aria-hidden="true" /> },
  { id: 'spending', label: 'Spending', icon: <Receipt size={13} aria-hidden="true" /> },
  { id: 'real_estate', label: 'Real Estate', icon: <Building2 size={13} aria-hidden="true" /> },
  { id: 'planning', label: 'Planning', icon: <Compass size={13} aria-hidden="true" /> },
];

const EXPECTED_TAB_KEYS: Record<TabId, readonly string[]> = {
  overview: ['net_worth'],
  accounts: ['accounts_overview'],
  allocation: ['rebalancing'],
  connections: ['connections'],
  analyst: ['analyst'],
  tax: ['tlh', 'tax_plan'],
  spending: ['spending'],
  real_estate: ['real_estate'],
  planning: ['accumulation', 'drawdown'],
};

const TAB_LABELS: Record<TabId, string> = Object.fromEntries(
  TABS.map((t) => [t.id, t.label]),
) as Record<TabId, string>;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

export function isTabId(value: unknown): value is TabId {
  return typeof value === 'string' && Object.prototype.hasOwnProperty.call(EXPECTED_TAB_KEYS, value);
}

export function getMissingTabKeys(tab: TabId, data: Record<string, unknown>): string[] {
  return EXPECTED_TAB_KEYS[tab].filter((key) => !isPlainObject(data[key]));
}

export function buildIncompletePayloadMessage(tab: TabId, missingKeys: string[]): string {
  return (
    `Unable to load ${TAB_LABELS[tab]} data: the MCP server returned an incomplete response ` +
    `(missing ${missingKeys.join(', ')}). If the plugin was recently updated, refresh or restart ` +
    `the Financial Planner MCP server and reopen this pane.`
  );
}

function extractErrorText(res: Record<string, unknown>): string {
  if (Array.isArray(res.content)) {
    const texts = res.content
      .filter((c): c is { type: string; text: string } => Boolean(c && typeof c === 'object' && 'text' in c))
      .map((c) => String(c.text));
    if (texts.length > 0) return texts.join(' ');
  }
  return 'Tool execution failed.';
}

export function extractStructured(result: unknown): Record<string, unknown> {
  if (!isPlainObject(result)) return {};
  const r = result;
  if (r.isError === true) {
    throw new Error(extractErrorText(r));
  }
  if (isPlainObject(r.structuredContent)) {
    return r.structuredContent;
  }
  if (Array.isArray(r.content)) {
    const firstText = r.content.find(
      (c): c is { type: string; text: string } =>
        Boolean(c && typeof c === 'object' && (c as { type?: string }).type === 'text'),
    );
    if (firstText?.text) {
      try {
        const parsed: unknown = JSON.parse(firstText.text);
        return isPlainObject(parsed) ? parsed : {};
      } catch {
        return {};
      }
    }
  }
  return r;
}

export const EXPECTED_SERVER_API_VERSION = 9;

export const REQUIRED_APP_TOOLS: readonly string[] = [
  'app_get_dashboard_state',
  'app_save_profile_settings',
  'app_add_gdrive_folder',
  'app_remove_gdrive_folder',
  'app_add_institution',
  'app_toggle_institution',
  'app_delete_institution',
  'app_update_account',
  'app_set_ticker_category',
  'app_import_ticker_categories',
  'app_reclassify_holdings',
  'app_enable_banking_list_aspsps',
  'app_enable_banking_start_auth',
  'app_enable_banking_complete_auth',
  'app_robinhood_start_auth',
  'app_robinhood_complete_auth',
  'app_plaid_start_link',
  'app_plaid_complete_link',
  'app_store_credential',
  'app_update_category_rule',
  'app_delete_category_rule',
  'app_categorize_transactions',
  'app_preview_category_rule',
  'app_list_backups',
  'app_export_backup',
  'app_inspect_backup',
  'app_import_backup',
  'app_upsert_property',
  'app_delete_property',
  'app_upsert_mortgage',
  'app_delete_mortgage',
  'app_upsert_property_portal',
  'app_delete_property_portal',
  'app_upsert_property_ledger_entry',
  'app_delete_property_ledger_entry',
];

export const RESTART_SERVER_GUIDANCE =
  'Restart "financial-planner_planner" in Antigravity MCP Servers settings (or reload the Antigravity window), then reopen this pane.';

const MISSING_TOOL_NAMED_RE =
  /(?:tool\s+["'`]?([a-z0-9_.-]+)["'`]?\s+not\s+found|unknown\s+tool(?:\s*:\s*|\s+)["'`]?([a-z0-9_.-]+)["'`]?|no\s+tool\s+named\s+["'`]?([a-z0-9_.-]+)["'`]?)/i;
const METHOD_NOT_FOUND_RE = /\bmethod\s+not\s+found\b/i;
const KNOWN_LOCAL_TOOL_RE =
  /^(?:app_[a-z0-9_]+|open_financial_dashboard|get_net_worth_summary|get_accounts_overview|analyze_rebalancing|analyze_portfolio_performance|analyze_tax_loss_harvesting|simulate_tax_plan|analyze_spending|get_real_estate_summary|manage_real_estate_asset|simulate_working_years_plan|simulate_retirement_drawdown|get_connections_status|sync_sources|import_sheets_bootstrap|ingest_documents|record_parsed_statement|load_demo_data|switch_data_mode|export_database_backup|inspect_database_backup|import_database_backup)$/;

function isLocalServerTool(name: string, attemptedTool?: string): boolean {
  return Boolean(name) && (KNOWN_LOCAL_TOOL_RE.test(name) || (Boolean(attemptedTool) && name === attemptedTool));
}

export function extractMissingServerTool(err: unknown, fallbackToolName?: string): string | null {
  const msg = err instanceof Error ? err.message : String(err ?? '');
  const named = MISSING_TOOL_NAMED_RE.exec(msg);
  if (named) {
    const candidate = named[1] || named[2] || named[3] || '';
    if (candidate && isLocalServerTool(candidate, fallbackToolName)) {
      return candidate;
    }
    return null;
  }
  if (METHOD_NOT_FOUND_RE.test(msg)) {
    if (fallbackToolName && KNOWN_LOCAL_TOOL_RE.test(fallbackToolName)) {
      return fallbackToolName;
    }
    return null;
  }
  return null;
}

export function buildStaleServerMessage(reason: string): string {
  return `MCP Server Restart Required: ${reason} ${RESTART_SERVER_GUIDANCE}`;
}

function findMissingRequiredTools(rawTools: unknown): string[] | null {
  if (!Array.isArray(rawTools)) return null;
  const available = new Set(rawTools.filter((t): t is string => typeof t === 'string'));
  return REQUIRED_APP_TOOLS.filter((t) => !available.has(t));
}

export function detectStaleServerPayload(
  data: Record<string, unknown>,
  source: 'dashboard_state' | 'tool_result',
): 'current' | 'unknown' | string {
  const rawVer = data.server_api_version;
  const missingTools = findMissingRequiredTools(data.server_app_tools);

  if (rawVer !== undefined) {
    if (typeof rawVer !== 'number' || !Number.isFinite(rawVer) || rawVer < EXPECTED_SERVER_API_VERSION) {
      return buildStaleServerMessage(
        `The running MCP server API (v${String(rawVer)}) is older than this dashboard UI (requires v${EXPECTED_SERVER_API_VERSION}).`,
      );
    }
    if (missingTools && missingTools.length > 0) {
      return buildStaleServerMessage(
        `The running MCP server is missing required dashboard tool(s): ${missingTools.join(', ')}.`,
      );
    }
    return 'current';
  }

  if (missingTools && missingTools.length > 0) {
    return buildStaleServerMessage(
      `The running MCP server is missing required dashboard tool(s): ${missingTools.join(', ')}.`,
    );
  }

  // Real pre-v2 server responses always include `profile` on `app_get_dashboard_state`
  // or all three core sections (`net_worth`, `rebalancing`, `connections`) on `open_financial_dashboard`.
  const looksLikeLegacyDashboardState = source === 'dashboard_state' && isPlainObject(data.profile);
  const looksLikeLegacyToolResult =
    source === 'tool_result' &&
    isPlainObject(data.net_worth) &&
    isPlainObject(data.rebalancing) &&
    isPlainObject(data.connections);

  if (looksLikeLegacyDashboardState || looksLikeLegacyToolResult) {
    return buildStaleServerMessage(
      `The running MCP server predates dashboard API v${EXPECTED_SERVER_API_VERSION} and may be missing recently added tools.`,
    );
  }

  return 'unknown';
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
  retryAction?: () => Promise<void>;
  retryLabel?: string;
}

interface StaleServerNoticeState {
  message: string;
  missingTool?: string;
}

export const App: React.FC<AppProps> = ({ testBridge, initialState }) => {
  const [activeTab, setActiveTab] = useState<TabId>(initialState?.active_tab || 'overview');
  const [currency, setCurrency] = useState<CurrencyCode>(initialState?.currency || 'USD');
  const [dataMode, setDataMode] = useState<'demo' | 'live'>(initialState?.data_mode || 'live');
  const [netWorth, setNetWorth] = useState<NetWorthSummary | null>(initialState?.net_worth || null);
  const [accountsOverview, setAccountsOverview] = useState<AccountsOverviewReport | null>(
    initialState?.accounts_overview || null,
  );
  const [accountsFocusInstitutionId, setAccountsFocusInstitutionId] = useState<string | null>(null);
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
  const [allocationFilters, setAllocationFilters] = useState<{
    contribution_usd: number;
    mode: RebalancingPlan['mode'];
  }>({
    contribution_usd: initialState?.rebalancing?.contribution_usd ?? 0,
    mode: initialState?.rebalancing?.mode ?? 'cash_only',
  });
  const [analystFilters, setAnalystFilters] = useState<{
    timeframe: TimeframeId;
    benchmarks: string[];
  }>({
    timeframe: initialState?.analyst?.timeframe ?? '1Y',
    benchmarks:
      initialState?.analyst?.benchmarks.map((b) => b.symbol) ?? ['^GSPC', '^NDX'],
  });
  const [taxFilters, setTaxFilters] = useState<TaxTabFilters>({
    min_loss_usd: initialState?.tlh?.min_loss_usd ?? 500,
    min_loss_pct: initialState?.tlh?.min_loss_pct ?? 5,
    tax_residency_pack:
      initialState?.tlh?.tax_residency_pack ?? initialState?.tax_plan?.tax_residency_pack ?? '',
    roth_conversion_usd:
      initialState?.tax_plan?.roth_conversion_plan?.requested_conversion_usd ?? 0,
    gain_harvest_target_usd: 0,
  });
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
    annual_spend_usd:
      typeof initialState?.drawdown?.inputs?.annual_spend_usd === 'number'
        ? initialState.drawdown.inputs.annual_spend_usd
        : 45000,
    annual_spend_eur:
      typeof initialState?.drawdown?.inputs?.annual_spend_eur === 'number'
        ? initialState.drawdown.inputs.annual_spend_eur
        : 42000,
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
  const [errorBanner, setErrorBanner] = useState<ErrorBannerState | null>(null);
  const [staleServerNotice, setStaleServerNotice] = useState<StaleServerNoticeState | null>(null);
  const [profileReloadWarning, setProfileReloadWarning] = useState<string | null>(null);
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);
  const [lastRefreshedAtByTab, setLastRefreshedAtByTab] = useState<Partial<Record<TabId, string>>>({});
  const [syncSession, setSyncSession] = useState<SyncSessionState | null>(null);
  const [syncDrawerExpanded, setSyncDrawerExpanded] = useState<boolean>(true);
  const [isSyncRequestPending, setIsSyncRequestPending] = useState<boolean>(false);
  const [browserSyncPendingId, setBrowserSyncPendingId] = useState<string | null>(null);
  const [drawerBrowserSyncNotice, setDrawerBrowserSyncNotice] = useState<string | null>(null);
  const browserSyncPendingRef = useRef<string | null>(null);
  const browserSyncSeqRef = useRef<number>(0);

  const refreshDescId = useId();
  const refreshButtonRef = useRef<HTMLButtonElement | null>(null);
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
  const connectionsRef = useRef<ConnectionsPayload | null>(connections);
  const syncSeqRef = useRef<number>(0);
  const syncSessionRunningRef = useRef<boolean>(false);
  const pendingSyncCountRef = useRef<number>(0);
  const syncTriggerRef = useRef<HTMLButtonElement | null>(null);
  const currencyInitializedRef = useRef<boolean>(Boolean(initialState?.currency));
  const connectedRef = useRef<boolean>(Boolean(testBridge));
  const serverToolsAvailableRef = useRef<boolean>(Boolean(testBridge));
  const planningUserEditedRef = useRef<boolean>(false);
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
      options?: { manualRefresh?: boolean; rethrowOnError?: boolean; onRetry?: () => Promise<void> },
    ) => Promise<void>
  >(async () => {});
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

  const clearSyncSession = useCallback(() => {
    syncSeqRef.current += 1;
    syncSessionRunningRef.current = false;
    syncTriggerRef.current = null;
    browserSyncSeqRef.current += 1;
    browserSyncPendingRef.current = null;
    if (mountedRef.current) {
      setSyncSession(null);
      setBrowserSyncPendingId(null);
      setDrawerBrowserSyncNotice(null);
    }
  }, []);

  const clearManualRefresh = useCallback(() => {
    refreshReqIdRef.current = null;
    isRefreshingRef.current = false;
    if (mountedRef.current) {
      setIsRefreshing(false);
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

  const applyPayload = useCallback(
    (data: Record<string, unknown>, source: 'dashboard_state' | 'tool_result' = 'dashboard_state') => {
      if (isTabId(data.active_tab)) {
        activeTabRef.current = data.active_tab;
        setActiveTab(data.active_tab);
      }
      if (data.currency === 'USD' || data.currency === 'EUR') {
        currencyRef.current = data.currency;
        currencyInitializedRef.current = true;
        setCurrency(data.currency);
      }
      if (source === 'tool_result') {
        setAccountsFocusInstitutionId(null);
        setAccountsFocusNonce((n) => n + 1);
      }
      if (data.data_mode === 'demo' || data.data_mode === 'live') {
        if (data.data_mode !== dataModeRef.current) {
          dataModeRef.current = data.data_mode;
          clearSyncSession();
          setAccountsOverview(null);
          setAccountsFocusInstitutionId(null);
          setRebalancing(null);
          setTickerCategories([]);
          setAvailableCategories([]);
          const clearedAllocation: { contribution_usd: number; mode: RebalancingPlan['mode'] } = {
            contribution_usd: 0,
            mode: 'cash_only',
          };
          allocationFiltersRef.current = clearedAllocation;
          setAllocationFilters(clearedAllocation);
          const clearedSpending: SpendingTabFilters = {
            window: source === 'tool_result' ? '90D' : spendingFiltersRef.current.window,
            include_pending: spendingFiltersRef.current.include_pending,
          };
          spendingFilterSeqRef.current += 1;
          spendingFiltersRef.current = clearedSpending;
          setSpendingFilters(clearedSpending);
          realEstatePeriodSeqRef.current += 1;
          realEstatePeriodRef.current = 'TTM';
          setRealEstatePeriod('TTM');
          setRealEstate(null);
        }
        setDataMode(data.data_mode);
      }
      if (isPlainObject(data.net_worth)) setNetWorth(data.net_worth as unknown as NetWorthSummary);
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
      }
      if (isPlainObject(data.analyst)) {
        const perf = data.analyst as unknown as PortfolioPerformance;
        setAnalyst(perf);
        setAnalystFilters((prev) => ({
          timeframe: perf.timeframe,
          benchmarks: perf.benchmarks.length > 0 ? perf.benchmarks.map((b) => b.symbol) : prev.benchmarks,
        }));
      }
      if (isPlainObject(data.tlh)) {
        const report = data.tlh as unknown as TaxLossHarvestingReport;
        setTlh(report);
        setTaxFilters((prev) => ({
          ...prev,
          tax_residency_pack: prev.tax_residency_pack || report.tax_residency_pack,
        }));
      }
      if (isPlainObject(data.tax_plan)) {
        const plan = data.tax_plan as unknown as TaxPlanSimulation;
        setTaxPlan(plan);
        setTaxFilters((prev) => ({
          ...prev,
          tax_residency_pack: prev.tax_residency_pack || plan.tax_residency_pack,
        }));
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
            annual_spend_usd:
              typeof dd.inputs.annual_spend_usd === 'number' ? dd.inputs.annual_spend_usd : prev.annual_spend_usd,
            annual_spend_eur:
              typeof dd.inputs.annual_spend_eur === 'number' ? dd.inputs.annual_spend_eur : prev.annual_spend_eur,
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
    [clearSyncSession],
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

  const fetchTabState = useCallback(
    async (
      tab: TabId,
      ccy: CurrencyCode | null,
      filters?: Record<string, unknown>,
      options?: { manualRefresh?: boolean; rethrowOnError?: boolean; onRetry?: () => Promise<void> },
    ) => {
      const reqId = ++requestSeqRef.current;
      const isManual = Boolean(options?.manualRefresh);
      if (isManual) {
        refreshReqIdRef.current = reqId;
        isRefreshingRef.current = true;
        setIsRefreshing(true);
      } else {
        clearManualRefresh();
      }
      let incompleteErr: Error | null = null;
      try {
        setErrorBanner((prev) => (prev?.source === 'payload' ? null : prev));
        const effectiveFilters =
          filters ??
          (tab === 'allocation'
            ? { ...allocationFiltersRef.current }
            : tab === 'analyst'
              ? { ...analystFilters }
              : tab === 'tax'
                ? buildTaxFiltersArg(taxFilters)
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
        if (!mountedRef.current || reqId !== requestSeqRef.current) return;
        applyPayload(data);
        evaluateServerStatus(data, 'dashboard_state');
        if (typeof data.profile_reload_warning === 'string' && data.profile_reload_warning.trim()) {
          setProfileReloadWarning(data.profile_reload_warning);
        } else {
          setProfileReloadWarning(null);
        }
        const missingKeys = getMissingTabKeys(tab, data);
        if (missingKeys.length > 0) {
          const incompleteMsg = buildIncompletePayloadMessage(tab, missingKeys);
          setErrorBanner({
            message: incompleteMsg,
            source: 'payload',
            tab,
            retryAction: options?.onRetry ?? (() => fetchTabStateRef.current(tab, ccy, filters)),
            retryLabel: `Retry loading ${TAB_LABELS[tab]}`,
          });
          if (options?.rethrowOnError) {
            incompleteErr = new Error(incompleteMsg);
          }
        } else {
          markTabLoaded(tab);
        }
      } catch (err) {
        if (!mountedRef.current || reqId !== requestSeqRef.current) return;
        setErrorBanner({
          message: `Unable to load ${TAB_LABELS[tab]} data: ${err instanceof Error ? err.message : String(err)}`,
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
    },
    [
      bridge,
      applyPayload,
      clearManualRefresh,
      evaluateServerStatus,
      markTabLoaded,
      analystFilters,
      taxFilters,
      planningFilters,
    ],
  );
  fetchTabStateRef.current = fetchTabState;

  useEffect(() => {
    if (testBridge) return;
    let disposed = false;
    let emptyToolResultBeforeConnect = false;
    const mcpApp = new McpApp({ name: 'Financial Planner', version: '0.1.0' }, {});
    appRef.current = mcpApp;

    // Register handlers BEFORE connecting so no host notifications are missed.
    mcpApp.ontoolinput = () => {
      if (!disposed) setErrorBanner((prev) => (prev?.source === 'payload' ? null : prev));
    };
    mcpApp.ontoolresult = (result) => {
      if (disposed) return;
      try {
        const parsed = extractStructured(result);
        const hasPayloadKeys = Object.keys(parsed).length > 0;
        if (!hasPayloadKeys) {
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
          message: err instanceof Error ? err.message : String(err),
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
                arguments: { tab: targetTab, filters: {} },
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
            message: `Host connection failed: ${err instanceof Error ? err.message : String(err)}`,
            source: 'connection',
          });
        }
      });

    return () => {
      disposed = true;
      connectedRef.current = false;
      serverToolsAvailableRef.current = false;
      appRef.current = null;
      if (typeof mcpApp.close === 'function') {
        void mcpApp.close().catch(() => {});
      }
    };
  }, [testBridge, applyPayload, clearManualRefresh, evaluateServerStatus, markTabLoaded, reportMissingToolIfDetected]);

  const handleRefresh = async () => {
    if (!connectedRef.current || !serverToolsAvailableRef.current || isRefreshingRef.current) return;
    staleNoticeDismissedRef.current = false;
    const effectiveCcy = currencyInitializedRef.current ? currencyRef.current : null;
    await fetchTabStateRef.current(activeTabRef.current, effectiveCcy, undefined, { manualRefresh: true });
  };

  const handleSelectTab = async (tab: TabId) => {
    setAccountsFocusInstitutionId(null);
    activeTabRef.current = tab;
    setActiveTab(tab);
    if (connected && canCallServerTools) {
      await fetchTabState(tab, currency);
    }
  };

  const handleSelectInstitutionFromOverview = useCallback((institutionId: string) => {
    setAccountsFocusInstitutionId(institutionId);
    setAccountsFocusNonce((n) => n + 1);
    activeTabRef.current = 'accounts';
    setActiveTab('accounts');
    if (connectedRef.current && serverToolsAvailableRef.current) {
      void fetchTabStateRef.current('accounts', currencyRef.current);
    }
  }, []);

  const handleUpdateAccount = useCallback(
    async (req: AccountUpdateRequest) => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error('Account editing is unavailable because host server tools are disabled.');
      }
      const startMode = dataModeRef.current;
      const reqCurrency = req.currency ?? currencyRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();

      const args: Record<string, unknown> = {
        account_id: req.account_id,
        currency: reqCurrency,
      };
      if (req.display_name !== undefined) args.display_name = req.display_name;
      if (req.account_type !== undefined) args.account_type = req.account_type;
      if (req.tax_bucket !== undefined) args.tax_bucket = req.tax_bucket;
      if (req.institution_id !== undefined) args.institution_id = req.institution_id;
      if (req.include_in_net_worth !== undefined) args.include_in_net_worth = req.include_in_net_worth;
      if (req.reset_overrides !== undefined) args.reset_overrides = req.reset_overrides;

      const res = await bridge.callServerTool('app_update_account', args);
      if (!mountedRef.current || dataModeRef.current !== startMode) return;
      if (seq !== requestSeqRef.current || currencyRef.current !== reqCurrency) {
        if (activeTabRef.current === 'accounts' || activeTabRef.current === 'overview') {
          void fetchTabStateRef.current(activeTabRef.current, currencyRef.current);
        }
        return;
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
    [bridge, clearManualRefresh],
  );

  const handleRealEstateMutation = useCallback(
    async (toolName: string, args: Record<string, unknown>): Promise<Record<string, unknown>> => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error('Real estate editing is unavailable because host server tools are disabled.');
      }
      const startMode = dataModeRef.current;
      const reqCurrency = currencyRef.current;
      const reqPeriod = realEstatePeriodRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();

      const res = await bridge.callServerTool(toolName, {
        ...args,
        currency: reqCurrency,
        period: reqPeriod,
      });
      if (!mountedRef.current || dataModeRef.current !== startMode) return res;
      if (
        seq !== requestSeqRef.current ||
        currencyRef.current !== reqCurrency ||
        realEstatePeriodRef.current !== reqPeriod
      ) {
        if (activeTabRef.current === 'real_estate' || activeTabRef.current === 'overview') {
          void fetchTabStateRef.current(activeTabRef.current, currencyRef.current);
        }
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
    [bridge, clearManualRefresh],
  );

  const applyCategoryMutationResponse = useCallback(
    async (
      res: Record<string, unknown>,
      startMode: 'demo' | 'live',
      seq: number,
      reqCurrency: CurrencyCode,
    ) => {
      if (!mountedRef.current || dataModeRef.current !== startMode) return;
      if (seq !== requestSeqRef.current || currencyRef.current !== reqCurrency) {
        if (activeTabRef.current === 'accounts' || activeTabRef.current === 'allocation') {
          void fetchTabStateRef.current(activeTabRef.current, currencyRef.current);
        }
        return;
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
    [],
  );

  const handleSetTickerCategory = useCallback(
    async (req: SetTickerCategoryRequest): Promise<SetTickerCategoryResult> => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error('Category editing is unavailable because host server tools are disabled.');
      }
      const startMode = dataModeRef.current;
      const reqCurrency = currencyRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();

      const args: Record<string, unknown> = {
        ticker: req.ticker,
        currency: reqCurrency,
        allocation_filters: { ...allocationFiltersRef.current },
      };
      if (req.category !== undefined) args.category = req.category;
      if (req.reset_to_auto !== undefined) args.reset_to_auto = req.reset_to_auto;

      const res = await bridge.callServerTool('app_set_ticker_category', args);
      await applyCategoryMutationResponse(res, startMode, seq, reqCurrency);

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
    [bridge, clearManualRefresh, applyCategoryMutationResponse],
  );

  const handleImportTickerCategories = useCallback(
    async (req: ImportTickerCategoriesRequest): Promise<ImportTickerCategoriesResult> => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error('Category import is unavailable because host server tools are disabled.');
      }
      const startMode = dataModeRef.current;
      const reqCurrency = currencyRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();

      const args: Record<string, unknown> = {
        apply_auto_reclassify: Boolean(req.apply_auto_reclassify),
        currency: reqCurrency,
        allocation_filters: { ...allocationFiltersRef.current },
      };
      if (req.mappings !== undefined) args.mappings = req.mappings;
      if (req.raw_text !== undefined) args.raw_text = req.raw_text;

      const res = await bridge.callServerTool('app_import_ticker_categories', args);
      await applyCategoryMutationResponse(res, startMode, seq, reqCurrency);

      return {
        imported_count: typeof res.imported_count === 'number' ? res.imported_count : 0,
        holdings_updated: typeof res.holdings_updated === 'number' ? res.holdings_updated : 0,
        skipped_rows: typeof res.skipped_rows === 'number' ? res.skipped_rows : 0,
        warnings: Array.isArray(res.warnings) ? res.warnings.map((w) => String(w)) : [],
        reclassified_count: typeof res.reclassified_count === 'number' ? res.reclassified_count : 0,
      };
    },
    [bridge, clearManualRefresh, applyCategoryMutationResponse],
  );

  const handleReclassifyHoldings = useCallback(async (): Promise<ReclassifyHoldingsResult> => {
    if (!connectedRef.current || !serverToolsAvailableRef.current) {
      throw new Error('Auto-categorize is unavailable because host server tools are disabled.');
    }
    const startMode = dataModeRef.current;
    const reqCurrency = currencyRef.current;
    const seq = ++requestSeqRef.current;
    clearManualRefresh();

    const res = await bridge.callServerTool('app_reclassify_holdings', {
      currency: reqCurrency,
      allocation_filters: { ...allocationFiltersRef.current },
    });
    await applyCategoryMutationResponse(res, startMode, seq, reqCurrency);

    return {
      updated_count: typeof res.updated_count === 'number' ? res.updated_count : 0,
      unchanged_count: typeof res.unchanged_count === 'number' ? res.unchanged_count : 0,
      locked_count: typeof res.locked_count === 'number' ? res.locked_count : 0,
      changes: Array.isArray(res.changes)
        ? res.changes.filter((c): c is Record<string, unknown> => isPlainObject(c))
        : [],
    };
  }, [bridge, clearManualRefresh, applyCategoryMutationResponse]);

  const handleSaveAllocationTargets = useCallback(
    async (targets: AllocationTargetInput[]): Promise<void> => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        throw new Error('Saving allocation targets is unavailable because host server tools are disabled.');
      }
      const startMode = dataModeRef.current;
      const reqCurrency = currencyRef.current;
      const seq = ++requestSeqRef.current;
      clearManualRefresh();

      const res = await bridge.callServerTool('app_save_profile_settings', {
        section: 'allocation_targets',
        payload: {
          targets,
          allocation_filters: { ...allocationFiltersRef.current },
        },
      });
      await applyCategoryMutationResponse(res, startMode, seq, reqCurrency);
    },
    [bridge, clearManualRefresh, applyCategoryMutationResponse],
  );

  const handleTabKeyDown = (e: React.KeyboardEvent, idx: number) => {
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      const next = TABS[(idx + 1) % TABS.length];
      void handleSelectTab(next.id);
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      const prev = TABS[(idx - 1 + TABS.length) % TABS.length];
      void handleSelectTab(prev.id);
    }
  };

  const handleToggleCurrency = async (next: CurrencyCode) => {
    currencyRef.current = next;
    currencyInitializedRef.current = true;
    setCurrency(next);
    if (connected && canCallServerTools) {
      await fetchTabState(activeTab, next);
    }
  };

  const handleLoadDemo = async () => {
    try {
      setErrorBanner(null);
      await bridge.callServerTool('load_demo_data', { reset: true });
      planningUserEditedRef.current = false;
      const clearedSpending: SpendingTabFilters = {
        window: spendingFiltersRef.current.window,
        include_pending: spendingFiltersRef.current.include_pending,
      };
      spendingFilterSeqRef.current += 1;
      spendingFiltersRef.current = clearedSpending;
      setSpendingFilters(clearedSpending);
      realEstatePeriodSeqRef.current += 1;
      realEstatePeriodRef.current = 'TTM';
      setRealEstatePeriod('TTM');
      setRealEstate(null);
      dataModeRef.current = 'demo';
      clearSyncSession();
      setAccountsOverview(null);
      setAccountsFocusInstitutionId(null);
      setRebalancing(null);
      setTickerCategories([]);
      setAvailableCategories([]);
      const clearedAllocation: { contribution_usd: number; mode: RebalancingPlan['mode'] } = {
        contribution_usd: 0,
        mode: 'cash_only',
      };
      allocationFiltersRef.current = clearedAllocation;
      setAllocationFilters(clearedAllocation);
      setDataMode('demo');
      await fetchTabStateRef.current(
        activeTabRef.current,
        currencyRef.current,
        activeTabRef.current === 'spending' ? buildSpendingFiltersArg(clearedSpending) : undefined,
      );
    } catch (err) {
      setErrorBanner({
        message: `Could not load demo dataset: ${err instanceof Error ? err.message : String(err)}`,
        source: 'action',
        retryAction: handleLoadDemo,
        retryLabel: 'Retry loading demo dataset',
      });
    }
  };

  const handleSwitchToLive = async () => {
    try {
      setErrorBanner(null);
      await bridge.callServerTool('switch_data_mode', { mode: 'live' });
      planningUserEditedRef.current = false;
      const clearedSpending: SpendingTabFilters = {
        window: spendingFiltersRef.current.window,
        include_pending: spendingFiltersRef.current.include_pending,
      };
      spendingFilterSeqRef.current += 1;
      spendingFiltersRef.current = clearedSpending;
      setSpendingFilters(clearedSpending);
      realEstatePeriodSeqRef.current += 1;
      realEstatePeriodRef.current = 'TTM';
      setRealEstatePeriod('TTM');
      setRealEstate(null);
      dataModeRef.current = 'live';
      clearSyncSession();
      setAccountsOverview(null);
      setAccountsFocusInstitutionId(null);
      setRebalancing(null);
      setTickerCategories([]);
      setAvailableCategories([]);
      const clearedAllocation: { contribution_usd: number; mode: RebalancingPlan['mode'] } = {
        contribution_usd: 0,
        mode: 'cash_only',
      };
      allocationFiltersRef.current = clearedAllocation;
      setAllocationFilters(clearedAllocation);
      setDataMode('live');
      await fetchTabStateRef.current(
        activeTabRef.current,
        currencyRef.current,
        activeTabRef.current === 'spending' ? buildSpendingFiltersArg(clearedSpending) : undefined,
      );
    } catch (err) {
      setErrorBanner({
        message: `Could not switch to live ledger: ${err instanceof Error ? err.message : String(err)}`,
        source: 'action',
        retryAction: handleSwitchToLive,
        retryLabel: 'Retry switching to live ledger',
      });
    }
  };

  const handleBackupImported = async (mode: 'full' | 'connections_only' | 'credentials_only') => {
    if (mode === 'full' || mode === 'connections_only') {
      planningUserEditedRef.current = false;
      setAccountsOverview(null);
      setAccountsFocusInstitutionId(null);
      setRebalancing(null);
      setTlh(null);
      setTaxPlan(null);
      setAccumulation(null);
      setDrawdown(null);
      setAvailableCategories([]);
      setTaxFilters((prev) => ({ ...prev, tax_residency_pack: '' }));
    }
    if (mode === 'full') {
      const clearedSpending: SpendingTabFilters = {
        window: spendingFiltersRef.current.window,
        include_pending: spendingFiltersRef.current.include_pending,
      };
      spendingFilterSeqRef.current += 1;
      spendingFiltersRef.current = clearedSpending;
      setSpendingFilters(clearedSpending);
      clearSyncSession();
      setNetWorth(null);
      setAnalyst(null);
      setSpending(null);
      realEstatePeriodSeqRef.current += 1;
      realEstatePeriodRef.current = 'TTM';
      setRealEstatePeriod('TTM');
      setRealEstate(null);
      setTickerCategories([]);
      const clearedAllocation: { contribution_usd: number; mode: RebalancingPlan['mode'] } = {
        contribution_usd: 0,
        mode: 'cash_only',
      };
      allocationFiltersRef.current = clearedAllocation;
      setAllocationFilters(clearedAllocation);
    }
    await fetchTabStateRef.current('connections', currencyRef.current);
  };

  const executeSyncRequest = useCallback(
    async ({
      scopeType,
      country,
      countryLabel,
      institutionId,
      institutionName,
      force,
      ipPreflightEnabled,
      targets,
      toolArgs,
      triggerEl,
    }: {
      scopeType: 'country' | 'institution';
      country: string;
      countryLabel: string;
      institutionId: string | null;
      institutionName: string | null;
      force: boolean;
      ipPreflightEnabled: boolean;
      targets: SyncTargetPreview[];
      toolArgs: Record<string, unknown>;
      triggerEl?: HTMLButtonElement | null;
    }) => {
      if (!connectedRef.current || !serverToolsAvailableRef.current) {
        const now = Date.now();
        const seq = ++syncSeqRef.current;
        syncSessionRunningRef.current = false;
        syncTriggerRef.current = triggerEl ?? null;
        setSyncSession({
          id: seq,
          phase: 'error',
          scopeType,
          country,
          countryLabel,
          institutionId,
          institutionName,
          force,
          ipPreflightEnabled,
          startedAtMs: now,
          finishedAtMs: now,
          targets: [],
          overallStatus: null,
          detectedIpCountry: null,
          results: [],
          errorMessage: !connectedRef.current
            ? 'Sync unavailable: dashboard is not connected to the MCP host.'
            : 'Sync unavailable: host server tools are disabled.',
        });
        setSyncDrawerExpanded(true);
        return;
      }

      const seq = ++syncSeqRef.current;
      const startMode = dataModeRef.current;
      const startedAtMs = Date.now();
      let shouldRefresh = false;

      pendingSyncCountRef.current += 1;
      try {
        setIsSyncRequestPending(true);
        setDrawerBrowserSyncNotice(null);
        syncSessionRunningRef.current = true;
        syncTriggerRef.current = triggerEl ?? null;

        setSyncSession({
          id: seq,
          phase: 'running',
          scopeType,
          country,
          countryLabel,
          institutionId,
          institutionName,
          force,
          ipPreflightEnabled,
          startedAtMs,
          finishedAtMs: null,
          targets,
          overallStatus: null,
          detectedIpCountry: null,
          results: [],
          errorMessage: null,
        });
        setSyncDrawerExpanded(true);

        const res = await bridge.callServerTool('sync_sources', toolArgs);
        if (!mountedRef.current || syncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return;
        }
        // The server call resolved and may have already mutated the local ledger even if
        // the response payload is incomplete/prose-only, so always refresh the active tab.
        shouldRefresh = true;
        const parsed = parseSyncResponse(res);
        const finishedAtMs = Date.now();
        syncSessionRunningRef.current = false;
        setSyncSession((prev) =>
          prev && prev.id === seq
            ? {
                ...prev,
                phase: 'completed',
                finishedAtMs,
                overallStatus: parsed.overallStatus,
                detectedIpCountry: parsed.detectedIpCountry,
                results: parsed.results,
                errorMessage: null,
              }
            : prev,
        );
      } catch (err) {
        if (!mountedRef.current || syncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return;
        }
        const finishedAtMs = Date.now();
        syncSessionRunningRef.current = false;
        setSyncSession((prev) =>
          prev && prev.id === seq
            ? {
                ...prev,
                phase: 'error',
                finishedAtMs,
                errorMessage: err instanceof Error ? err.message : String(err),
              }
            : prev,
        );
      } finally {
        pendingSyncCountRef.current = Math.max(0, pendingSyncCountRef.current - 1);
        if (pendingSyncCountRef.current === 0 && mountedRef.current) {
          setIsSyncRequestPending(false);
        }
        if (syncSeqRef.current === seq) {
          syncSessionRunningRef.current = false;
        }
      }

      if (
        shouldRefresh &&
        mountedRef.current &&
        syncSeqRef.current === seq &&
        dataModeRef.current === startMode
      ) {
        const effectiveCcy = currencyInitializedRef.current ? currencyRef.current : null;
        await fetchTabStateRef.current(activeTabRef.current, effectiveCcy);
      }
    },
    [bridge],
  );

  const handleRunCountrySync = useCallback(
    async (country: string, force: boolean, triggerEl?: HTMLButtonElement | null) => {
      if (pendingSyncCountRef.current > 0) {
        return;
      }
      const conn = connectionsRef.current;
      const countryCode = country.trim();
      const countryUpper = countryCode.toUpperCase();
      const matchedGroupEntry = Object.entries(conn?.country_groups ?? {}).find(
        ([code]) => code.trim().toUpperCase() === countryUpper,
      );
      const countryLabel = matchedGroupEntry?.[1]?.label ?? countryCode;
      const ipPreflightEnabled = Boolean(conn?.ip_preflight_enabled);
      const targets: SyncTargetPreview[] = (conn?.institutions ?? [])
        .filter((inst) => inst.enabled && inst.country_group.trim().toUpperCase() === countryUpper)
        .map((inst) => ({
          institution_id: inst.id,
          name: inst.name,
          connector_type: inst.connector_type,
          is_fresh_24h: inst.is_fresh_24h,
          require_vpn_match: inst.require_vpn_match,
          has_credentials: inst.has_credentials,
        }));

      await executeSyncRequest({
        scopeType: 'country',
        country: countryCode,
        countryLabel,
        institutionId: null,
        institutionName: null,
        force,
        ipPreflightEnabled,
        targets,
        toolArgs: { country: countryCode, force },
        triggerEl,
      });
    },
    [executeSyncRequest],
  );

  const handleRunInstitutionSync = useCallback(
    async (institutionId: string, force: boolean, triggerEl?: HTMLButtonElement | null) => {
      if (pendingSyncCountRef.current > 0) {
        return;
      }
      const conn = connectionsRef.current;
      const inst = conn?.institutions.find((item) => item.id === institutionId);
      if (!inst || !inst.enabled) {
        return;
      }
      const countryCode = inst.country_group.trim();
      const countryUpper = countryCode.toUpperCase();
      const matchedGroupEntry = Object.entries(conn?.country_groups ?? {}).find(
        ([code]) => code.trim().toUpperCase() === countryUpper,
      );
      const countryLabel = matchedGroupEntry?.[1]?.label ?? countryCode;
      const ipPreflightEnabled = Boolean(conn?.ip_preflight_enabled);
      const targets: SyncTargetPreview[] = [
        {
          institution_id: inst.id,
          name: inst.name,
          connector_type: inst.connector_type,
          is_fresh_24h: inst.is_fresh_24h,
          require_vpn_match: inst.require_vpn_match,
          has_credentials: inst.has_credentials,
        },
      ];

      await executeSyncRequest({
        scopeType: 'institution',
        country: countryCode,
        countryLabel,
        institutionId: inst.id,
        institutionName: inst.name,
        force,
        ipPreflightEnabled,
        targets,
        toolArgs: { institution_ids: [inst.id], force },
        triggerEl,
      });
    },
    [executeSyncRequest],
  );

  const handleDismissSyncDrawer = useCallback(() => {
    if (syncSessionRunningRef.current) return;
    setSyncSession(null);
    setDrawerBrowserSyncNotice(null);
    const trigger = syncTriggerRef.current;
    syncTriggerRef.current = null;
    queueMicrotask(() => {
      if (trigger && trigger.isConnected && !trigger.disabled) {
        trigger.focus();
      } else {
        refreshButtonRef.current?.focus();
      }
    });
  }, []);

  const handleStartBrowserSync = useCallback(
    async (
      institutionId: string,
    ): Promise<{ ok: boolean; name?: string; error?: string; ignored?: boolean }> => {
      if (!bridge.canMessage) return { ok: false, ignored: true };
      if (browserSyncPendingRef.current !== null) return { ok: false, ignored: true };
      const conn = connectionsRef.current;
      const inst = conn?.institutions.find((item) => item.id === institutionId);
      if (!inst || !inst.enabled || inst.connector_type !== 'browser_fallback') {
        return {
          ok: false,
          name: inst?.name,
          error: 'Institution is disabled or no longer configured for Browser Sync.',
        };
      }
      const seq = ++browserSyncSeqRef.current;
      const startMode = dataModeRef.current;
      browserSyncPendingRef.current = inst.id;
      setBrowserSyncPendingId(inst.id);
      setDrawerBrowserSyncNotice(null);
      try {
        await bridge.sendMessage(buildBrowserSyncPrompt(inst, conn?.imports_dir));
        if (!mountedRef.current || browserSyncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return { ok: false, ignored: true };
        }
        return { ok: true, name: inst.name };
      } catch (err) {
        if (!mountedRef.current || browserSyncSeqRef.current !== seq || dataModeRef.current !== startMode) {
          return { ok: false, ignored: true };
        }
        return {
          ok: false,
          name: inst.name,
          error: err instanceof Error ? err.message : String(err),
        };
      } finally {
        if (browserSyncSeqRef.current === seq) {
          browserSyncPendingRef.current = null;
          if (mountedRef.current) {
            setBrowserSyncPendingId(null);
          }
        }
      }
    },
    [bridge],
  );

  const handleDrawerBrowserSync = useCallback(
    async (institutionId: string) => {
      const res = await handleStartBrowserSync(institutionId);
      if (res.ignored) return;
      if (res.ok) {
        setDrawerBrowserSyncNotice(`Requested guided browser sync for ${res.name} in chat.`);
      } else {
        setErrorBanner({
          message: res.name
            ? `Could not trigger browser sync for ${res.name}: ${res.error}`
            : `Could not trigger browser sync: ${res.error}`,
          source: 'action',
        });
      }
    },
    [handleStartBrowserSync],
  );

  const browserSyncEligibleIds = useMemo<ReadonlySet<string>>(() => {
    const ids = new Set<string>();
    for (const inst of connections?.institutions ?? []) {
      if (inst.enabled && inst.connector_type === 'browser_fallback') {
        ids.add(inst.id);
      }
    }
    return ids;
  }, [connections]);

  const institutionNames = useMemo<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    for (const inst of connections?.institutions ?? []) {
      map[inst.id] = inst.name;
    }
    return map;
  }, [connections]);

  const institutionConnectors = useMemo<Record<string, string>>(() => {
    const map: Record<string, string> = {};
    for (const inst of connections?.institutions ?? []) {
      map[inst.id] = inst.connector_type;
    }
    return map;
  }, [connections]);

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

  return (
    <div className="fp-shell">
      <header className="fp-header">
        <div className="fp-brand">
          <span>Financial Planner</span>
          <span className="fp-badge fp-badge--readonly">
            <ShieldCheck size={12} aria-hidden="true" /> Read-Only
          </span>
          {dataMode === 'demo' && <span className="fp-badge fp-badge--warn">Demo Mode (Isolated)</span>}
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
          <div className="fp-controls" role="group" aria-label="Display Currency">
            <button
              type="button"
              aria-pressed={currency === 'USD'}
              className={`fp-btn ${currency === 'USD' ? 'fp-btn--primary' : ''}`}
              onClick={() => handleToggleCurrency('USD')}
            >
              USD ($)
            </button>
            <button
              type="button"
              aria-pressed={currency === 'EUR'}
              className={`fp-btn ${currency === 'EUR' ? 'fp-btn--primary' : ''}`}
              onClick={() => handleToggleCurrency('EUR')}
            >
              EUR (€)
            </button>
          </div>
        </div>
      </header>

      <nav className="fp-tabs" role="tablist" aria-label="Financial Planner Sections">
        {TABS.map((t, idx) => (
          <button
            key={t.id}
            id={`fp-tab-${t.id}`}
            type="button"
            role="tab"
            aria-selected={activeTab === t.id}
            aria-controls={`fp-panel-${t.id}`}
            className={`fp-tab ${activeTab === t.id ? 'fp-tab--active' : ''}`}
            onClick={() => handleSelectTab(t.id)}
            onKeyDown={(e) => handleTabKeyDown(e, idx)}
          >
            {t.icon}
            {t.label}
          </button>
        ))}
      </nav>

      <main
        id={`fp-panel-${activeTab}`}
        role="tabpanel"
        aria-labelledby={`fp-tab-${activeTab}`}
        className="fp-main"
      >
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

        {!suppressEmptyLoading && activeTab === 'overview' && (
          <OverviewTab
            netWorth={netWorth}
            currency={currency}
            bridge={bridge}
            onLoadDemo={handleLoadDemo}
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
            focusNonce={accountsFocusNonce}
            tickerCategories={tickerCategories}
            availableCategories={availableCategories}
            onClearFocusInstitution={() => setAccountsFocusInstitutionId(null)}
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
            onRefresh={() => fetchTabState('connections', currency)}
            onBackupImported={handleBackupImported}
            onLoadDemo={handleLoadDemo}
            onSwitchToLive={handleSwitchToLive}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'analyst' && (
          <AnalystTab
            performance={analyst}
            currency={currency}
            timeframe={analystFilters.timeframe}
            selectedBenchmarks={analystFilters.benchmarks}
            bridge={bridge}
            onChangeFilters={async (timeframe, benchmarks) => {
              setAnalystFilters({ timeframe, benchmarks });
              await fetchTabState('analyst', currency, { timeframe, benchmarks });
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'tax' && (
          <TaxTab
            tlh={tlh}
            taxPlan={taxPlan}
            currency={currency}
            filters={taxFilters}
            bridge={bridge}
            onRecalculate={async (next) => {
              setTaxFilters(next);
              await fetchTabState('tax', currency, buildTaxFiltersArg(next));
            }}
          />
        )}

        {!suppressEmptyLoading && activeTab === 'spending' && (
          <SpendingTab
            key={dataMode}
            spending={spending}
            currency={currency}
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
            accumulation={accumulation}
            drawdown={drawdown}
            currency={currency}
            filters={planningFilters}
            bridge={bridge}
            onRecalculate={async (next) => {
              planningUserEditedRef.current = true;
              setPlanningFilters(next);
              await fetchTabState('planning', currency, { ...next });
            }}
          />
        )}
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
    </div>
  );
};
