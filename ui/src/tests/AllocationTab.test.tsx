import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  AllocationTab,
  buildAllocationChartData,
  formatAllocationTooltipValue,
} from '../components/AllocationTab';
import {
  AllocationTargetInput,
  RebalancingPlan,
  TickerCategoryMapping,
} from '../types';
import { makeBridge } from './fixtures';

const SAMPLE_PLAN: RebalancingPlan = {
  read_only_notice: 'Read-only rebalancing plan. No trades have been placed or drafted.',
  mode: 'cash_only',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-12-06',
  total_value_usd: 200000,
  contribution_usd: 10000,
  post_trade_total_usd: 210000,
  target_sum_pct: 100,
  drift_alerts: ['S&P 500: 60.0% vs target 50.0% (drift +10.0%)'],
  concentration_alerts: [],
  residual_drift_notes: [],
  currency_exposure_pct: { USD: 100 },
  available_categories: ['S&P 500', 'International Equity', 'Tech', 'US Fixed Income', 'Growth'],
  uncategorized_count: 0,
  categories: [
    {
      category: 'S&P 500',
      current_value_usd: 120000,
      current_pct: 60,
      target_pct: 50,
      drift_abs_pct: 10,
      drift_rel_pct: 20,
      drift_breached: true,
      action: 'Hold',
      trade_amount_usd: 0,
      preferred_ticker: 'VOO',
      estimated_shares: null,
      post_trade_value_usd: 120000,
      post_trade_pct: 57.1,
      tax_note: '',
      holdings_count: 2,
      holdings: [
        {
          ticker: 'VOO',
          normalized_ticker: 'VOO',
          name: 'Vanguard S&P 500 ETF',
          value_usd: 90000,
          weight_pct: 45,
          account_count: 2,
          category_locked: false,
        },
        {
          ticker: 'SPY',
          normalized_ticker: 'SPY',
          name: 'SPDR S&P 500 ETF',
          value_usd: 30000,
          weight_pct: 15,
          account_count: 1,
          category_locked: true,
        },
      ],
    },
    {
      category: 'International Equity',
      current_value_usd: 50000,
      current_pct: 25,
      target_pct: 50,
      drift_abs_pct: -25,
      drift_rel_pct: -50,
      drift_breached: true,
      action: 'Buy',
      trade_amount_usd: 10000,
      preferred_ticker: 'VEA',
      estimated_shares: 200,
      post_trade_value_usd: 60000,
      post_trade_pct: 28.6,
      tax_note: 'Deploy new cash',
      holdings_count: 1,
      holdings: [
        {
          ticker: 'VEA',
          normalized_ticker: 'VEA',
          name: 'Vanguard FTSE Developed Markets ETF',
          value_usd: 50000,
          weight_pct: 25,
          account_count: 1,
          category_locked: false,
        },
      ],
    },
    {
      category: 'Tech',
      current_value_usd: 30000,
      current_pct: 15,
      target_pct: 0,
      drift_abs_pct: 15,
      drift_rel_pct: 0,
      drift_breached: true,
      action: 'Hold',
      trade_amount_usd: 0,
      preferred_ticker: null,
      estimated_shares: null,
      post_trade_value_usd: 30000,
      post_trade_pct: 14.3,
      tax_note: '',
      holdings_count: 1,
      holdings: [
        {
          ticker: 'QQQ',
          normalized_ticker: 'QQQ',
          name: 'Invesco QQQ Trust',
          value_usd: 30000,
          weight_pct: 15,
          account_count: 1,
          category_locked: true,
        },
      ],
    },
  ],
};

const SAMPLE_MAPPINGS: TickerCategoryMapping[] = [
  { normalized_ticker: 'SPY', category: 'S&P 500', source: 'user', updated_at: '2026-12-06T10:00:00Z' },
  { normalized_ticker: 'QQQ', category: 'Tech', source: 'sheets_setup', updated_at: '2026-12-05T10:00:00Z' },
  { normalized_ticker: 'BND', category: 'US Fixed Income', source: 'csv_import', updated_at: '2026-12-04T10:00:00Z' },
];

