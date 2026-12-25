import { describe, expect, it } from 'vitest';
import * as AppModule from '../App';
import {
  EXPECTED_SERVER_API_VERSION,
  EXPECTED_TAB_KEYS,
  REQUIRED_APP_TOOLS,
  RESTART_SERVER_GUIDANCE,
  TAB_LABELS,
  buildAnalystFiltersArg,
  buildIncompletePayloadMessage,
  buildSpendingFiltersArg,
  buildStaleServerMessage,
  buildTaxFiltersArg,
  detectStaleServerPayload,
  extractMissingServerTool,
  extractStructured,
  getMissingTabKeys,
  isPlainObject,
  isTabId,
} from '../lib/dashboardContract';

describe('App re-exports', () => {
  it('re-exports the same dashboard-contract bindings from App', () => {
    expect(AppModule.isTabId).toBe(isTabId);
    expect(AppModule.getMissingTabKeys).toBe(getMissingTabKeys);
    expect(AppModule.buildIncompletePayloadMessage).toBe(buildIncompletePayloadMessage);
    expect(AppModule.extractStructured).toBe(extractStructured);
    expect(AppModule.EXPECTED_SERVER_API_VERSION).toBe(EXPECTED_SERVER_API_VERSION);
    expect(AppModule.REQUIRED_APP_TOOLS).toBe(REQUIRED_APP_TOOLS);
    expect(AppModule.RESTART_SERVER_GUIDANCE).toBe(RESTART_SERVER_GUIDANCE);
    expect(AppModule.extractMissingServerTool).toBe(extractMissingServerTool);
    expect(AppModule.buildStaleServerMessage).toBe(buildStaleServerMessage);
    expect(AppModule.detectStaleServerPayload).toBe(detectStaleServerPayload);
  });
});

describe('tab metadata', () => {
  it('labels exactly the tabs that have expected payload keys in matching order', () => {
    expect(Object.keys(TAB_LABELS)).toEqual(Object.keys(EXPECTED_TAB_KEYS));
    expect(TAB_LABELS).toEqual({
      overview: 'Overview',
      accounts: 'Accounts',
      allocation: 'Allocation',
      connections: 'Connections',
      analyst: 'Analyst',
      tax: 'Tax & TLH',
      spending: 'Spending',
      real_estate: 'Real Estate',
      planning: 'Planning',
    });
  });

  it('validates tab ids strictly with own-property lookup', () => {
    for (const id of Object.keys(EXPECTED_TAB_KEYS)) {
      expect(isTabId(id)).toBe(true);
    }
    for (const bad of ['unknown', '', 'toString', 'constructor', '__proto__', null, undefined, 123, {}]) {
      expect(isTabId(bad)).toBe(false);
    }
  });

  it('names the tab and the missing keys in the incomplete-payload message', () => {
    const msg = buildIncompletePayloadMessage('tax', ['tlh', 'tax_plan']);
    expect(msg).toContain('Unable to load Tax & TLH data');
    expect(msg).toContain('(missing tlh, tax_plan)');
  });

  it('treats only plain objects as payload sections', () => {
    expect(isPlainObject({})).toBe(true);
    expect(isPlainObject([])).toBe(false);
    expect(isPlainObject(null)).toBe(false);
    expect(isPlainObject('x')).toBe(false);
    expect(getMissingTabKeys('tax', { tlh: {}, tax_plan: [] })).toEqual(['tax_plan']);
  });
});

describe('filter argument builders', () => {
  it('builds analyst filter payloads preserving risk_free_rate and optional primary/custom benchmarks', () => {
    expect(
      buildAnalystFiltersArg({
        timeframe: '3Y',
        benchmarks: ['^GSPC', '60/40'],
        risk_free_rate: 0.035,
        primary_benchmark: '  ',
        custom_benchmark: null,
      }),
    ).toEqual({
      timeframe: '3Y',
      benchmarks: ['^GSPC', '60/40'],
      risk_free_rate: 0.035,
    });
    expect(
      buildAnalystFiltersArg({
        timeframe: 'ALL',
        benchmarks: ['^GSPC'],
        risk_free_rate: 0.04,
        primary_benchmark: ' CUSTOM ',
        custom_benchmark: { VT: 0.7, AGG: 0.3 },
      }),
    ).toEqual({
      timeframe: 'ALL',
      benchmarks: ['^GSPC'],
      risk_free_rate: 0.04,
      primary_benchmark: 'CUSTOM',
      custom_benchmark: { VT: 0.7, AGG: 0.3 },
    });
  });

  it('omits an empty tax residency pack and keeps the numeric filters', () => {
    const base = {
      min_loss_usd: 500,
      min_loss_pct: 5,
      roth_conversion_usd: 0,
      gain_harvest_target_usd: 1000,
      tax_residency_pack: '',
    };
    expect(buildTaxFiltersArg(base)).toEqual({
      min_loss_usd: 500,
      min_loss_pct: 5,
      roth_conversion_usd: 0,
      gain_harvest_target_usd: 1000,
    });
    expect(buildTaxFiltersArg({ ...base, tax_residency_pack: 'us_es' })).toMatchObject({
      tax_residency_pack: 'us_es',
    });
  });

  it('trims the spending category and drops it when blank', () => {
    expect(buildSpendingFiltersArg({ window: '90D', include_pending: false, category: '  Dining  ' })).toEqual({
      window: '90D',
      include_pending: false,
      category: 'Dining',
    });
    expect(buildSpendingFiltersArg({ window: '30D', include_pending: true, category: '   ' })).toEqual({
      window: '30D',
      include_pending: true,
    });
    expect(buildSpendingFiltersArg({ window: '30D', include_pending: false })).toEqual({
      window: '30D',
      include_pending: false,
    });
  });
});

