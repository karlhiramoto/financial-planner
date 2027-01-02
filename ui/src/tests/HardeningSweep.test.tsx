import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { BackupRestoreCard } from '../components/BackupRestoreCard';
import { ErrorBoundary } from '../components/common/ErrorBoundary';
import { OverviewTab } from '../components/OverviewTab';
import { TaxTab, TaxLossHarvestingReport, TaxPlanSimulation } from '../components/TaxTab';
import { HostBridge, NetWorthSummary } from '../types';
import { makeConnections } from './fixtures';

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({})),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
    ...overrides,
  };
}

const SAMPLE_NW: NetWorthSummary = {
  as_of_date: '2026-06-15',
  display_currency: 'USD',
  fx_usd_per_eur: 1.1,
  fx_as_of: '2026-06-15',
  totals: {
    total_usd: 150_000,
    total_eur: 136_364,
    display_total: 150_000,
    brokers_usd: 100_000,
    retirement_usd: 40_000,
    cash_usd: 10_000,
    primary_residence_net_usd: 0,
    rental_real_estate_net_usd: 0,
    total_debt_usd: 0,
  },
  tax_buckets_usd: {
    taxable: 100_000,
    tax_deferred: 40_000,
    tax_free: 0,
    cash: 10_000,
    real_estate: 0,
    debt: 0,
  },
  history: [],
  dedup_excluded_accounts: [],
  stale_sources: [],
  fx_warnings: [],
};

function makeTlh(pack: string): TaxLossHarvestingReport {
  return {
    as_of_date: '2026-06-15',
    tax_residency_pack: pack,
    fx_usd_per_eur: 1.1,
    min_loss_usd: 500,
    min_loss_pct: 5,
    summary: {
      total_taxable_lots: 0,
      harvestable_lots_count: 0,
      clean_harvestable_count: 0,
      wash_sale_blocked_count: 0,
      total_harvestable_loss_usd: 0,
      clean_harvestable_loss_usd: 0,
      estimated_tax_savings_usd: 0,
    },
    opportunities: [],
    warnings: [],
    read_only_notice: 'Read-only planning estimates.',
    advisory_disclaimer: 'Not tax advice',
  };
}

function makeTaxPlan(pack: string): TaxPlanSimulation {
  return {
    tax_year: 2026,
    tax_residency_pack: pack,
    fx_usd_per_eur: 1.1,
    ytd_summary: {
      realized_st_gain_usd: 0,
      realized_lt_gain_usd: 0,
      dividends_usd: 0,
      interest_usd: 0,
      taxes_withheld_usd: 0,
      ingested_tax_forms: [],
    },
    gain_harvest_candidates: [],
    roth_conversion_plan: {
      requested_conversion_usd: 0,
      tax_deferred_balance_usd: 0,
      current_age: 40,
      rmd_start_age: 73,
      years_until_rmd: 33,
      estimated_conversion_tax_usd: 0,
      projected_annual_schedule: [],
    },
    asset_location_audit: [],
    cross_border_watchpoints: [],
    advisory_disclaimer: 'Not tax advice',
  };
}

