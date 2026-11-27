import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  App as McpApp,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import {
  Building2,
  Compass,
  Landmark,
  LineChart,
  PieChart,
  Plug,
  Receipt,
  Scale,
  ShieldCheck,
} from 'lucide-react';
import { AllocationTab } from './components/AllocationTab';
import { AnalystTab } from './components/AnalystTab';
import { ConnectionsTab } from './components/ConnectionsTab';
import { OverviewTab } from './components/OverviewTab';
import { RoadmapPreviewTab } from './components/RoadmapPreviewTab';
import { SpendingTab } from './components/SpendingTab';
import { TaxTab } from './components/TaxTab';
import {
  ConnectionsPayload,
  CurrencyCode,
  HostBridge,
  NetWorthSummary,
  PortfolioPerformance,
  RebalancingPlan,
  SpendingAnalysisReport,
  SpendingTabFilters,
  TabId,
  TaxLossHarvestingReport,
  TaxPlanSimulation,
  TaxTabFilters,
  TimeframeId,
} from './types';

interface AppProps {
  /** Optional injected bridge for unit testing without an iframe host. */
  testBridge?: HostBridge;
  initialState?: {
    active_tab?: TabId;
    currency?: CurrencyCode;
    data_mode?: 'demo' | 'live';
    net_worth?: NetWorthSummary;
    rebalancing?: RebalancingPlan;
    connections?: ConnectionsPayload;
    analyst?: PortfolioPerformance;
    tlh?: TaxLossHarvestingReport;
    tax_plan?: TaxPlanSimulation;
    spending?: SpendingAnalysisReport;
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

const TABS: Array<{ id: TabId; label: string; icon: React.ReactNode }> = [
  { id: 'overview', label: 'Overview', icon: <Landmark size={13} aria-hidden="true" /> },
  { id: 'allocation', label: 'Allocation', icon: <PieChart size={13} aria-hidden="true" /> },
  { id: 'connections', label: 'Connections', icon: <Plug size={13} aria-hidden="true" /> },
  { id: 'analyst', label: 'Analyst', icon: <LineChart size={13} aria-hidden="true" /> },
  { id: 'tax', label: 'Tax & TLH', icon: <Scale size={13} aria-hidden="true" /> },
  { id: 'spending', label: 'Spending', icon: <Receipt size={13} aria-hidden="true" /> },
  { id: 'real_estate', label: 'Real Estate', icon: <Building2 size={13} aria-hidden="true" /> },
  { id: 'planning', label: 'Planning', icon: <Compass size={13} aria-hidden="true" /> },
];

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
  if (!result || typeof result !== 'object') return {};
  const r = result as Record<string, unknown>;
  if (r.isError === true) {
    throw new Error(extractErrorText(r));
  }
  if (r.structuredContent && typeof r.structuredContent === 'object') {
    return r.structuredContent as Record<string, unknown>;
  }
  if (Array.isArray(r.content)) {
    const firstText = r.content.find(
      (c): c is { type: string; text: string } =>
        Boolean(c && typeof c === 'object' && (c as { type?: string }).type === 'text'),
    );
    if (firstText?.text) {
      try {
        return JSON.parse(firstText.text) as Record<string, unknown>;
      } catch {
        return {};
      }
    }
  }
  return r;
}

export const App: React.FC<AppProps> = ({ testBridge, initialState }) => {
  const [activeTab, setActiveTab] = useState<TabId>(initialState?.active_tab || 'overview');
  const [currency, setCurrency] = useState<CurrencyCode>(initialState?.currency || 'USD');
  const [dataMode, setDataMode] = useState<'demo' | 'live'>(initialState?.data_mode || 'live');
  const [netWorth, setNetWorth] = useState<NetWorthSummary | null>(initialState?.net_worth || null);
  const [rebalancing, setRebalancing] = useState<RebalancingPlan | null>(initialState?.rebalancing || null);
  const [connections, setConnections] = useState<ConnectionsPayload | null>(initialState?.connections || null);
  const [analyst, setAnalyst] = useState<PortfolioPerformance | null>(initialState?.analyst || null);
  const [tlh, setTlh] = useState<TaxLossHarvestingReport | null>(initialState?.tlh || null);
  const [taxPlan, setTaxPlan] = useState<TaxPlanSimulation | null>(initialState?.tax_plan || null);
  const [spending, setSpending] = useState<SpendingAnalysisReport | null>(initialState?.spending || null);
  const [previewMeta, setPreviewMeta] = useState<Record<string, unknown>>({});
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
  const [spendingFilters, setSpendingFilters] = useState<SpendingTabFilters>({
    window: '90D',
    include_pending: initialState?.spending?.include_pending ?? false,
  });
  const [canMessage, setCanMessage] = useState<boolean>(testBridge?.canMessage ?? false);
  const [canUpdateContext, setCanUpdateContext] = useState<boolean>(testBridge?.canUpdateContext ?? false);
  const [canOpenLinks, setCanOpenLinks] = useState<boolean>(testBridge?.canOpenLinks ?? false);
  const [connected, setConnected] = useState<boolean>(Boolean(testBridge));
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  const appRef = useRef<McpApp | null>(null);
  const requestSeqRef = useRef<number>(0);
  const receivedToolResultRef = useRef<boolean>(
    Boolean(
      initialState?.net_worth ||
        initialState?.rebalancing ||
        initialState?.connections ||
        initialState?.analyst ||
        initialState?.tlh ||
        initialState?.tax_plan ||
        initialState?.spending,
    ),
  );

  const applyPayload = useCallback((data: Record<string, unknown>) => {
    if (typeof data.active_tab === 'string') setActiveTab(data.active_tab as TabId);
    if (data.currency === 'USD' || data.currency === 'EUR') setCurrency(data.currency);
    if (data.data_mode === 'demo' || data.data_mode === 'live') setDataMode(data.data_mode);
    if (data.net_worth && typeof data.net_worth === 'object') setNetWorth(data.net_worth as NetWorthSummary);
    if (data.rebalancing && typeof data.rebalancing === 'object') {
      const r = data.rebalancing as RebalancingPlan;
      setRebalancing(r);
      setAllocationFilters({ contribution_usd: r.contribution_usd, mode: r.mode });
    }
    if (data.connections && typeof data.connections === 'object') setConnections(data.connections as ConnectionsPayload);
    if (data.analyst && typeof data.analyst === 'object') {
      const perf = data.analyst as PortfolioPerformance;
      setAnalyst(perf);
      setAnalystFilters((prev) => ({
        timeframe: perf.timeframe,
        benchmarks: perf.benchmarks.length > 0 ? perf.benchmarks.map((b) => b.symbol) : prev.benchmarks,
      }));
    }
    if (data.tlh && typeof data.tlh === 'object') {
      const report = data.tlh as TaxLossHarvestingReport;
      setTlh(report);
      setTaxFilters((prev) => ({
        ...prev,
        tax_residency_pack: prev.tax_residency_pack || report.tax_residency_pack,
      }));
    }
    if (data.tax_plan && typeof data.tax_plan === 'object') {
      const plan = data.tax_plan as TaxPlanSimulation;
      setTaxPlan(plan);
      setTaxFilters((prev) => ({
        ...prev,
        tax_residency_pack: prev.tax_residency_pack || plan.tax_residency_pack,
      }));
    }
    if (data.spending && typeof data.spending === 'object') {
      const sp = data.spending as SpendingAnalysisReport;
      setSpending(sp);
      if (typeof sp.include_pending === 'boolean') {
        setSpendingFilters((prev) => ({
          ...prev,
          include_pending: sp.include_pending,
        }));
      }
    }
    setPreviewMeta(data);
  }, []);

  const bridge: HostBridge = useMemo(() => {
    if (testBridge) return testBridge;
    return {
      canMessage,
      canUpdateContext,
      canOpenLinks,
      callServerTool: async (name, args) => {
        if (!appRef.current) throw new Error('Host not connected');
        const res = await appRef.current.callServerTool({ name, arguments: args });
        return extractStructured(res);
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
        const res = await appRef.current.openLink({ url });
        if (res && typeof res === 'object' && (res as { isError?: boolean }).isError) {
          throw new Error(`Could not open external URL: ${url}`);
        }
      },
    };
  }, [testBridge, canMessage, canUpdateContext, canOpenLinks]);

  const fetchTabState = useCallback(
    async (tab: TabId, ccy: CurrencyCode | null, filters?: Record<string, unknown>) => {
      const reqId = ++requestSeqRef.current;
      try {
        setErrorBanner(null);
        const effectiveFilters =
          filters ??
          (tab === 'allocation'
            ? { ...allocationFilters }
            : tab === 'analyst'
              ? { ...analystFilters }
              : tab === 'tax'
                ? buildTaxFiltersArg(taxFilters)
                : tab === 'spending'
                  ? { ...spendingFilters }
                  : {});
        const args: Record<string, unknown> = { tab, filters: effectiveFilters };
        if (ccy) args.currency = ccy;
        const data = await bridge.callServerTool('app_get_dashboard_state', args);
        if (reqId !== requestSeqRef.current) return;
        applyPayload(data);
      } catch (err) {
        if (reqId !== requestSeqRef.current) return;
        setErrorBanner(`Unable to load ${tab} data: ${err instanceof Error ? err.message : String(err)}`);
      }
    },
    [bridge, applyPayload, allocationFilters, analystFilters, taxFilters, spendingFilters],
  );

  useEffect(() => {
    if (testBridge) return;
    let disposed = false;
    const mcpApp = new McpApp({ name: 'Financial Planner', version: '0.1.0' }, {});
    appRef.current = mcpApp;

    // Register handlers BEFORE connecting so no host notifications are missed.
    mcpApp.ontoolinput = () => {
      if (!disposed) setErrorBanner(null);
    };
    mcpApp.ontoolresult = (result) => {
      if (disposed) return;
      receivedToolResultRef.current = true;
      try {
        applyPayload(extractStructured(result));
      } catch (err) {
        setErrorBanner(err instanceof Error ? err.message : String(err));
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
        setConnected(true);
        const ctx = mcpApp.getHostContext();
        if (ctx?.theme) applyDocumentTheme(ctx.theme);
        if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);

        const caps = mcpApp.getHostCapabilities() as Record<string, unknown> | undefined;
        setCanMessage(Boolean(caps?.message));
        setCanUpdateContext(Boolean(caps?.updateModelContext));
        setCanOpenLinks(Boolean(caps?.openLinks));

        // Only fallback-fetch if host didn't already deliver state via ontoolresult
        if (!receivedToolResultRef.current && caps?.serverTools !== false) {
          const initial = await mcpApp.callServerTool({
            name: 'app_get_dashboard_state',
            arguments: { tab: 'overview', filters: {} },
          });
          if (!disposed && !receivedToolResultRef.current) {
            applyPayload(extractStructured(initial));
          }
        }
      })
      .catch((err) => {
        if (!disposed) {
          setErrorBanner(`Host connection failed: ${err instanceof Error ? err.message : String(err)}`);
        }
      });

    return () => {
      disposed = true;
      appRef.current = null;
      if (typeof mcpApp.close === 'function') {
        void mcpApp.close().catch(() => {});
      }
    };
  }, [testBridge, applyPayload]);

