/**
 * Pure dashboard payload and server-compatibility helpers shared by `App.tsx`.
 *
 * `server/tests/test_docs_integrity.py` reads `EXPECTED_SERVER_API_VERSION`,
 * `REQUIRED_APP_TOOLS` and `KNOWN_LOCAL_TOOL_RE` from this file's source text, so
 * keep their declaration shapes unchanged.
 */
import type { AnalystTabFilters, SpendingTabFilters, TabId, TaxTabFilters } from '../types';

export const MAX_ANALYST_BENCHMARKS = 12;

export function extractStandardBenchmarks(
  benchmarks: ReadonlyArray<{ symbol: string }> | undefined,
): string[] {
  if (!benchmarks) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const b of benchmarks) {
    const sym = b.symbol.trim().toUpperCase();
    if (!sym || sym === 'CUSTOM' || seen.has(sym)) continue;
    seen.add(sym);
    out.push(sym);
    if (out.length >= MAX_ANALYST_BENCHMARKS) break;
  }
  return out;
}

export function buildAnalystFiltersArg(f: AnalystTabFilters): Record<string, unknown> {
  const out: Record<string, unknown> = {
    timeframe: f.timeframe,
    benchmarks: f.benchmarks,
    risk_free_rate: f.risk_free_rate,
  };
  if (f.primary_benchmark && f.primary_benchmark.trim()) {
    out.primary_benchmark = f.primary_benchmark.trim();
  }
  if (f.custom_benchmark && Object.keys(f.custom_benchmark).length > 0) {
    out.custom_benchmark = f.custom_benchmark;
  }
  return out;
}

export function buildTaxFiltersArg(f: TaxTabFilters): Record<string, unknown> {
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

export function buildSpendingFiltersArg(f: SpendingTabFilters): Record<string, unknown> {
  const out: Record<string, unknown> = {
    window: f.window,
    include_pending: f.include_pending,
  };
  if (f.category && f.category.trim()) {
    out.category = f.category.trim();
  }
  return out;
}

export const EXPECTED_TAB_KEYS: Record<TabId, readonly string[]> = {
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

export const TAB_LABELS: Record<TabId, string> = {
  overview: 'Overview',
  accounts: 'Accounts',
  allocation: 'Allocation',
  connections: 'Connections',
  analyst: 'Analyst',
  tax: 'Tax & TLH',
  spending: 'Spending',
  real_estate: 'Real Estate',
  planning: 'Planning',
};

export function isPlainObject(value: unknown): value is Record<string, unknown> {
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

export const EXPECTED_SERVER_API_VERSION = 18;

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
  'app_rebuild_net_worth_history',
  'app_upsert_balance_checkpoint',
  'app_list_ingested_documents',
  'app_get_ingested_document_preview',
  'app_update_ingested_doc_status',
  'app_check_plugin_updates',
  'app_install_plugin_update',
];

export const RESTART_SERVER_GUIDANCE =
  'Restart the "financial-planner_planner" MCP server (Antigravity: MCP Servers settings; Claude Desktop: quit and reopen the app), then reopen this pane.';

const MISSING_TOOL_NAMED_RE =
  /(?:tool\s+["'`]?([a-z0-9_.-]+)["'`]?\s+not\s+found|unknown\s+tool(?:\s*:\s*|\s+)["'`]?([a-z0-9_.-]+)["'`]?|no\s+tool\s+named\s+["'`]?([a-z0-9_.-]+)["'`]?)/i;
const METHOD_NOT_FOUND_RE = /\bmethod\s+not\s+found\b/i;
const KNOWN_LOCAL_TOOL_RE =
  /^(?:app_[a-z0-9_]+|open_financial_dashboard|get_net_worth_summary|rebuild_net_worth_history|get_accounts_overview|analyze_rebalancing|analyze_portfolio_performance|analyze_tax_loss_harvesting|simulate_tax_plan|analyze_spending|get_real_estate_summary|manage_real_estate_asset|simulate_working_years_plan|simulate_retirement_drawdown|get_connections_status|sync_sources|import_sheets_bootstrap|ingest_documents|list_ingested_documents|update_ingested_documents_status|record_parsed_statement|record_account_balance_checkpoints|load_demo_data|switch_data_mode|export_database_backup|inspect_database_backup|import_database_backup|check_plugin_updates|update_plugin)$/;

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