describe('PR 1 UI hardening regressions', () => {
  it('ErrorBoundary catches exceptions, sanitizes URLs, caps length, fires onReset, and resets on resetKey', () => {
    const consoleErr = vi.spyOn(console, 'error').mockImplementation(() => {});
    const onReset = vi.fn();
    let mode: 'url' | 'empty' | 'ok' = 'url';
    const Boom: React.FC = () => {
      if (mode === 'url') {
        throw new Error(
          `Failed fetching https://user:secret@example.invalid/path?token=XYZ#frag ${'a'.repeat(300)}`,
        );
      }
      if (mode === 'empty') throw new Error('');
      return <div>Recovered view</div>;
    };

    const { rerender } = render(
      <ErrorBoundary resetKey="live:overview" onReset={onReset}>
        <Boom />
      </ErrorBoundary>,
    );
    const alert = screen.getByRole('alert');
    expect(alert.textContent).not.toContain('token=XYZ');
    expect(alert.textContent).not.toContain('secret@');
    expect(alert.textContent).not.toContain('#frag');
    expect((alert.textContent ?? '').length).toBeLessThanOrEqual(300);

    mode = 'ok';
    fireEvent.click(screen.getByRole('button', { name: 'Try Again' }));
    expect(onReset).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Recovered view')).toBeInTheDocument();

    mode = 'empty';
    rerender(
      <ErrorBoundary resetKey="live:analyst" onReset={onReset}>
        <Boom />
      </ErrorBoundary>,
    );
    expect(screen.getByRole('alert')).toHaveTextContent('An unexpected rendering error occurred.');

    mode = 'ok';
    rerender(
      <ErrorBoundary resetKey="demo:analyst" onReset={onReset}>
        <Boom />
      </ErrorBoundary>,
    );
    expect(screen.getByText('Recovered view')).toBeInTheDocument();
    consoleErr.mockRestore();
  });

  it('App isolates tab render crash inside ErrorBoundary and recovers when switching tabs', async () => {
    const consoleErr = vi.spyOn(console, 'error').mockImplementation(() => {});
    const callServerTool = vi.fn(async (_tool: string, args: Record<string, unknown>) => ({
      server_api_version: 18,
      active_tab: typeof args?.tab === 'string' ? args.tab : 'overview',
      currency: 'USD',
      data_mode: 'live',
      net_worth: SAMPLE_NW,
    }));
    const badNw = { ...SAMPLE_NW, totals: null as unknown as NetWorthSummary['totals'] };
    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: badNw,
        }}
      />,
    );
    expect(screen.getByTestId('tab-error-boundary')).toBeInTheDocument();
    const tabs = screen.getAllByRole('tab');
    await act(async () => {
      fireEvent.click(tabs[1]);
    });
    expect(screen.queryByTestId('tab-error-boundary')).not.toBeInTheDocument();
    consoleErr.mockRestore();
  });

  it('OverviewTab Discuss button guards double-clicks, surfaces/dismisses errors, and clears on mode reset', async () => {
    let rejectSend!: (err: Error) => void;
    const sendMessage = vi.fn(
      () =>
        new Promise<void>((_res, rej) => {
          rejectSend = rej;
        }),
    );
    const bridge = makeBridge({ sendMessage });

    const { rerender } = render(
      <OverviewTab
        netWorth={SAMPLE_NW}
        currency="USD"
        bridge={bridge}
        dataModeResetSeq={0}
        onLoadDemo={vi.fn(async () => {})}
      />,
    );

    const btn = screen.getByRole('button', { name: /Discuss in Chat/i });
    act(() => {
      fireEvent.click(btn);
      fireEvent.click(btn);
    });
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute('aria-busy', 'true');

    await act(async () => {
      rejectSend(new Error('Chat unavailable'));
    });
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Chat unavailable'));
    fireEvent.click(screen.getByRole('button', { name: /Dismiss/i }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // Trigger error again and verify dataModeResetSeq clears it
    sendMessage.mockImplementationOnce(() => Promise.reject(new Error('Mode switched error')));
    await act(async () => {
      fireEvent.click(btn);
    });
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Mode switched error'));
    rerender(
      <OverviewTab
        netWorth={SAMPLE_NW}
        currency="USD"
        bridge={bridge}
        dataModeResetSeq={1}
        onLoadDemo={vi.fn(async () => {})}
      />,
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('primary tablist supports roving tabIndex, ArrowRight/ArrowLeft wrapping, Home/End, and ARIA linkage', async () => {
    const callServerTool = vi.fn(async (_tool: string, args: Record<string, unknown>) => ({
      server_api_version: 18,
      active_tab: typeof args?.tab === 'string' ? args.tab : 'overview',
      currency: 'USD',
      data_mode: 'live',
      net_worth: SAMPLE_NW,
    }));
    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
        }}
      />,
    );

    const mainEl = screen.getByRole('main');
    const panelEl = screen.getByRole('tabpanel');
    expect(mainEl).not.toBe(panelEl);
    expect(mainEl).toContainElement(panelEl);

    const tabs = screen.getAllByRole('tab');
    expect(tabs[0]).toHaveAttribute('aria-selected', 'true');
    expect(panelEl).toHaveAttribute('aria-labelledby', tabs[0].id);
    expect(tabs[0]).toHaveAttribute('aria-controls', panelEl.id);

    tabs[0].focus();
    await act(async () => {
      fireEvent.keyDown(tabs[0], { key: 'ArrowRight' });
    });
    expect(document.activeElement).toBe(tabs[1]);
    expect(tabs[1]).toHaveAttribute('tabindex', '0');
    expect(tabs[1]).toHaveAttribute('aria-selected', 'true');
    expect(tabs[0]).toHaveAttribute('tabindex', '-1');

    await act(async () => {
      fireEvent.keyDown(tabs[1], { key: 'ArrowLeft' });
    });
    expect(document.activeElement).toBe(tabs[0]);
    // Wrap backwards from first tab to last
    await act(async () => {
      fireEvent.keyDown(tabs[0], { key: 'ArrowLeft' });
    });
    expect(document.activeElement).toBe(tabs[tabs.length - 1]);
    // Wrap forwards from last tab to first
    await act(async () => {
      fireEvent.keyDown(tabs[tabs.length - 1], { key: 'ArrowRight' });
    });
    expect(document.activeElement).toBe(tabs[0]);

    await act(async () => {
      fireEvent.keyDown(tabs[0], { key: 'End' });
    });
    expect(document.activeElement).toBe(tabs[tabs.length - 1]);
    await act(async () => {
      fireEvent.keyDown(tabs[tabs.length - 1], { key: 'Home' });
    });
    expect(document.activeElement).toBe(tabs[0]);
  });

  it('TaxTab guards synchronous double-click chat handoff and skips sendMessage when unmounted mid-await', async () => {
    let resolveCtx!: () => void;
    const updateModelContext = vi.fn(
      () =>
        new Promise<void>((res) => {
          resolveCtx = res;
        }),
    );
    const sendMessage = vi.fn(async () => {});
    const bridge = makeBridge({ updateModelContext, sendMessage });
    const { unmount } = render(
      <TaxTab
        tlh={makeTlh('US')}
        taxPlan={makeTaxPlan('US')}
        currency="USD"
        filters={{
          min_loss_usd: 500,
          min_loss_pct: 5,
          tax_residency_pack: 'US',
          roth_conversion_usd: 0,
          gain_harvest_target_usd: 0,
        }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    const btn = screen.getByRole('button', { name: /Discuss Tax Plan in Chat/i });
    act(() => {
      fireEvent.click(btn);
      fireEvent.click(btn);
    });
    expect(updateModelContext).toHaveBeenCalledTimes(1);
    expect(btn).toHaveAttribute('aria-busy', 'true');

    unmount();
    await act(async () => {
      resolveCtx();
    });
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it('TaxTab skips sendMessage when host revokes bridge.canMessage mid-await', async () => {
    let resolveCtx!: () => void;
    const updateModelContext = vi.fn(
      () =>
        new Promise<void>((res) => {
          resolveCtx = res;
        }),
    );
    const sendMessage = vi.fn(async () => {});
    const filters = {
      min_loss_usd: 500,
      min_loss_pct: 5,
      tax_residency_pack: 'US',
      roth_conversion_usd: 0,
      gain_harvest_target_usd: 0,
    };
    const { rerender } = render(
      <TaxTab
        tlh={makeTlh('US')}
        taxPlan={makeTaxPlan('US')}
        currency="USD"
        filters={filters}
        bridge={makeBridge({ updateModelContext, sendMessage, canMessage: true })}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Discuss Tax Plan in Chat/i }));
    });
    rerender(
      <TaxTab
        tlh={makeTlh('US')}
        taxPlan={makeTaxPlan('US')}
        currency="USD"
        filters={filters}
        bridge={makeBridge({ updateModelContext, sendMessage, canMessage: false })}
        onRecalculate={vi.fn(async () => {})}
      />,
    );
    await act(async () => {
      resolveCtx();
    });
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it('resets TaxTab residency pack across Demo -> Live switch and rolls back failed onRecalculate cleanly', async () => {
    let mode: 'demo' | 'live' = 'demo';
    let failTax = false;
    const callServerTool = vi.fn(async (toolName: string, args: Record<string, unknown>) => {
      if (toolName === 'switch_data_mode') {
        mode = 'live';
        return { data_mode: 'live' };
      }
      if (toolName === 'app_get_dashboard_state') {
        if (args.tab === 'tax') {
          if (failTax) throw new Error('Tax RPC down');
          const pack = mode === 'demo' ? 'ES' : 'US';
          return {
            server_api_version: 18,
            data_mode: mode,
            tlh: makeTlh(pack),
            tax_plan: makeTaxPlan(pack),
          };
        }
        return {
          server_api_version: 18,
          data_mode: mode,
          connections: {
            data_mode: mode,
            institutions: [],
            country_groups: {},
            gdrive_folders: [],
            recent_documents: [],
            document_status_counts: { parsed: 0, needs_review: 0, ignored: 0, total: 0 },
            needs_review_count: 0,
            imports_dir: '/tmp/imports',
            ip_preflight_enabled: false,
          },
        };
      }
      return {};
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'tax',
          currency: 'USD',
          data_mode: 'demo',
          tlh: makeTlh('ES'),
          tax_plan: makeTaxPlan('ES'),
        }}
      />,
    );

    const select = screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement;
    expect(select.value).toBe('ES');

    // Failed recalculate rolls filter selection back cleanly AND retry catches rejection without unhandled error
    failTax = true;
    fireEvent.change(select, { target: { value: 'EU_GENERIC' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() =>
      expect(screen.getAllByRole('alert').some((el) => /Tax RPC down/.test(el.textContent ?? ''))).toBe(true),
    );
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Retry loading Tax/i }));
    });
    expect(screen.getAllByRole('alert').some((el) => /Tax RPC down/.test(el.textContent ?? ''))).toBe(true);
    failTax = false;

    // Switching away and back proves App rolled committed taxFiltersRef back to 'ES' (not failed 'EU_GENERIC')
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    });
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Switch to Live/i })).toBeInTheDocument();
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    });
    await waitFor(() => {
      expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('ES');
    });

    // Switch Demo -> Live -> Tax & TLH: must NOT leak Demo's 'ES' residency pack into Live
    fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Switch to Live/i })).toBeInTheDocument();
    });
    fireEvent.click(screen.getByRole('button', { name: /Switch to Live/i }));
    await waitFor(() => expect(mode).toBe('live'));

    fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    await waitFor(() => {
      expect(screen.getByDisplayValue('US (IRS §1091 + FBAR/PFIC)')).toBeInTheDocument();
    });
  });

  it('rolls back abandoned TaxTab recalculate when superseded by leaving the tab', async () => {
    let resolveTax!: (val: Record<string, unknown>) => void;
    const callServerTool = vi.fn((_toolName: string, args: Record<string, unknown>) => {
      if (args.tab === 'tax') {
        return new Promise<Record<string, unknown>>((res) => {
          resolveTax = res;
        });
      }
      return Promise.resolve({
        server_api_version: 18,
        data_mode: 'live',
        connections: {
          data_mode: 'live',
          institutions: [],
          country_groups: {},
          gdrive_folders: [],
          recent_documents: [],
          document_status_counts: { parsed: 0, needs_review: 0, ignored: 0, total: 0 },
          needs_review_count: 0,
          imports_dir: '/tmp/imports',
          ip_preflight_enabled: false,
        },
      });
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'tax',
          currency: 'USD',
          data_mode: 'live',
          tlh: makeTlh('ES'),
          tax_plan: makeTaxPlan('ES'),
        }}
      />,
    );

    const select = screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: 'EU_GENERIC' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));

    // Abandon Tax before RPC resolves by switching to Connections
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Connections/i }));
    });
    await act(async () => {
      resolveTax({
        server_api_version: 18,
        data_mode: 'live',
        tlh: makeTlh('EU_GENERIC'),
        tax_plan: makeTaxPlan('EU_GENERIC'),
      });
    });

    // Returning to Tax must NOT re-send the abandoned 'EU_GENERIC' filter
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    });
    const lastTaxCall = [...callServerTool.mock.calls].reverse().find((c) => c[1]?.tab === 'tax');
    expect((lastTaxCall?.[1]?.filters as Record<string, unknown> | undefined)?.tax_residency_pack).toBe('ES');
  });

  it('does not commit tax_residency_pack from a partial dashboard_state payload and rolls back failed Recalculate to US after complete load', async () => {
    let phase: 'partial' | 'complete' | 'fail' = 'partial';
    const callServerTool = vi.fn(async (_toolName: string, args: Record<string, unknown>) => {
      if (args.tab === 'tax') {
        if (phase === 'partial') {
          return {
            server_api_version: 18,
            data_mode: 'live',
            tlh: makeTlh('EU_GENERIC'),
          };
        }
        if (phase === 'complete') {
          return {
            server_api_version: 18,
            data_mode: 'live',
            tlh: makeTlh('US'),
            tax_plan: makeTaxPlan('US'),
          };
        }
        throw new Error('Tax RPC failed');
      }
      return {
        server_api_version: 18,
        data_mode: 'live',
        net_worth: SAMPLE_NW,
      };
    });

    render(
      <App
        testBridge={makeBridge({ callServerTool })}
        initialState={{
          active_tab: 'overview',
          currency: 'USD',
          data_mode: 'live',
          net_worth: SAMPLE_NW,
        }}
      />,
    );

    // 1. Partial payload (tlh only, missing tax_plan) triggers incomplete-payload rollback:
    // committedTaxFiltersRef must remain '' (NOT stuck on 'EU_GENERIC').
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    });
    await waitFor(() =>
      expect(screen.getAllByRole('alert').some((el) => /incomplete|missing/i.test(el.textContent ?? ''))).toBe(true),
    );
    expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US_ES');

    // 2. Complete payload populates 'US'; subsequent failed Recalculate from 'ES' rolls back to 'US'.
    phase = 'complete';
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Overview/i }));
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('tab', { name: /Tax & TLH/i }));
    });
    await waitFor(() => {
      expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');
    });

    phase = 'fail';
    fireEvent.change(screen.getByLabelText(/Tax Residency Pack/i), { target: { value: 'ES' } });
    fireEvent.click(screen.getByRole('button', { name: /Recalculate/i }));
    await waitFor(() => {
      expect(screen.getAllByRole('alert').some((el) => /Tax RPC failed/.test(el.textContent ?? ''))).toBe(true);
      expect((screen.getByLabelText(/Tax Residency Pack/i) as HTMLSelectElement).value).toBe('US');
    });
  });

  it('BackupRestoreCard renders warnings returned by app_export_backup', async () => {
    const callServerTool = vi.fn(async (toolName: string) => {
      if (toolName === 'app_list_backups') {
        return { backups: [], backups_dir: '/tmp/backups' };
      }
      if (toolName === 'app_export_backup') {
        return {
          status: 'exported',
          filename: 'financial-planner-backup-test.zip',
          backup_path: '/tmp/backups/financial-planner-backup-test.zip',
          size_bytes: 2048,
          scope: 'full',
          schema_version: 8,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          summary: { institutions: 1 },
          warnings: ["Dropped legacy or non-canonical 'mcp_url' from institution 'schwab_leg' (schwab_mcp)"],
        };
      }
      return {};
    });

    render(
      <BackupRestoreCard
        connections={makeConnections()}
        dataMode="live"
        bridge={makeBridge({ callServerTool })}
        onRefresh={vi.fn(async () => {})}
        onChecklistAction={vi.fn()}
      />,
    );

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Create Export Backup/i }));
    });
    await waitFor(() => {
      expect(screen.getByText(/Dropped legacy or non-canonical 'mcp_url'/i)).toBeInTheDocument();
    });

    // When warnings is empty, no warning list renders
    callServerTool.mockImplementationOnce(async (toolName: string) => {
      if (toolName === 'app_export_backup') {
        return {
          status: 'exported',
          filename: 'financial-planner-backup-clean.zip',
          backup_path: '/tmp/backups/financial-planner-backup-clean.zip',
          size_bytes: 2048,
          scope: 'full',
          schema_version: 8,
          has_encrypted_credentials: false,
          encrypted_credentials_count: 0,
          summary: { institutions: 1 },
          warnings: [],
        };
      }
      return {};
    });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Create Export Backup/i }));
    });
    await waitFor(() => {
      expect(screen.getByText(/financial-planner-backup-clean\.zip/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Dropped legacy or non-canonical/i)).not.toBeInTheDocument();
    expect(document.querySelector('ul.fp-alert--warn')).toBeNull();
  });
});