  const handleSelectTab = async (tab: TabId) => {
    setActiveTab(tab);
    if (connected) {
      await fetchTabState(tab, currency);
    }
  };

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
    setCurrency(next);
    if (connected) {
      await fetchTabState(activeTab, next);
    }
  };

  const handleLoadDemo = async () => {
    try {
      setErrorBanner(null);
      await bridge.callServerTool('load_demo_data', { reset: true });
      setDataMode('demo');
      await fetchTabState(activeTab, currency);
    } catch (err) {
      setErrorBanner(`Could not load demo dataset: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleSwitchToLive = async () => {
    try {
      setErrorBanner(null);
      await bridge.callServerTool('switch_data_mode', { mode: 'live' });
      setDataMode('live');
      await fetchTabState(activeTab, currency);
    } catch (err) {
      setErrorBanner(`Could not switch to live ledger: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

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
        {errorBanner && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {errorBanner}
          </div>
        )}

        {activeTab === 'overview' && (
          <OverviewTab netWorth={netWorth} currency={currency} bridge={bridge} onLoadDemo={handleLoadDemo} />
        )}

        {activeTab === 'allocation' && (
          <AllocationTab
            rebalancing={rebalancing}
            currency={currency}
            bridge={bridge}
            onRecalculate={async (contributionUsd, mode) => {
              setAllocationFilters({ contribution_usd: contributionUsd, mode });
              await fetchTabState('allocation', currency, { contribution_usd: contributionUsd, mode });
            }}
          />
        )}

        {activeTab === 'connections' && (
          <ConnectionsTab
            connections={connections}
            bridge={bridge}
            onRefresh={() => fetchTabState('connections', currency)}
            onLoadDemo={handleLoadDemo}
            onSwitchToLive={handleSwitchToLive}
          />
        )}

        {activeTab === 'analyst' && (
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

        {activeTab === 'tax' && (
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

        {activeTab === 'spending' && (
          <SpendingTab
            spending={spending}
            currency={currency}
            filters={spendingFilters}
            bridge={bridge}
            onChangeFilters={async (next) => {
              setSpendingFilters(next);
              await fetchTabState('spending', currency, { ...next });
            }}
            onRefresh={() => fetchTabState('spending', currency)}
          />
        )}

        {activeTab !== 'overview' &&
          activeTab !== 'allocation' &&
          activeTab !== 'connections' &&
          activeTab !== 'analyst' &&
          activeTab !== 'tax' &&
          activeTab !== 'spending' && (
            <RoadmapPreviewTab tab={activeTab} bridge={bridge} metadata={previewMeta} />
          )}
      </main>
    </div>
  );
};