describe('extractStructured', () => {
  it('throws the joined text content of an error result', () => {
    expect(() =>
      extractStructured({ isError: true, content: [{ type: 'text', text: 'boom' }, { type: 'text', text: 'again' }] }),
    ).toThrow('boom again');
    expect(() => extractStructured({ isError: true })).toThrow('Tool execution failed.');
    expect(() => extractStructured({ isError: true, content: [{ type: 'image' }] })).toThrow('Tool execution failed.');
  });

  it('prefers structuredContent, then JSON text, then the raw object', () => {
    expect(extractStructured({ structuredContent: { a: 1 }, content: [{ type: 'text', text: '{"b":2}' }] })).toEqual({
      a: 1,
    });
    expect(
      extractStructured({ content: [{ type: 'image' }, { type: 'text', text: '{"b":2}' }] }),
    ).toEqual({ b: 2 });
    expect(extractStructured({ content: [{ type: 'text', text: 'not json' }] })).toEqual({});
    expect(extractStructured({ content: [{ type: 'text', text: '[1, 2]' }] })).toEqual({});
    expect(extractStructured({ content: [{ type: 'text', text: 'null' }] })).toEqual({});
    expect(extractStructured({ net_worth: {} })).toEqual({ net_worth: {} });
    expect(extractStructured('text')).toEqual({});
    expect(extractStructured(null)).toEqual({});
    expect(extractStructured([])).toEqual({});
  });
});

describe('extractMissingServerTool', () => {
  it('returns named local tools and ignores foreign ones', () => {
    expect(extractMissingServerTool(new Error('Tool app_list_backups not found'))).toBe('app_list_backups');
    expect(extractMissingServerTool(new Error('Unknown tool: sync_sources'))).toBe('sync_sources');
    expect(extractMissingServerTool(new Error("No tool named 'gsheets_read'"))).toBeNull();
    expect(extractMissingServerTool(new Error("No tool named 'gsheets_read'"), 'gsheets_read')).toBe('gsheets_read');
  });

  it('maps method-not-found to the attempted local tool only', () => {
    expect(extractMissingServerTool(new Error('Method not found'), 'app_export_backup')).toBe('app_export_backup');
    expect(extractMissingServerTool(new Error('Method not found'), 'other_tool')).toBeNull();
    expect(extractMissingServerTool(new Error('Method not found'))).toBeNull();
    expect(extractMissingServerTool('network down', 'app_export_backup')).toBeNull();
  });
});

describe('detectStaleServerPayload', () => {
  const allTools = [...REQUIRED_APP_TOOLS];

  it('formats stale-server restart guidance consistently', () => {
    expect(buildStaleServerMessage('Server too old.')).toBe(
      `MCP Server Restart Required: Server too old. ${RESTART_SERVER_GUIDANCE}`,
    );
  });

  it('accepts a current or newer server with or without server_app_tools', () => {
    expect(
      detectStaleServerPayload(
        { server_api_version: EXPECTED_SERVER_API_VERSION, server_app_tools: allTools },
        'dashboard_state',
      ),
    ).toBe('current');
    expect(
      detectStaleServerPayload({ server_api_version: EXPECTED_SERVER_API_VERSION }, 'tool_result'),
    ).toBe('current');
    expect(
      detectStaleServerPayload(
        { server_api_version: EXPECTED_SERVER_API_VERSION + 1, server_app_tools: allTools },
        'dashboard_state',
      ),
    ).toBe('current');
  });

  it('flags an older or malformed API version', () => {
    for (const ver of [EXPECTED_SERVER_API_VERSION - 1, Number.NaN, Number.POSITIVE_INFINITY, null, '9']) {
      const res = detectStaleServerPayload({ server_api_version: ver, server_app_tools: allTools }, 'tool_result');
      expect(res).toContain('MCP Server Restart Required');
      expect(res).toContain(RESTART_SERVER_GUIDANCE);
    }
  });

  it('flags missing required tools with or without a version', () => {
    const tools = allTools.filter((t) => t !== 'app_import_backup');
    for (const data of [
      { server_api_version: EXPECTED_SERVER_API_VERSION, server_app_tools: tools },
      { server_app_tools: tools },
    ]) {
      expect(detectStaleServerPayload(data, 'dashboard_state')).toContain('app_import_backup');
    }
  });

  it('recognises legacy payload shapes and otherwise reports unknown', () => {
    expect(detectStaleServerPayload({ profile: {} }, 'dashboard_state')).toContain('predates dashboard API');
    expect(detectStaleServerPayload({ profile: {} }, 'tool_result')).toBe('unknown');
    expect(
      detectStaleServerPayload({ net_worth: {}, rebalancing: {}, connections: {} }, 'tool_result'),
    ).toContain('predates dashboard API');
    expect(detectStaleServerPayload({ net_worth: {} }, 'tool_result')).toBe('unknown');
  });
});