describe('AllocationTab', () => {
  it('renders loading placeholder when rebalancing is null', () => {
    render(
      <AllocationTab
        rebalancing={null}
        currency="USD"
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );
    expect(screen.getByText(/Loading Allocation & Rebalancing analysis/i)).toBeInTheDocument();
  });

  it('expands category rows to display holdings sub-table and supports inline category edit, custom category, lock/reset, and canEdit=false gating', async () => {
    const onSetTickerCategory = vi.fn(async (req) => ({
      normalized_ticker: req.ticker,
      category: req.category ?? null,
      new_category: req.reset_to_auto ? 'S&P 500' : null,
      deleted: Boolean(req.reset_to_auto),
      holdings_updated: 2,
    }));

    const { rerender } = render(
      <AllocationTab
        rebalancing={SAMPLE_PLAN}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        tickerCategories={SAMPLE_MAPPINGS}
        onRecalculate={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onReclassifyHoldings={vi.fn(async () => ({
          updated_count: 0,
          unchanged_count: 4,
          locked_count: 2,
          changes: [],
        }))}
        onSaveAllocationTargets={vi.fn(async () => {})}
      />,
    );

    // Diversified portfolio with 0 uncategorized holdings does NOT show hint banner
    expect(screen.queryByTestId('allocation-category-hint')).not.toBeInTheDocument();

    // Expand S&P 500 row -> reveals VOO (2 accts) & SPY (locked)
    const spToggle = screen.getByRole('button', { name: /S&P 500.*\(2\)/i });
    expect(spToggle).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(spToggle);
    expect(spToggle).toHaveAttribute('aria-expanded', 'true');

    const subTable = screen.getByRole('table', { name: 'Holdings in S&P 500' });
    expect(within(subTable).getByText('VOO')).toBeInTheDocument();
    expect(within(subTable).getByText('(2 accts)')).toBeInTheDocument();
    expect(within(subTable).getByText('Vanguard S&P 500 ETF')).toBeInTheDocument();
    expect(within(subTable).getByText('$90,000')).toBeInTheDocument();
    expect(within(subTable).getByText('45.0%')).toBeInTheDocument();

    // Inline dropdown category change on VOO
    const vooSelect = within(subTable).getByLabelText('Category for VOO') as HTMLSelectElement;
    fireEvent.change(vooSelect, { target: { value: 'US Equity' } });
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenCalledWith({ ticker: 'VOO', category: 'US Equity' });
      expect(screen.getByRole('status')).toHaveTextContent(/Set VOO → US Equity across 2 holdings \(sync-locked\)/i);
    });

    // + Custom category... -> Escape cancels and restores focus -> Enter saves custom category
    fireEvent.change(vooSelect, { target: { value: '__custom__' } });
    const customInput = within(subTable).getByLabelText('Custom category for VOO') as HTMLInputElement;
    fireEvent.keyDown(customInput, { key: 'Escape' });
    await waitFor(() => {
      expect(within(subTable).queryByLabelText('Custom category for VOO')).not.toBeInTheDocument();
      expect(document.activeElement).toBe(within(subTable).getByLabelText('Category for VOO'));
    });

    fireEvent.change(within(subTable).getByLabelText('Category for VOO'), { target: { value: '__custom__' } });
    const customInput2 = within(subTable).getByLabelText('Custom category for VOO');
    fireEvent.change(customInput2, { target: { value: 'Core Index' } });
    fireEvent.keyDown(customInput2, { key: 'Enter' });
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenCalledWith({ ticker: 'VOO', category: 'Core Index' });
    });

    // Locked holding SPY shows lock indicator and Reset to Auto button
    expect(within(subTable).getByLabelText('Category sync-locked for SPY')).toBeInTheDocument();
    fireEvent.click(within(subTable).getByRole('button', { name: 'Reset SPY category to auto' }));
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenCalledWith({ ticker: 'SPY', reset_to_auto: true });
      expect(screen.getByRole('status')).toHaveTextContent(/Reset SPY to automatic classification/i);
    });

    // canEdit=false renders read-only badges in expanded sub-table and disables Edit Targets / Auto-Categorize
    rerender(
      <AllocationTab
        rebalancing={SAMPLE_PLAN}
        currency="USD"
        bridge={makeBridge()}
        canEdit={false}
        tickerCategories={SAMPLE_MAPPINGS}
        onRecalculate={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onReclassifyHoldings={vi.fn(async () => ({
          updated_count: 0,
          unchanged_count: 4,
          locked_count: 2,
          changes: [],
        }))}
        onSaveAllocationTargets={vi.fn(async () => {})}
      />,
    );
    expect(within(screen.getByRole('table', { name: 'Holdings in S&P 500' })).queryByLabelText('Category for VOO')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Edit Targets/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Auto-Categorize/i })).toBeDisabled();
  });

  it('shows classification hint banner for uncategorized or single-category multi-ticker portfolios and wires 1-click Auto-Categorize', async () => {
    const onReclassifyHoldings = vi.fn(async () => ({
      updated_count: 3,
      unchanged_count: 1,
      locked_count: 0,
      changes: [],
    }));

    const singleCatPlan: RebalancingPlan = {
      ...SAMPLE_PLAN,
      uncategorized_count: 0,
      categories: [
        {
          ...SAMPLE_PLAN.categories[0],
          current_pct: 100,
          holdings_count: 5,
        },
        {
          ...SAMPLE_PLAN.categories[1],
          current_value_usd: 0,
          current_pct: 0,
          holdings_count: 0,
          holdings: [],
        },
      ],
    };

    const { rerender } = render(
      <AllocationTab
        rebalancing={singleCatPlan}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onReclassifyHoldings={onReclassifyHoldings}
      />,
    );

    const hintBanner = screen.getByTestId('allocation-category-hint');
    expect(hintBanner).toHaveTextContent(/100% of your 5-ticker portfolio is currently grouped under S&P 500/i);
    fireEvent.click(within(hintBanner).getByRole('button', { name: /Auto-Categorize/i }));
    await waitFor(() => {
      expect(onReclassifyHoldings).toHaveBeenCalledTimes(1);
    });

    // Uncategorized holdings trigger hint banner as well
    rerender(
      <AllocationTab
        rebalancing={{ ...SAMPLE_PLAN, uncategorized_count: 2 }}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onReclassifyHoldings={onReclassifyHoldings}
      />,
    );
    expect(screen.getByTestId('allocation-category-hint')).toHaveTextContent(/2 holdings are currently uncategorized/i);
  });

  it('supports inline Target Allocation % editor with quick-add pills, live total warning, Normalize to 100%, validation, and save', async () => {
    let failFirstSave = true;
    const onSaveAllocationTargets = vi.fn(async (_targets: AllocationTargetInput[]) => {
      if (failFirstSave) {
        failFirstSave = false;
        throw new Error('Profile write failed');
      }
    });

    render(
      <AllocationTab
        rebalancing={SAMPLE_PLAN}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onSaveAllocationTargets={onSaveAllocationTargets}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Edit Targets/i }));
    const editor = screen.getByRole('region', { name: 'Edit Target Allocations' });
    expect(within(editor).getByTestId('target-total-badge')).toHaveTextContent('Total: 100.0%');

    // Quick-add pill for held 0%-target category "Tech (15.0%)"
    fireEvent.click(within(editor).getByRole('button', { name: /Tech \(15\.0%\)/i }));
    expect((within(editor).getByLabelText('Target category row 3') as HTMLInputElement).value).toBe('Tech');
    expect((within(editor).getByLabelText('Preferred ticker row 3') as HTMLInputElement).value).toBe('QQQ');

    // Set Tech to 20% -> total becomes 120% (warning) -> Normalize to 100% scales to exact 100.0%
    fireEvent.change(within(editor).getByLabelText('Target percent row 3'), { target: { value: '20' } });
    expect(within(editor).getByTestId('target-total-badge')).toHaveTextContent('Total: 120.0% (target 100%)');
    fireEvent.click(within(editor).getByRole('button', { name: /Normalize to 100%/i }));
    expect(within(editor).getByTestId('target-total-badge')).toHaveTextContent('Total: 100.0%');

    // Validation: duplicate category (case-insensitive) blocks save
    fireEvent.click(within(editor).getByRole('button', { name: /Add Target/i }));
    fireEvent.change(within(editor).getByLabelText('Target category row 4'), { target: { value: 'tech' } });
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    expect(within(editor).getByRole('alert')).toHaveTextContent(/Duplicate category/i);
    expect(onSaveAllocationTargets).not.toHaveBeenCalled();

    // Remove duplicate row, test out-of-range percentage validation
    fireEvent.click(within(editor).getByRole('button', { name: 'Remove target row 4' }));
    fireEvent.change(within(editor).getByLabelText('Target percent row 3'), { target: { value: '150' } });
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    expect(within(editor).getByRole('alert')).toHaveTextContent(/between 0 and 100/i);
    expect(onSaveAllocationTargets).not.toHaveBeenCalled();

    // Fix row 3 back to 20, normalize, first save fails -> error kept inline, second succeeds
    fireEvent.change(within(editor).getByLabelText('Target percent row 3'), { target: { value: '20' } });
    fireEvent.click(within(editor).getByRole('button', { name: /Normalize to 100%/i }));
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    await waitFor(() => {
      expect(within(editor).getByRole('alert')).toHaveTextContent('Profile write failed');
    });

    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    await waitFor(() => {
      expect(onSaveAllocationTargets).toHaveBeenCalledTimes(2);
      expect(screen.queryByRole('region', { name: 'Edit Target Allocations' })).not.toBeInTheDocument();
      expect(screen.getByRole('status')).toHaveTextContent('Saved 3 allocation targets.');
    });

    const savedPayload = onSaveAllocationTargets.mock.calls[1]?.[0] ?? [];
    expect(savedPayload).toHaveLength(3);
    const sumSaved = savedPayload.reduce((acc, t) => acc + t.target_pct, 0);
    expect(sumSaved).toBeCloseTo(100, 1);
  });

  it('switches to dense angled chart layout when more than 6 categories are present and opens TickerCategoryManager cleanly', async () => {
    const tenCategories = Array.from({ length: 10 }, (_, idx) => ({
      ...SAMPLE_PLAN.categories[0],
      category: `Category ${idx + 1}`,
      current_value_usd: 10000,
      current_pct: 10,
      target_pct: 10,
      drift_abs_pct: 0,
      drift_rel_pct: 0,
      drift_breached: false,
      holdings_count: 1,
      holdings: [
        {
          ticker: `ETF${idx + 1}`,
          normalized_ticker: `ETF${idx + 1}`,
          name: `Demo Fund ${idx + 1}`,
          value_usd: 10000,
          weight_pct: 10,
          account_count: 1,
          category_locked: false,
        },
      ],
    }));

    const onImportTickerCategories = vi.fn(async () => ({
      imported_count: 2,
      holdings_updated: 2,
      skipped_rows: 1,
      warnings: ['Conflicting duplicate for QQQ — kept last row'],
      reclassified_count: 1,
    }));

    const { container } = render(
      <AllocationTab
        rebalancing={{ ...SAMPLE_PLAN, categories: tenCategories }}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        tickerCategories={SAMPLE_MAPPINGS}
        onRecalculate={vi.fn(async () => {})}
        onImportTickerCategories={onImportTickerCategories}
      />,
    );

    const chartWrap = container.querySelector('[data-dense-chart="true"]') as HTMLElement;
    expect(chartWrap).not.toBeNull();
    expect(chartWrap.style.height).toBe('280px');

    // Open Manage Categories -> verify source badges & paste import with warnings
    fireEvent.click(screen.getByRole('button', { name: /Manage Categories/i }));
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    expect(within(mgr).getByText('Manual')).toBeInTheDocument();
    expect(within(mgr).getByText('Sheet Setup')).toBeInTheDocument();
    expect(within(mgr).getByText('CSV Import')).toBeInTheDocument();

    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    fireEvent.change(within(mgr).getByLabelText('Paste ticker category mappings'), {
      target: { value: 'VOO\tUSD\tS&P 500\nQQQ\tUSD\tTech' },
    });
    fireEvent.click(within(mgr).getByLabelText(/Also auto-categorize remaining unlocked holdings/i));
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));

    await waitFor(() => {
      expect(onImportTickerCategories).toHaveBeenCalledWith({
        raw_text: 'VOO\tUSD\tS&P 500\nQQQ\tUSD\tTech',
        apply_auto_reclassify: true,
      });
      expect(within(mgr).getByText(/Imported 2 ticker mappings/i)).toBeInTheDocument();
      expect(within(mgr).getByText(/Conflicting duplicate for QQQ/i)).toBeInTheDocument();
    });
  });

  it('preserves configured drift bands and 0% targets on round-trip, normalizes 64 equal rows to exact 100.0% without zeroing any row, and flags negative target inputs', async () => {
    const onSaveAllocationTargets = vi.fn(async (_targets: AllocationTargetInput[]) => {});
    const planWithBands: RebalancingPlan = {
      ...SAMPLE_PLAN,
      categories: [
        {
          ...SAMPLE_PLAN.categories[0],
          target_pct: 70,
          drift_band_abs_pct: 2,
          drift_band_rel_pct: 20,
          has_target: true,
        },
        {
          ...SAMPLE_PLAN.categories[1],
          target_pct: 30,
          drift_band_abs_pct: 1.5,
          drift_band_rel_pct: 15,
          has_target: true,
        },
        {
          ...SAMPLE_PLAN.categories[2],
          target_pct: 0,
          drift_band_abs_pct: 3,
          drift_band_rel_pct: 25,
          has_target: true,
        },
      ],
    };

    const { unmount } = render(
      <AllocationTab
        rebalancing={planWithBands}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onSaveAllocationTargets={onSaveAllocationTargets}
      />,
    );

    const editBtn = screen.getByRole('button', { name: /Edit Targets/i });
    fireEvent.click(editBtn);
    const editor = screen.getByRole('region', { name: 'Edit Target Allocations' });
    expect(editBtn).toHaveAttribute('aria-controls', editor.id);

    // Hydrated drift bands + configured 0% target preserved
    expect((within(editor).getByLabelText('Abs drift band row 1') as HTMLInputElement).value).toBe('2');
    expect((within(editor).getByLabelText('Abs drift band row 2') as HTMLInputElement).value).toBe('1.5');
    expect((within(editor).getByLabelText('Target category row 3') as HTMLInputElement).value).toBe('Tech');
    expect((within(editor).getByLabelText('Target percent row 3') as HTMLInputElement).value).toBe('0');
    expect((within(editor).getByLabelText('Abs drift band row 3') as HTMLInputElement).value).toBe('3');

    // Negative inputs: [110, -10] sums to 100.0 but MUST remain warning badge with "(check values)" and disable Normalize
    fireEvent.change(within(editor).getByLabelText('Target percent row 1'), { target: { value: '110' } });
    fireEvent.change(within(editor).getByLabelText('Target percent row 2'), { target: { value: '-10' } });
    const badge = within(editor).getByTestId('target-total-badge');
    expect(badge.className).toContain('fp-badge--warn');
    expect(badge.className).not.toContain('fp-badge--ok');
    expect(badge).toHaveTextContent('Total: 100.0% (check values)');
    expect(within(editor).getByRole('button', { name: /Normalize to 100%/i })).toBeDisabled();

    // Overflowing finite sum (1e308 + 1e308 -> Infinity) shows "Total: Invalid (check values)" and disables Normalize
    fireEvent.change(within(editor).getByLabelText('Target percent row 1'), { target: { value: '1e308' } });
    fireEvent.change(within(editor).getByLabelText('Target percent row 2'), { target: { value: '1e308' } });
    expect(badge).toHaveTextContent('Total: Invalid (check values)');
    expect(within(editor).getByRole('button', { name: /Normalize to 100%/i })).toBeDisabled();

    // Restore valid targets + add a 4th row (must default to driftBandAbsPct='2', driftBandRelPct=20)
    fireEvent.change(within(editor).getByLabelText('Target percent row 1'), { target: { value: '70' } });
    fireEvent.change(within(editor).getByLabelText('Target percent row 2'), { target: { value: '30' } });
    fireEvent.click(within(editor).getByRole('button', { name: /Add Target/i }));
    expect((within(editor).getByLabelText('Abs drift band row 4') as HTMLInputElement).value).toBe('2');
    fireEvent.change(within(editor).getByLabelText('Target category row 4'), { target: { value: 'REIT' } });

    // Preferred ticker max length matches server 32-char contract (33 chars rejected, 32 chars accepted)
    const ticker33 = 'A'.repeat(33);
    const ticker32 = 'A'.repeat(32);
    fireEvent.change(within(editor).getByLabelText('Preferred ticker row 4'), { target: { value: ticker33 } });
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    expect(within(editor).getByRole('alert')).toHaveTextContent(/Preferred ticker is invalid/i);
    expect(onSaveAllocationTargets).not.toHaveBeenCalled();

    fireEvent.change(within(editor).getByLabelText('Preferred ticker row 4'), { target: { value: ticker32 } });
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));

    await waitFor(() => {
      expect(onSaveAllocationTargets).toHaveBeenCalledWith([
        {
          category: 'S&P 500',
          target_pct: 70,
          drift_band_abs_pct: 2,
          drift_band_rel_pct: 20,
          preferred_ticker: 'VOO',
        },
        {
          category: 'International Equity',
          target_pct: 30,
          drift_band_abs_pct: 1.5,
          drift_band_rel_pct: 15,
          preferred_ticker: 'VEA',
        },
        {
          category: 'Tech',
          target_pct: 0,
          drift_band_abs_pct: 3,
          drift_band_rel_pct: 25,
          preferred_ticker: null,
        },
        {
          category: 'REIT',
          target_pct: 0,
          drift_band_abs_pct: 2,
          drift_band_rel_pct: 20,
          preferred_ticker: ticker32,
        },
      ]);
      // Focus restored to Edit Targets button after save closes editor
      expect(document.activeElement).toBe(editBtn);
    });
    unmount();

    // Hamilton Largest Remainder normalization: 64 equal rows (1% each) -> exact 100.0%, zero rows wiped to 0%
    const sixtyFourPlan: RebalancingPlan = {
      ...SAMPLE_PLAN,
      categories: Array.from({ length: 64 }, (_, i) => ({
        ...SAMPLE_PLAN.categories[0],
        category: `Bucket ${i + 1}`,
        target_pct: 1,
        has_target: true,
        drift_band_abs_pct: 2,
        drift_band_rel_pct: 20,
        holdings_count: 0,
        holdings: [],
      })),
    };
    render(
      <AllocationTab
        rebalancing={sixtyFourPlan}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onSaveAllocationTargets={onSaveAllocationTargets}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Edit Targets/i }));
    const editor64 = screen.getByRole('region', { name: 'Edit Target Allocations' });
    expect(within(editor64).getByTestId('target-total-badge')).toHaveTextContent('Total: 64.0%');
    fireEvent.click(within(editor64).getByRole('button', { name: /Normalize to 100%/i }));
    expect(within(editor64).getByTestId('target-total-badge')).toHaveTextContent('Total: 100.0%');

    const values64: number[] = [];
    for (let i = 1; i <= 64; i += 1) {
      const val = Number((within(editor64).getByLabelText(`Target percent row ${i}`) as HTMLInputElement).value);
      expect(val).toBeGreaterThanOrEqual(1.5);
      expect(val).toBeLessThanOrEqual(1.6);
      values64.push(val);
    }
    const exactSum = Math.round(values64.reduce((a, b) => a + b, 0) * 10) / 10;
    expect(exactSum).toBe(100.0);
  });

  it('handles server errors clearing stale status, single-category hint dismiss, focus restoration, >256 KB paste guard, manager Reset-to-Auto, and Escape in custom override input', async () => {
    let failNextCall = false;
    const onSetTickerCategory = vi.fn(async (req) => {
      if (failNextCall) {
        failNextCall = false;
        throw new Error('Override write rejected');
      }
      return {
        normalized_ticker: req.ticker,
        category: req.category ?? null,
        new_category: req.reset_to_auto ? 'S&P 500' : null,
        deleted: Boolean(req.reset_to_auto),
        holdings_updated: 1,
      };
    });
    const onReclassifyHoldings = vi.fn(async () => {
      if (failNextCall) {
        failNextCall = false;
        throw new Error('Reclassify failed');
      }
      return { updated_count: 1, unchanged_count: 2, locked_count: 1, changes: [] };
    });

    const singleCatPlan: RebalancingPlan = {
      ...SAMPLE_PLAN,
      uncategorized_count: 0,
      categories: [
        { ...SAMPLE_PLAN.categories[0], current_pct: 100, holdings_count: 3 },
        { ...SAMPLE_PLAN.categories[1], current_value_usd: 0, current_pct: 0, holdings_count: 0, holdings: [] },
      ],
    };

    render(
      <AllocationTab
        rebalancing={singleCatPlan}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        tickerCategories={SAMPLE_MAPPINGS}
        onRecalculate={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onImportTickerCategories={vi.fn(async () => ({
          imported_count: 0,
          holdings_updated: 0,
          skipped_rows: 0,
          warnings: [],
          reclassified_count: 0,
        }))}
        onReclassifyHoldings={onReclassifyHoldings}
        onSaveAllocationTargets={vi.fn(async () => {})}
      />,
    );

    // Dismiss single-category hint banner
    expect(screen.getByTestId('allocation-category-hint')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Dismiss single-category hint/i }));
    expect(screen.queryByTestId('allocation-category-hint')).not.toBeInTheDocument();

    // Auto-Categorize success -> then failure clears stale statusMessage cleanly
    fireEvent.click(screen.getByRole('button', { name: /^Auto-Categorize$/i }));
    await waitFor(() => {
      expect(screen.getByText(/1 updated, 2 unchanged, 1 sync-locked/i)).toBeInTheDocument();
    });
    failNextCall = true;
    fireEvent.click(screen.getByRole('button', { name: /^Auto-Categorize$/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not auto-categorize holdings: Reclassify failed/i);
      expect(screen.queryByText(/1 updated, 2 unchanged, 1 sync-locked/i)).not.toBeInTheDocument();
    });

    // Manage Categories panel: aria-controls, Escape in custom category restores select focus, >256 KB paste guard, Reset-to-Auto error & success, Close restores trigger focus
    const manageBtn = screen.getByRole('button', { name: /Manage Categories/i });
    fireEvent.click(manageBtn);
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    expect(manageBtn).toHaveAttribute('aria-controls', mgr.id);

    const catSelect = within(mgr).getByLabelText('Category') as HTMLSelectElement;
    fireEvent.change(catSelect, { target: { value: '__custom__' } });
    const customCatInput = within(mgr).getByLabelText('Custom Category');
    fireEvent.keyDown(customCatInput, { key: 'Escape' });
    await waitFor(() => {
      expect(within(mgr).queryByLabelText('Custom Category')).not.toBeInTheDocument();
      expect(document.activeElement).toBe(catSelect);
    });

    // Paste textarea uses label + aria-describedby instructions and enforces 256 KB cap
    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    const textarea = within(mgr).getByLabelText('Paste ticker category mappings');
    expect(textarea).toHaveAccessibleDescription(/Copy-paste TSV or CSV rows/i);
    fireEvent.change(textarea, { target: { value: 'A'.repeat(260 * 1024) } });
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));
    expect(within(mgr).getByRole('alert')).toHaveTextContent(/256 KB import limit/i);

    // Manager Reset to Auto: failure surfaces alert, retry succeeds
    failNextCall = true;
    fireEvent.click(within(mgr).getByRole('button', { name: 'Reset SPY override to auto' }));
    await waitFor(() => {
      expect(within(mgr).getByRole('alert')).toHaveTextContent('Override write rejected');
    });
    fireEvent.click(within(mgr).getByRole('button', { name: 'Reset SPY override to auto' }));
    await waitFor(() => {
      expect(within(mgr).getByText(/Reset SPY to automatic classification → S&P 500/i)).toBeInTheDocument();
    });

    // Close restores focus to Manage Categories button
    fireEvent.click(within(mgr).getByRole('button', { name: 'Close ticker category manager' }));
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: 'Ticker Category Overrides' })).not.toBeInTheDocument();
      expect(document.activeElement).toBe(manageBtn);
    });
  });

  it('disables and gates Target Editor Save Targets symmetrically while an inline holding category edit is in-flight', async () => {
    const deferredSet: { resolve?: () => void } = {};
    const onSetTickerCategory = vi.fn(async () => {
      await new Promise<void>((resolve) => {
        deferredSet.resolve = resolve;
      });
      return {
        normalized_ticker: 'VOO',
        category: 'US Equity',
        new_category: null,
        deleted: false,
        holdings_updated: 1,
      };
    });
    const onSaveAllocationTargets = vi.fn(async () => {});

    render(
      <AllocationTab
        rebalancing={SAMPLE_PLAN}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onSaveAllocationTargets={onSaveAllocationTargets}
      />,
    );

    // Open Edit Targets and expand S&P 500 holdings simultaneously
    fireEvent.click(screen.getByRole('button', { name: /Edit Targets/i }));
    fireEvent.click(screen.getByRole('button', { name: /S&P 500.*\(2\)/i }));

    const editor = screen.getByRole('region', { name: 'Edit Target Allocations' });
    const saveTargetsBtn = within(editor).getByRole('button', { name: /Save Targets/i });
    expect(saveTargetsBtn).not.toBeDisabled();

    // Start an in-flight inline holding category mutation -> Save Targets is disabled AND direct form submit is ignored
    const subTable = screen.getByRole('table', { name: 'Holdings in S&P 500' });
    fireEvent.change(within(subTable).getByLabelText('Category for VOO'), { target: { value: 'US Equity' } });

    expect(saveTargetsBtn).toBeDisabled();
    fireEvent.submit(within(editor).getByRole('form', { name: 'Target allocations form' }));
    expect(onSaveAllocationTargets).not.toHaveBeenCalled();

    // Resolve holding edit -> Save Targets re-enables cleanly
    deferredSet.resolve?.();
    await waitFor(() => {
      expect(saveTargetsBtn).not.toBeDisabled();
    });
  });

  it('gates parent controls and manager Close during in-flight manager mutations, blocks Edit Targets close mid-save, preserves 4-decimal drift bands, and skips >32-char quick-add tickers', async () => {
    const deferredImport: {
      resolve?: (v: {
        imported_count: number;
        holdings_updated: number;
        skipped_rows: number;
        warnings: string[];
        reclassified_count: number;
      }) => void;
    } = {};
    const deferredSave: { resolve?: () => void } = {};
    const onImportTickerCategories = vi.fn(
      () =>
        new Promise<{
          imported_count: number;
          holdings_updated: number;
          skipped_rows: number;
          warnings: string[];
          reclassified_count: number;
        }>((resolve) => {
          deferredImport.resolve = resolve;
        }),
    );
    const onSaveAllocationTargets = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          deferredSave.resolve = resolve;
        }),
    );

    const opaqueLongTicker = 'PLAID_OPAQUE_HOLDING_TICKER_LONGER_THAN_32_CHARS';
    const planWithExtras: RebalancingPlan = {
      ...SAMPLE_PLAN,
      categories: [
        {
          ...SAMPLE_PLAN.categories[0],
          drift_band_abs_pct: 1.2575,
          drift_band_rel_pct: 20,
          has_target: true,
        },
        SAMPLE_PLAN.categories[1],
        {
          ...SAMPLE_PLAN.categories[2],
          target_pct: 0,
          has_target: false,
          preferred_ticker: null,
          holdings: [
            {
              ticker: opaqueLongTicker,
              normalized_ticker: opaqueLongTicker,
              name: 'Synthetic Opaque Position',
              value_usd: 30000,
              weight_pct: 15,
              account_count: 1,
              category_locked: false,
            },
          ],
        },
      ],
    };

    render(
      <AllocationTab
        rebalancing={planWithExtras}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
        onSetTickerCategory={vi.fn(async (req) => ({
          normalized_ticker: req.ticker,
          category: req.category ?? null,
          new_category: null,
          deleted: false,
          holdings_updated: 1,
        }))}
        onImportTickerCategories={onImportTickerCategories}
        onReclassifyHoldings={vi.fn(async () => ({
          updated_count: 0,
          unchanged_count: 3,
          locked_count: 0,
          changes: [],
        }))}
        onSaveAllocationTargets={onSaveAllocationTargets}
      />,
    );

    // 1. Open Target Editor, Manage Categories, and expand S&P 500 holdings simultaneously
    const editTargetsBtn = screen.getByRole('button', { name: /Edit Targets/i });
    const manageBtn = screen.getByRole('button', { name: /Manage Categories/i });
    const autoCatBtn = screen.getByRole('button', { name: /^Auto-Categorize$/i });

    fireEvent.click(editTargetsBtn);
    const editor = screen.getByRole('region', { name: 'Edit Target Allocations' });

    // 4-decimal drift band preserved verbatim (1.2575, not truncated to 1.26)
    expect((within(editor).getByLabelText('Abs drift band row 1') as HTMLInputElement).value).toBe('1.2575');

    // Quick-add on Tech (with >32-char opaque holding ticker) falls back to empty preferred ticker
    fireEvent.click(within(editor).getByRole('button', { name: /Tech \(15\.0%\)/i }));
    expect((within(editor).getByLabelText('Preferred ticker row 3') as HTMLInputElement).value).toBe('');
    fireEvent.click(within(editor).getByRole('button', { name: 'Remove target row 3' }));

    fireEvent.click(screen.getByRole('button', { name: /S&P 500.*\(2\)/i }));
    fireEvent.click(manageBtn);
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });

    // 2. Start in-flight Import Mappings inside TickerCategoryManager ->
    //    parent Auto-Categorize, Manage Categories toggle, manager Close, Save Targets, and inline holding select are ALL disabled
    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    fireEvent.change(within(mgr).getByLabelText('Paste ticker category mappings'), {
      target: { value: 'QQQ,Tech' },
    });
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));

    expect(autoCatBtn).toBeDisabled();
    expect(manageBtn).toBeDisabled();
    expect(within(mgr).getByRole('button', { name: 'Close ticker category manager' })).toBeDisabled();
    expect(within(editor).getByRole('button', { name: /Save Targets/i })).toBeDisabled();
    const subTable = screen.getByRole('table', { name: 'Holdings in S&P 500' });
    expect(within(subTable).getByLabelText('Category for VOO')).toBeDisabled();

    // Resolve manager import -> controls re-enable cleanly
    deferredImport.resolve?.({
      imported_count: 1,
      holdings_updated: 1,
      skipped_rows: 0,
      warnings: [],
      reclassified_count: 0,
    });
    await waitFor(() => {
      expect(autoCatBtn).not.toBeDisabled();
      expect(manageBtn).not.toBeDisabled();
      expect(within(mgr).getByRole('button', { name: 'Close ticker category manager' })).not.toBeDisabled();
      expect(within(editor).getByRole('button', { name: /Save Targets/i })).not.toBeDisabled();
      expect(within(subTable).getByLabelText('Category for VOO')).not.toBeDisabled();
    });

    // 3. Start in-flight Save Targets -> top toolbar Edit Targets toggle is disabled so editor cannot unmount mid-save
    fireEvent.click(within(editor).getByRole('button', { name: /Save Targets/i }));
    expect(editTargetsBtn).toBeDisabled();
    expect(screen.getByRole('region', { name: 'Edit Target Allocations' })).toBeInTheDocument();

    deferredSave.resolve?.();
    await waitFor(() => {
      expect(editTargetsBtn).not.toBeDisabled();
      expect(screen.queryByRole('region', { name: 'Edit Target Allocations' })).not.toBeInTheDocument();
    });
  });

  it('renders Unset target and em-dash drift for untargeted categories (has_target: false), distinguishes breached Hold copy from Within band, and keeps chart Target null for untargeted rows', () => {
    const planWithUntargeted: RebalancingPlan = {
      ...SAMPLE_PLAN,
      categories: [
        {
          ...SAMPLE_PLAN.categories[0],
          has_target: true,
          target_pct: 60,
          drift_abs_pct: 0,
          drift_breached: false,
          action: 'Hold',
          trade_amount_usd: 0,
          tax_note: '',
        },
        {
          ...SAMPLE_PLAN.categories[1],
          category: 'International Equity',
          has_target: true,
          current_value_usd: 40000,
          current_pct: 20,
          target_pct: 40,
          drift_abs_pct: -20,
          drift_breached: true,
          action: 'Hold',
          trade_amount_usd: 0,
          tax_note: '',
        },
        {
          ...SAMPLE_PLAN.categories[1],
          category: 'Energy',
          has_target: true,
          current_value_usd: 20000,
          current_pct: 10,
          target_pct: 0,
          drift_abs_pct: 10,
          drift_breached: true,
          action: 'Sell',
          trade_amount_usd: -20000,
          tax_note: 'Sell taxable lots',
        },
        {
          ...SAMPLE_PLAN.categories[2],
          category: 'Tech',
          has_target: false,
          target_pct: 0,
          drift_abs_pct: 0,
          drift_rel_pct: 0,
          drift_breached: false,
          action: 'Hold',
          trade_amount_usd: 0,
          tax_note: '',
        },
      ],
    };

    render(
      <AllocationTab
        rebalancing={planWithUntargeted}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    const checklist = screen.getByRole('table', { name: 'Rebalancing Action Checklist' });
    const rows = within(checklist).getAllByRole('row');
    // Row 1 = S&P 500 (in-band Hold), Row 2 = Intl Equity (breached Hold), Row 3 = Energy (explicit 0%), Row 4 = Tech (has_target: false)
    const spCells = within(rows[1]).getAllByRole('cell');
    expect(spCells[9]).toHaveTextContent('Within band');

    const intlCells = within(rows[2]).getAllByRole('cell');
    expect(intlCells[4]).toHaveTextContent('-20.0%');
    expect(intlCells[9]).toHaveTextContent('Drift outside band (no trade)');

    const energyCells = within(rows[3]).getAllByRole('cell');
    expect(energyCells[3]).toHaveTextContent('0.0%');
    expect(energyCells[4]).toHaveTextContent('+10.0%');
    expect(energyCells[5]).toHaveTextContent('Sell');

    const techCells = within(rows[4]).getAllByRole('cell');
    expect(techCells[3]).toHaveTextContent('Unset');
    expect(techCells[4]).toHaveTextContent('—');
    expect(techCells[4].querySelector('.fp-badge--warn')).toBeNull();
    expect(techCells[5]).toHaveTextContent('Hold');
    expect(techCells[9]).toHaveTextContent('No target configured');

    // Chart data uses null Target for untargeted rows (distinct from explicit 0% target) and safe Tooltip formatting
    const chartData = buildAllocationChartData(planWithUntargeted.categories);
    expect(chartData.find((d) => d.name === 'Energy')?.Target).toBe(0);
    expect(chartData.find((d) => d.name === 'Tech')?.Target).toBeNull();
    expect(formatAllocationTooltipValue(15.25)).toBe('15.3%');
    expect(formatAllocationTooltipValue(null)).toBe('Unset');
    expect(formatAllocationTooltipValue(undefined)).toBe('Unset');
  });

  it('capability-gates Discuss Plan in Chat, locks synchronous double-clicks, and renders dismissible chat errors', async () => {
    const plan = SAMPLE_PLAN;

    // 1. canMessage=false hides the Discuss button
    const hiddenView = render(
      <AllocationTab
        rebalancing={plan}
        currency="USD"
        bridge={makeBridge({ canMessage: false })}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
      />,
    );
    expect(screen.queryByRole('button', { name: /Discuss Plan in Chat/i })).toBeNull();
    hiddenView.unmount();

    // 2. Clicking Discuss locks button (disabled + aria-busy) and drops synchronous duplicate clicks
    let resolveCtx!: () => void;
    let resolveSend!: () => void;
    const updateModelContext = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveCtx = res;
        }),
    );
    const sendMessage = vi.fn().mockImplementation(
      () =>
        new Promise<void>((res) => {
          resolveSend = res;
        }),
    );
    const activeView = render(
      <AllocationTab
        rebalancing={plan}
        currency="USD"
        bridge={makeBridge({ canMessage: true, canUpdateContext: true, updateModelContext, sendMessage })}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    const discussBtn = screen.getByRole('button', { name: /Discuss Plan in Chat/i });
    act(() => {
      fireEvent.click(discussBtn);
      fireEvent.click(discussBtn);
    });
    await waitFor(() => {
      const busyBtn = screen.getByRole('button', { name: /Opening Chat/i });
      expect(busyBtn).toBeDisabled();
      expect(busyBtn).toHaveAttribute('aria-busy', 'true');
    });
    expect(updateModelContext).toHaveBeenCalledTimes(1);

    resolveCtx();
    await waitFor(() => expect(sendMessage).toHaveBeenCalledTimes(1));
    resolveSend();
    await waitFor(() => {
      const readyBtn = screen.getByRole('button', { name: /Discuss Plan in Chat/i });
      expect(readyBtn).not.toBeDisabled();
      expect(readyBtn).toHaveAttribute('aria-busy', 'false');
    });
    activeView.unmount();

    // 3. Rejection renders FeedbackBanner role="alert" and Dismiss chat error clears it
    render(
      <AllocationTab
        rebalancing={plan}
        currency="USD"
        bridge={makeBridge({
          canMessage: true,
          canUpdateContext: false,
          sendMessage: vi.fn().mockRejectedValue(new Error('Chat bridge disconnected')),
        })}
        canEdit={true}
        onRecalculate={vi.fn(async () => {})}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent('Chat bridge disconnected');
    });
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss chat error' }));
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
