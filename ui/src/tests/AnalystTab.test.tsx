import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { AnalystTab } from '../components/AnalystTab';
import { MetricHelpTip } from '../components/analyst/MetricHelpTip';
import { PortfolioPerformance } from '../types';
import { legendLabels, makeBridge } from './fixtures';

const RICH_PERFORMANCE: PortfolioPerformance = {
  timeframe: '3Y',
  currency: 'EUR',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  start_date: '2023-11-30',
  end_date: '2026-11-27',
  data_points: 37,
  series_frequency: 'monthly',
  stats_frequency: 'monthly',
  stats_observations: 36,
  resampled_for_stats: true,
  primary_benchmark: '^GSPC',
  risk_free_rate_pct: 4.0,
  metrics: {
    twr_pct: 38.5,
    xirr_pct: 12.1,
    cagr_pct: 11.4,
    timing_gap_pct: 0.7,
    volatility_pct: 12.4,
    sharpe_ratio: 0.72,
    sortino_ratio: 1.05,
    calmar_ratio: 0.91,
    ulcer_index_pct: 3.85,
    ulcer_performance_index: 1.92,
    omega_ratio: 1.64,
    max_drawdown_pct: -12.5,
    drawdown_detail: {
      max_drawdown_pct: -12.5,
      peak_date: '2024-03-31',
      trough_date: '2024-09-30',
      recovery_date: '2025-02-28',
      recovery_days: 334,
    },
    return_distribution: {
      observations: 36,
      positive_periods_pct: 66.7,
      best_period_pct: 6.4,
      best_period_date: '2024-11-30',
      worst_period_pct: -5.2,
      worst_period_date: '2024-08-31',
      avg_up_period_pct: 2.35,
      avg_down_period_pct: -1.8,
      gain_loss_ratio: 1.31,
      skewness: -0.22,
      var_95_pct: -4.15,
      cvar_95_pct: -4.85,
      var_eligible: true,
      min_var_samples: 20,
    },
  },
  fx_attribution: {
    display_currency: 'EUR',
    local_usd_twr_pct: 41.2,
    display_twr_pct: 38.5,
    fx_return_pct: -1.91,
    fx_impact_pct: -2.7,
  },
  benchmarks: [
    {
      symbol: '^GSPC',
      label: 'S&P 500',
      available: true,
      observations: 36,
      total_return_pct: 44.0,
      cagr_pct: 12.9,
      volatility_pct: 15.2,
      sharpe_ratio: 0.68,
      max_drawdown_pct: -16.4,
      beta: 0.78,
      alpha_ann_pct: 1.65,
      alpha_t_stat: 1.42,
      correlation: 0.912,
      r_squared_pct: 83.2,
      low_r_squared: false,
      tracking_error_pct: 5.8,
      information_ratio: -0.26,
      treynor_ratio: 0.115,
      up_capture_pct: 88.5,
      down_capture_pct: 68.0,
      capture_ratio: 1.3,
      up_periods: 24,
      down_periods: 12,
      batting_average_pct: 47.2,
      excess_return_pct: -5.5,
      note: null,
    },
    {
      symbol: 'AGG',
      label: 'US Aggregate Bond (AGG)',
      available: true,
      observations: 36,
      total_return_pct: 9.2,
      cagr_pct: 3.0,
      volatility_pct: 5.5,
      sharpe_ratio: -0.18,
      max_drawdown_pct: -6.1,
      beta: -0.04,
      alpha_ann_pct: 7.4,
      alpha_t_stat: 2.1,
      correlation: -0.02,
      r_squared_pct: 0.0,
      low_r_squared: true,
      tracking_error_pct: 13.8,
      information_ratio: 0.61,
      treynor_ratio: null,
      up_capture_pct: 140.0,
      down_capture_pct: -25.0,
      capture_ratio: null,
      up_periods: 20,
      down_periods: 16,
      batting_average_pct: 63.9,
      excess_return_pct: 29.3,
      note: null,
    },
  ],
  available_benchmarks: ['^GSPC', '^NDX', 'VT', 'VGK', 'AGG', '60/40'],
  growth_series: [
    { date: '2023-11-30', portfolio: 10000, '^GSPC': 10000, AGG: 10000 },
    { date: '2025-05-31', portfolio: 11800, '^GSPC': 12100, AGG: 10400 },
    { date: '2026-11-27', portfolio: 13850, '^GSPC': 14400, AGG: 10920 },
  ],
  underwater_series: [
    { date: '2023-11-30', drawdown_pct: 0, '^GSPC': 0, AGG: 0 },
    { date: '2024-09-30', drawdown_pct: -12.5, '^GSPC': -16.4, AGG: -3.2 },
    { date: '2026-11-27', drawdown_pct: 0, '^GSPC': 0, AGG: -1.0 },
  ],
  calendar_returns: [
    { year: 2024, is_partial: false, is_ytd: false, portfolio_pct: 14.2, benchmarks: { '^GSPC': 18.5, AGG: 2.1 } },
    { year: 2025, is_partial: false, is_ytd: false, portfolio_pct: 11.8, benchmarks: { '^GSPC': 13.2, AGG: 4.0 } },
    { year: 2026, is_partial: false, is_ytd: true, portfolio_pct: 8.6, benchmarks: { '^GSPC': 7.5, AGG: 2.9 } },
  ],
  monthly_returns: [
    { year: 2026, month: 1, return_pct: 2.1 },
    { year: 2026, month: 2, return_pct: -1.4 },
    { year: 2026, month: 3, return_pct: 3.2 },
  ],
  rolling_window_label: '12M',
  rolling_benchmark: '^GSPC',
  rolling_series: [
    { date: '2025-11-30', volatility_pct: 12.1, sharpe_ratio: 0.7, beta: 0.76, alpha_ann_pct: 1.5, r_squared_pct: 82.0 },
    { date: '2026-05-31', volatility_pct: 12.4, sharpe_ratio: 0.74, beta: 0.79, alpha_ann_pct: 1.8, r_squared_pct: 84.1 },
    { date: '2026-11-27', volatility_pct: 12.3, sharpe_ratio: 0.72, beta: 0.78, alpha_ann_pct: 1.65, r_squared_pct: 83.2 },
  ],
  correlation_matrix: {
    Portfolio: { Portfolio: 1.0, '^GSPC': 0.912, AGG: -0.02 },
    '^GSPC': { Portfolio: 0.912, '^GSPC': 1.0, AGG: -0.1 },
    AGG: { Portfolio: -0.02, '^GSPC': -0.1, AGG: 1.0 },
  },
  correlation_labels: {
    Portfolio: 'Portfolio',
    '^GSPC': 'S&P 500',
    AGG: 'US Aggregate Bond (AGG)',
  },
  xray: {
    total_investable_usd: 500000,
    total_investable_eur: 438596.49,
    holdings_count: 10,
    weighted_expense_ratio_bps: 6.4,
    mer_coverage_pct: 100.0,
    estimated_annual_fee_usd: 320,
    weighted_dividend_yield_pct: 2.15,
    yield_coverage_pct: 100.0,
    estimated_annual_dividends_usd: 10750,
    concentration: {
      herfindahl_index: 0.145,
      hhi_score: 1450,
      effective_holdings_count: 6.9,
      top_5_weight_pct: 74.2,
      top_10_weight_pct: 100.0,
      tier: 'Diversified',
    },
    holdings_risk: {
      available: true,
      benchmark_symbol: '^GSPC',
      benchmark_label: 'S&P 500',
      coverage_pct: 100.0,
      covered_holdings_count: 10,
      total_holdings_count: 10,
      observations: 36,
      lookback_start: '2023-12-01',
      lookback_end: '2026-11-27',
      volatility_pct: 11.8,
      weighted_avg_holding_vol_pct: 14.5,
      diversification_benefit_pct: 2.7,
      beta: 0.81,
      r_squared_pct: 86.4,
      correlation: 0.929,
      note: null,
    },
    currency_breakdown: [{ name: 'USD', value_usd: 450000, weight_pct: 90 }],
    geography_breakdown: [{ name: 'US', value_usd: 350000, weight_pct: 70 }],
    sector_breakdown: [{ name: 'Broad', value_usd: 380000, weight_pct: 76 }],
    asset_category_breakdown: [{ name: 'S&P 500', value_usd: 200000, weight_pct: 40 }],
    concentration_alerts: [
      {
        ticker: 'ACME',
        name: 'Acme Corp',
        value_usd: 60000,
        weight_pct: 12.0,
        limit_pct: 10.0,
        note: 'Single-stock weight (12.0%) exceeds 10.0% threshold.',
      },
    ],
    top_holdings: [
      {
        ticker: 'VOO',
        name: 'Vanguard S&P 500 ETF',
        category: 'S&P 500',
        currency: 'USD',
        quantity: 350,
        value_usd: 196000,
        weight_pct: 39.2,
        unrealized_gain_usd: 42000,
        unrealized_gain_pct: 27.3,
        expense_ratio_bps: 3,
        dividend_yield_pct: 1.3,
        geography: 'US',
        sector: 'Broad',
        trailing_beta: 1.0,
        trailing_volatility_pct: 15.1,
        trailing_r_squared_pct: 99.4,
      },
    ],
  },
  warnings: ['Mixed-cadence snapshots normalized to monthly intervals.'],
  advisory_disclaimer: 'Analytical estimates only.',
};

describe('AnalystTab 4-subview institutional analytics', () => {
  it('renders Overview KPIs (Alpha/Beta/R², Up/Down Capture, FX/Timing subtitles), drawdown overlay toggle, and accessible MetricHelpTip', () => {
    render(
      <AnalystTab
        performance={RICH_PERFORMANCE}
        currency="EUR"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText(/Stats: monthly resampled \(36p\)/)).toBeInTheDocument();
    expect(screen.getByText('Alpha / Beta / R²')).toBeInTheDocument();
    expect(screen.getByText('+1.6% / 0.78 / 83%')).toBeInTheDocument();
    expect(screen.getByText('Up / Down Capture')).toBeInTheDocument();
    expect(screen.getByText('89% / 68%')).toBeInTheDocument();
    expect(screen.getByText(/USD \+41.20% • FX -2.70%/)).toBeInTheDocument();
    expect(screen.getByText(/Timing gap vs\. CAGR: \+0.70%/)).toBeInTheDocument();
    expect(screen.getByText(/N_eff 6.9/)).toBeInTheDocument();

    // Benchmark drawdown overlay toggle updates Underwater Drawdown chart legend
    const underwaterCard = screen.getByText(/Underwater Drawdown/i).closest('.fp-card') as HTMLElement;
    const overlayCheckbox = screen.getByRole('checkbox', { name: /Overlay benchmarks/i });
    expect(overlayCheckbox).not.toBeChecked();
    expect(legendLabels(underwaterCard)).toEqual([]);
    fireEvent.click(overlayCheckbox);
    expect(overlayCheckbox).toBeChecked();
    expect(legendLabels(underwaterCard)).toEqual(['Portfolio', 'S&P 500', 'US Aggregate Bond (AGG)']);

    // MetricHelpTip click opens tooltip (aria-controls present only when open in fallback mode), Escape dismisses, and outside mousedown dismisses
    const capmHelpBtn = screen.getByRole('button', { name: /About CAPM Regression/i });
    expect(capmHelpBtn).toHaveAttribute('aria-expanded', 'false');
    expect(capmHelpBtn).not.toHaveAttribute('aria-controls');
    fireEvent.click(capmHelpBtn);
    expect(capmHelpBtn).toHaveAttribute('aria-expanded', 'true');
    expect(capmHelpBtn).toHaveAttribute('aria-controls');
    expect(screen.getByText(/treat Beta and Alpha cautiously when R² < 50%/i)).toBeInTheDocument();
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(capmHelpBtn).toHaveAttribute('aria-expanded', 'false');
    expect(capmHelpBtn).not.toHaveAttribute('aria-controls');

    fireEvent.click(capmHelpBtn);
    expect(capmHelpBtn).toHaveAttribute('aria-expanded', 'true');
    fireEvent.mouseDown(document.body);
    expect(capmHelpBtn).toHaveAttribute('aria-expanded', 'false');
  });

  it('switches across all 4 sub-views via clicks and keyboard arrows, rendering Benchmarks & Risk, Tear Sheet, and X-Ray views', () => {
    render(
      <AnalystTab
        performance={RICH_PERFORMANCE}
        currency="EUR"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
      />,
    );

    const summaryTab = screen.getByRole('tab', { name: 'Summary' });
    const benchTab = screen.getByRole('tab', { name: 'Benchmarks & Risk' });
    const tearSheetTab = screen.getByRole('tab', { name: 'Charts & Tear Sheet' });
    const xrayTab = screen.getByRole('tab', { name: 'X-Ray & Holdings' });

    // Keyboard ArrowRight moves to Benchmarks & Risk
    fireEvent.keyDown(summaryTab, { key: 'ArrowRight' });
    expect(benchTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Risk & Benchmark Comparison Table')).toBeInTheDocument();
    expect(screen.getByText('83.2%')).toBeInTheDocument();
    expect(screen.getByText('Low fit')).toBeInTheDocument();
    expect(screen.getByText('t=+1.4 (36p)')).toBeInTheDocument();
    expect(screen.getByText('Standalone Risk & Drawdown Pain')).toBeInTheDocument();
    expect(screen.getByText('0.91')).toBeInTheDocument(); // Calmar
    expect(screen.getByText('-4.15% / -4.85%')).toBeInTheDocument(); // VaR / CVaR
    expect(screen.getByText('FX Return Attribution (EUR)')).toBeInTheDocument();

    // Click Charts & Tear Sheet
    fireEvent.click(tearSheetTab);
    expect(tearSheetTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText(/Risk vs\. Return/)).toBeInTheDocument();
    expect(screen.getByText(/Rolling Analytics \(12M\)/)).toBeInTheDocument();
    expect(screen.getByText(/Measured vs\. S&P 500/)).toBeInTheDocument();
    const rollingGroup = screen.getByRole('group', { name: 'Rolling Metric Selector' });
    fireEvent.click(within(rollingGroup).getByRole('button', { name: 'Sharpe' }));
    expect(within(rollingGroup).getByRole('button', { name: 'Sharpe' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByText(/Measured vs\. S&P 500/)).not.toBeInTheDocument();
    expect(screen.getByText('Calendar-Year Returns (%)')).toBeInTheDocument();
    expect(screen.getByText('Monthly Returns Heatmap (%)')).toBeInTheDocument();
    expect(screen.getByText('Pairwise Correlation Matrix')).toBeInTheDocument();

    // Keyboard End moves to X-Ray & Holdings
    fireEvent.keyDown(tearSheetTab, { key: 'End' });
    expect(xrayTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Concentration & Diversification')).toBeInTheDocument();
    expect(screen.getByText('Diversified')).toBeInTheDocument();
    expect(screen.getByText('Current-Mix Holdings Risk')).toBeInTheDocument();
    expect(screen.getByText('100% covered')).toBeInTheDocument();
    expect(screen.getByText(/−2\.70% vol reduction/)).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: 'Vanguard S&P 500 ETF' })).toBeInTheDocument();
    expect(screen.getByRole('cell', { name: '15.10%' })).toBeInTheDocument();
  });

  it('handles Primary Benchmark switch, Risk-Free Rate validation/rounding parity, and Custom Blend Builder apply/clear', async () => {
    const onChangeFilters = vi.fn(async () => {});
    render(
      <AnalystTab
        performance={RICH_PERFORMANCE}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={makeBridge()}
        onChangeFilters={onChangeFilters}
      />,
    );

    // 1. Primary benchmark selector
    const primarySelect = screen.getByLabelText('Primary:');
    fireEvent.change(primarySelect, { target: { value: 'AGG' } });
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { primary_benchmark: 'AGG' });
    });

    // 2. Risk-Free Rate: unchanged blur does NOT fire redundant request; invalid value shows inline error; valid submits
    onChangeFilters.mockClear();
    const rfInput = screen.getByLabelText('Risk-Free (%):');
    fireEvent.blur(rfInput);
    expect(onChangeFilters).not.toHaveBeenCalled();

    fireEvent.change(rfInput, { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    expect(screen.getByRole('alert')).toHaveTextContent(/between -50% and 100%/i);
    expect(onChangeFilters).not.toHaveBeenCalled();

    fireEvent.change(rfInput, { target: { value: '3.25' } });
    fireEvent.click(screen.getByRole('button', { name: 'Apply' }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 });
    });

    // 3. Custom Benchmark Blend Builder: preset + apply normalizes cleanly
    onChangeFilters.mockClear();
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    expect(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '80/20 US (S&P/AGG)' }));
    fireEvent.click(screen.getByRole('button', { name: 'Apply Blend' }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], {
        custom_benchmark: { '^GSPC': 0.8, AGG: 0.2 },
      });
    });
  });

  it('shows graceful fallback states for <20 periods VaR, empty rolling series, and <50% holdings risk coverage', () => {
    const sparsePerf: PortfolioPerformance = {
      ...RICH_PERFORMANCE,
      metrics: {
        ...RICH_PERFORMANCE.metrics,
        return_distribution: {
          ...RICH_PERFORMANCE.metrics.return_distribution!,
          observations: 8,
          var_95_pct: null,
          cvar_95_pct: null,
          var_eligible: false,
        },
      },
      monthly_returns: [],
      rolling_series: [],
      xray: {
        ...RICH_PERFORMANCE.xray,
        holdings_risk: {
          ...RICH_PERFORMANCE.xray.holdings_risk!,
          available: false,
          coverage_pct: 20.0,
          note: 'Cached security price history covers fewer than 50% of investable holdings.',
        },
      },
    };

    render(
      <AnalystTab
        performance={sparsePerf}
        currency="USD"
        timeframe="1Y"
        selectedBenchmarks={['^GSPC']}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('tab', { name: 'Benchmarks & Risk' }));
    expect(screen.getByText(/Requires ≥ 20 periods \(have 8\)/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'Charts & Tear Sheet' }));
    expect(screen.getByText(/Rolling charts require a longer timeframe/i)).toBeInTheDocument();
    expect(screen.getByText(/Monthly heatmap cells appear automatically/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    expect(screen.getByText('20% covered')).toBeInTheDocument();
    expect(screen.getByText(/covers fewer than 50% of investable holdings/i)).toBeInTheDocument();
  });

  it('validates CustomBenchmarkBuilder bounds, duplicate/zero errors, auto-normalization, Clear Blend fallback, and failure preservation', async () => {
    let shouldReject = false;
    const onChangeFilters = vi.fn(async () => {
      if (shouldReject) throw new Error('Backend rejected custom blend');
    });
    const { rerender } = render(
      <AnalystTab
        performance={{
          ...RICH_PERFORMANCE,
          primary_benchmark: 'CUSTOM',
          benchmarks: [
            ...RICH_PERFORMANCE.benchmarks,
            {
              ...RICH_PERFORMANCE.benchmarks[0],
              symbol: 'CUSTOM',
              label: 'Custom Blend',
            },
          ],
        }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="CUSTOM"
        customBenchmark={{ VT: 0.7, AGG: 0.3 }}
        bridge={makeBridge()}
        onChangeFilters={onChangeFilters}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Custom Blend \(Active\)/i }));
    const form = screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' });

    // Bounds: starts at 2 rows (no Remove buttons), Add Component up to 5 (button hides at 5), then remove down to 2
    expect(within(form).queryByRole('button', { name: /^Remove / })).not.toBeInTheDocument();
    fireEvent.click(within(form).getByRole('button', { name: /Add Component/i }));
    fireEvent.click(within(form).getByRole('button', { name: /Add Component/i }));
    fireEvent.click(within(form).getByRole('button', { name: /Add Component/i }));
    expect(within(form).queryByRole('button', { name: /Add Component/i })).not.toBeInTheDocument();
    const removeBtns = within(form).getAllByRole('button', { name: /^Remove / });
    expect(removeBtns).toHaveLength(5);
    fireEvent.click(removeBtns[4]);
    fireEvent.click(within(form).getAllByRole('button', { name: /^Remove / })[3]);
    fireEvent.click(within(form).getAllByRole('button', { name: /^Remove / })[2]);
    expect(within(form).queryByRole('button', { name: /^Remove / })).not.toBeInTheDocument();

    // Duplicate component error
    const sym1 = within(form).getByLabelText('Component 1 symbol') as HTMLSelectElement;
    const sym2 = within(form).getByLabelText('Component 2 symbol') as HTMLSelectElement;
    fireEvent.change(sym2, { target: { value: sym1.value } });
    fireEvent.submit(form);
    expect(within(form).getByRole('alert')).toHaveTextContent(/Duplicate component/i);
    expect(onChangeFilters).not.toHaveBeenCalled();

    // Zero / blank weight error
    fireEvent.change(sym2, { target: { value: 'AGG' } });
    const wt1 = within(form).getByLabelText('Component 1 weight percent');
    const wt2 = within(form).getByLabelText('Component 2 weight percent');
    fireEvent.change(wt1, { target: { value: '0' } });
    fireEvent.submit(form);
    expect(within(form).getByRole('alert')).toHaveTextContent(/must be a positive number/i);
    fireEvent.change(wt1, { target: { value: '' } });
    fireEvent.submit(form);
    expect(within(form).getByRole('alert')).toHaveTextContent(/must be a positive number/i);

    // Extreme tiny positive weight that would round to 0 normalized share is rejected inline
    fireEvent.change(wt1, { target: { value: '0.00001' } });
    fireEvent.change(wt2, { target: { value: '100' } });
    fireEvent.submit(form);
    expect(within(form).getByRole('alert')).toHaveTextContent(/too small relative to the blend total/i);
    expect(onChangeFilters).not.toHaveBeenCalled();

    // Non-100 weights (>100 and fractional <1) use noValidate + no max=100 cap and normalize cleanly
    expect(form).toHaveAttribute('novalidate');
    fireEvent.change(wt1, { target: { value: '120' } });
    fireEvent.change(wt2, { target: { value: '80' } });
    expect(within(form).getByText(/Sum: 200\.0% \(auto-normalized to 100%\)/)).toBeInTheDocument();
    fireEvent.change(wt1, { target: { value: '0.5' } });
    fireEvent.change(wt2, { target: { value: '99.5' } });
    expect(within(form).getByText(/Sum: 100\.0%/)).toBeInTheDocument();
    fireEvent.change(wt1, { target: { value: '60' } });
    fireEvent.change(wt2, { target: { value: '60' } });
    expect(within(form).getByText(/Sum: 120\.0% \(auto-normalized to 100%\)/)).toBeInTheDocument();

    // When onChangeFilters rejects, builder stays open and error banner renders
    shouldReject = true;
    fireEvent.submit(form);
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Backend rejected custom blend/i);
    });
    expect(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).toBeInTheDocument();

    // Succeeding apply normalizes and closes builder
    shouldReject = false;
    onChangeFilters.mockClear();
    fireEvent.submit(form);
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], {
        custom_benchmark: { VT: 0.5, AGG: 0.5 },
      });
    });
    await waitFor(() => {
      expect(screen.queryByRole('form', { name: 'Custom Benchmark Blend Builder' })).not.toBeInTheDocument();
    });

    // Clear Blend when primaryBenchmark='CUSTOM' resets custom_benchmark=null and falls back primary_benchmark='^GSPC'
    onChangeFilters.mockClear();
    rerender(
      <AnalystTab
        performance={{
          ...RICH_PERFORMANCE,
          primary_benchmark: 'CUSTOM',
          benchmarks: [
            ...RICH_PERFORMANCE.benchmarks,
            { ...RICH_PERFORMANCE.benchmarks[0], symbol: 'CUSTOM', label: 'Custom Blend' },
          ],
        }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="CUSTOM"
        customBenchmark={{ VT: 0.5, AGG: 0.5 }}
        bridge={makeBridge()}
        onChangeFilters={onChangeFilters}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend \(Active\)/i }));
    fireEvent.click(screen.getByRole('button', { name: 'Clear Blend' }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], {
        custom_benchmark: null,
        primary_benchmark: '^GSPC',
      });
    });
    await waitFor(() => {
      expect(screen.queryByRole('form', { name: 'Custom Benchmark Blend Builder' })).not.toBeInTheDocument();
    });
  });

  it('enforces Risk-Free 2-decimal parity, tolerance/bounds, benchmark toggle fallbacks, and synchronous Discuss double-click lock', async () => {
    let resolveFilter: (() => void) | null = null;
    const onChangeFilters = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveFilter = resolve;
        }),
    );
    let resolveMsg: (() => void) | null = null;
    const bridge = makeBridge({
      updateModelContext: vi.fn(async () => {}),
      sendMessage: vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveMsg = resolve;
          }),
      ),
    });

    const { rerender } = render(
      <AnalystTab
        performance={{ ...RICH_PERFORMANCE, risk_free_rate_pct: 3.25 }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.0325}
        primaryBenchmark="^GSPC"
        bridge={bridge}
        onChangeFilters={onChangeFilters}
      />,
    );

    // 2-decimal precision preserved in input AND period caption; blur without edit does NOT refetch
    const rfInput = screen.getByLabelText('Risk-Free (%):') as HTMLInputElement;
    expect(rfInput.value).toBe('3.25');
    expect(screen.getByText(/Risk-free 3\.25%/)).toBeInTheDocument();
    fireEvent.blur(rfInput);
    expect(onChangeFilters).not.toHaveBeenCalled();

    // Tolerance no-op (3.254 -> normalized 3.25) and out-of-range rejection (-51 / 101)
    fireEvent.change(rfInput, { target: { value: '3.254' } });
    fireEvent.blur(rfInput);
    expect(onChangeFilters).not.toHaveBeenCalled();
    expect(rfInput.value).toBe('3.25');

    fireEvent.change(rfInput, { target: { value: '-51' } });
    fireEvent.blur(rfInput);
    expect(screen.getByRole('alert')).toHaveTextContent(/between -50% and 100%/i);
    fireEvent.change(rfInput, { target: { value: '101' } });
    fireEvent.blur(rfInput);
    expect(screen.getByRole('alert')).toHaveTextContent(/between -50% and 100%/i);
    expect(onChangeFilters).not.toHaveBeenCalled();

    // Blur with valid change commits and in-flight re-entrancy blocks a second concurrent request
    fireEvent.change(rfInput, { target: { value: '4.5' } });
    act(() => {
      fireEvent.blur(rfInput);
      fireEvent.click(screen.getByRole('button', { name: '1Y' }));
    });
    expect(onChangeFilters).toHaveBeenCalledTimes(1);
    expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.045 });
    await act(async () => {
      resolveFilter?.();
    });

    // Deselecting active primary benchmark falls back to remaining benchmark; sole remaining benchmark is a no-op
    const instantChange = vi.fn(async () => {});
    rerender(
      <AnalystTab
        performance={{ ...RICH_PERFORMANCE, currency: 'EUR' }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={bridge}
        onChangeFilters={instantChange}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'S&P 500' }));
    await waitFor(() => {
      expect(instantChange).toHaveBeenCalledWith('3Y', ['AGG'], { primary_benchmark: 'AGG' });
    });

    instantChange.mockClear();
    rerender(
      <AnalystTab
        performance={{ ...RICH_PERFORMANCE, currency: 'EUR' }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="AGG"
        bridge={bridge}
        onChangeFilters={instantChange}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'US Bonds' }));
    expect(instantChange).not.toHaveBeenCalled();

    // Synchronous double-click on Discuss Analysis in Chat fires once, sets aria-busy, and uses performance.currency (EUR)
    const discussBtn = screen.getByRole('button', { name: /Discuss Analysis in Chat/i });
    act(() => {
      fireEvent.click(discussBtn);
      fireEvent.click(discussBtn);
    });
    expect(discussBtn).toHaveAttribute('aria-busy', 'true');
    expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
    expect(bridge.updateModelContext).toHaveBeenCalledWith(expect.stringContaining('Portfolio Analyst (3Y, EUR,'));
    await waitFor(() => {
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
    await act(async () => {
      resolveMsg?.();
    });
    await waitFor(() => {
      expect(discussBtn).toHaveAttribute('aria-busy', 'false');
    });
  });

  it('aborts handleDiscuss sendMessage if AnalystTab unmounts while updateModelContext is pending', async () => {
    let resolveCtx: (() => void) | null = null;
    const bridge = makeBridge({
      updateModelContext: vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveCtx = resolve;
          }),
      ),
      sendMessage: vi.fn(async () => {}),
    });

    const { unmount } = render(
      <AnalystTab
        performance={RICH_PERFORMANCE}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Analysis in Chat/i }));
    expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
    unmount();
    await act(async () => {
      resolveCtx?.();
    });
    expect(bridge.sendMessage).not.toHaveBeenCalled();
  });

  it('renders conditional branches for negative down capture, partial capture, !hasBenchmarkRolling, is_partial, null CAGR, and zero div benefit', () => {
    const edgePerf: PortfolioPerformance = {
      ...RICH_PERFORMANCE,
      primary_benchmark: 'AGG',
      metrics: {
        ...RICH_PERFORMANCE.metrics,
        cagr_pct: null,
      },
      benchmarks: [
        {
          ...RICH_PERFORMANCE.benchmarks[1], // AGG: down_capture_pct = -25.0, low_r_squared = true
          up_capture_pct: null,
          down_capture_pct: -25.0,
        },
        {
          ...RICH_PERFORMANCE.benchmarks[0],
          up_capture_pct: null,
          down_capture_pct: 73.0,
        },
      ],
      calendar_returns: [
        { year: 2025, is_partial: true, is_ytd: false, portfolio_pct: 5.0, benchmarks: { AGG: 2.0 } },
      ],
      rolling_series: [
        { date: '2026-01-31', volatility_pct: 10.0, sharpe_ratio: 0.6, beta: null, alpha_ann_pct: null, r_squared_pct: null },
        { date: '2026-02-28', volatility_pct: 10.5, sharpe_ratio: 0.65, beta: null, alpha_ann_pct: null, r_squared_pct: null },
      ],
      xray: {
        ...RICH_PERFORMANCE.xray,
        holdings_risk: {
          ...RICH_PERFORMANCE.xray.holdings_risk!,
          diversification_benefit_pct: 0,
        },
      },
    };

    render(
      <AnalystTab
        performance={edgePerf}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['AGG', '^GSPC']}
        primaryBenchmark="AGG"
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
      />,
    );

    // Summary: negative down capture label + Low fit badge
    expect(screen.getByText('Low fit')).toBeInTheDocument();
    expect(screen.getByText(/Gained in down periods/)).toBeInTheDocument();

    // Benchmarks & Risk: partial capture (null up, 73% down) renders '— / 73%'
    fireEvent.click(screen.getByRole('tab', { name: 'Benchmarks & Risk' }));
    expect(screen.getByText('— / 73%')).toBeInTheDocument();

    // Charts & Tear Sheet: null CAGR switches scatter title; !hasBenchmarkRolling disables Beta/Alpha/R² & falls back to Sharpe; is_partial renders (partial)
    fireEvent.click(screen.getByRole('tab', { name: 'Charts & Tear Sheet' }));
    expect(screen.getByText(/Total Return vs\. Volatility/)).toBeInTheDocument();
    const rollingGroup = screen.getByRole('group', { name: 'Rolling Metric Selector' });
    expect(within(rollingGroup).getByRole('button', { name: 'Beta' })).toBeDisabled();
    expect(within(rollingGroup).getByRole('button', { name: 'Alpha (%)' })).toBeDisabled();
    expect(within(rollingGroup).getByRole('button', { name: 'R² (%)' })).toBeDisabled();
    expect(within(rollingGroup).getByRole('button', { name: 'Sharpe' })).toHaveAttribute('aria-pressed', 'true');
    expect(within(screen.getByRole('row', { name: /2025/ })).getByText('(partial)')).toBeInTheDocument();

    // X-Ray & Holdings: zero diversification benefit renders without leading minus sign
    fireEvent.click(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    expect(screen.getByText('0.00% vol reduction')).toBeInTheDocument();
    expect(screen.queryByText(/−0\.00% vol reduction/)).not.toBeInTheDocument();
  });
});

describe('MetricHelpTip native Popover API paths', () => {
  const proto = HTMLElement.prototype as unknown as Record<string, unknown>;
  const origShow = proto.showPopover;
  const origHide = proto.hidePopover;
  const origPopoverDesc = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'popover');

  afterEach(() => {
    if (origShow === undefined) {
      Reflect.deleteProperty(HTMLElement.prototype, 'showPopover');
    } else {
      proto.showPopover = origShow;
    }
    if (origHide === undefined) {
      Reflect.deleteProperty(HTMLElement.prototype, 'hidePopover');
    } else {
      proto.hidePopover = origHide;
    }
    if (origPopoverDesc) {
      Object.defineProperty(HTMLElement.prototype, 'popover', origPopoverDesc);
    } else {
      Reflect.deleteProperty(HTMLElement.prototype, 'popover');
    }
  });

  it('wires declarative popoverTarget="toggle" with popover="hint" when supported and syncs aria-expanded/aria-describedby via toggle events', () => {
    proto.showPopover = vi.fn();
    proto.hidePopover = vi.fn();
    Object.defineProperty(HTMLElement.prototype, 'popover', {
      configurable: true,
      get() {
        return this.getAttribute('popover') ?? '';
      },
      set(val: string) {
        this.setAttribute('popover', val);
      },
    });

    render(<MetricHelpTip metricKey="max_drawdown" />);
    const btn = screen.getByRole('button', { name: /About Max Drawdown/i });
    const tip = screen.getByRole('tooltip', { hidden: true });
    expect(tip).toHaveAttribute('popover', 'hint');
    expect(btn).toHaveAttribute('popovertarget', tip.id);
    expect(btn).toHaveAttribute('popovertargetaction', 'toggle');
    expect(btn).toHaveAttribute('aria-controls', tip.id);
    expect(btn).toHaveAttribute('aria-expanded', 'false');
    expect(btn).not.toHaveAttribute('aria-describedby');

    act(() => {
      const openEvt = new Event('toggle') as Event & { newState?: string };
      openEvt.newState = 'open';
      tip.dispatchEvent(openEvt);
    });
    expect(btn).toHaveAttribute('aria-expanded', 'true');
    expect(btn).toHaveAttribute('aria-describedby', tip.id);

    act(() => {
      const closeEvt = new Event('toggle') as Event & { newState?: string };
      closeEvt.newState = 'closed';
      tip.dispatchEvent(closeEvt);
    });
    expect(btn).toHaveAttribute('aria-expanded', 'false');
    expect(btn).not.toHaveAttribute('aria-describedby');
  });

  it('falls back to popover="auto" when hint is unsupported while keeping declarative popoverTarget wiring', () => {
    proto.showPopover = vi.fn();
    proto.hidePopover = vi.fn();
    Object.defineProperty(HTMLElement.prototype, 'popover', {
      configurable: true,
      get() {
        return this.getAttribute('popover') === 'auto' ? 'auto' : '';
      },
      set(val: string) {
        if (val === 'auto') this.setAttribute('popover', 'auto');
      },
    });

    render(<MetricHelpTip metricKey="mer_yield" />);
    const btn = screen.getByRole('button', { name: /About Weighted Expense Ratio/i });
    const tip = screen.getByRole('tooltip', { hidden: true });
    expect(tip).toHaveAttribute('popover', 'auto');
    expect(btn).toHaveAttribute('popovertarget', tip.id);
    expect(btn).toHaveAttribute('popovertargetaction', 'toggle');
  });
});

describe('pending Risk-Free edit combined with another filter click', () => {
  const setup = (onChangeFilters = vi.fn(async (): Promise<boolean | void> => true)) => {
    const utils = render(
      <AnalystTab
        performance={RICH_PERFORMANCE}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={makeBridge()}
        onChangeFilters={onChangeFilters}
      />,
    );
    const rfInput = screen.getByLabelText('Risk-Free (%):') as HTMLInputElement;
    /** Real browsers fire pointerdown, then blur, then pointerup, then click; Safari leaves `relatedTarget` null for buttons. */
    const pressAfterEditing = (target: HTMLElement) => {
      fireEvent.pointerDown(target);
      fireEvent.blur(rfInput, { relatedTarget: null });
      expect(target).not.toBeDisabled();
      fireEvent.pointerUp(window);
      fireEvent.click(target);
    };
    return { ...utils, onChangeFilters, rfInput, pressAfterEditing };
  };

  it('sends one request carrying both the timeframe and the edited rate', async () => {
    const { onChangeFilters, rfInput, pressAfterEditing } = setup();
    fireEvent.change(rfInput, { target: { value: '3.25' } });
    pressAfterEditing(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => expect(onChangeFilters).toHaveBeenCalledTimes(1));
    expect(onChangeFilters).toHaveBeenCalledWith('5Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 });

    // The rate was applied, so the next filter change does not send it again
    await waitFor(() => expect(screen.getByRole('button', { name: '1Y' })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: '1Y' }));
    await waitFor(() => expect(onChangeFilters).toHaveBeenCalledTimes(2));
    expect(onChangeFilters).toHaveBeenLastCalledWith('1Y', ['^GSPC', 'AGG'], undefined);
  });

  it('merges the edited rate with benchmark toggles and opens the blend builder on the first click', async () => {
    const { onChangeFilters, rfInput, pressAfterEditing } = setup();
    fireEvent.change(rfInput, { target: { value: '3.25' } });
    pressAfterEditing(screen.getByRole('button', { name: /Custom Blend/i }));
    expect(screen.getByRole('form', { name: 'Custom Benchmark Blend Builder' })).toBeInTheDocument();
    expect(onChangeFilters).not.toHaveBeenCalled();
    expect(rfInput.value).toBe('3.25');

    fireEvent.click(screen.getByRole('button', { name: 'Nasdaq-100' }));
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG', '^NDX'], {
        primary_benchmark: '^GSPC',
        risk_free_rate: 0.0325,
      }),
    );
  });

  it('keeps the filter click but not the rate when the edited rate is invalid', async () => {
    const { onChangeFilters, rfInput, pressAfterEditing } = setup();
    fireEvent.change(rfInput, { target: { value: '101' } });
    pressAfterEditing(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => expect(onChangeFilters).toHaveBeenCalledWith('5Y', ['^GSPC', 'AGG'], undefined));
    expect(screen.getByRole('alert')).toHaveTextContent(/between -50% and 100%/i);
  });

  it('re-sends the rate with the next change after a failed request and snaps back when reverted within tolerance', async () => {
    const failing = vi.fn(async (): Promise<boolean | void> => true);
    failing.mockRejectedValueOnce(new Error('offline'));
    const { onChangeFilters, rfInput, pressAfterEditing } = setup(failing);
    fireEvent.change(rfInput, { target: { value: '3.25' } });
    pressAfterEditing(screen.getByRole('button', { name: '5Y' }));
    await screen.findByText('offline');

    // Re-sent on next click
    fireEvent.click(screen.getByRole('button', { name: '1Y' }));
    await waitFor(() => expect(onChangeFilters).toHaveBeenCalledTimes(2));
    expect(onChangeFilters).toHaveBeenLastCalledWith('1Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 });

    // Edit to 4.000 (within tolerance of 4.0) and click 5Y -> snaps input to 4.0 and clears dirty state
    await waitFor(() => expect(screen.getByRole('button', { name: '5Y' })).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '4.000' } });
    pressAfterEditing(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledTimes(3);
      expect(rfInput.value).toBe('4.0');
    });
  });

  it('still commits on blur when focus leaves for something that is not a filter control', async () => {
    const { onChangeFilters, rfInput } = setup();
    // A press on the input itself must not count as a press on another control
    fireEvent.pointerDown(rfInput);
    fireEvent.change(rfInput, { target: { value: '3.25' } });
    fireEvent.pointerDown(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    fireEvent.blur(rfInput, { relatedTarget: null });
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 }),
    );
  });

  it('flushes pending RF edit on cancelled drag, pointercancel, Primary select blur, and Blend Close/toggle-off without premature select flush', async () => {
    const { onChangeFilters, rfInput, pressAfterEditing } = setup();

    // 1. Cancelled drag off 5Y button onto non-action sibling (.fp-form-row common-ancestor click) still flushes
    fireEvent.change(rfInput, { target: { value: '3.5' } });
    fireEvent.pointerDown(screen.getByRole('button', { name: '5Y' }));
    fireEvent.blur(rfInput, { relatedTarget: null });
    fireEvent.pointerUp(window);
    fireEvent.click(screen.getByText('Window:'));
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.035 }),
    );

    // 2. pointercancel also flushes cleanly
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '3.6' } });
    fireEvent.pointerDown(screen.getByRole('button', { name: '5Y' }));
    fireEvent.blur(rfInput, { relatedTarget: null });
    fireEvent.pointerCancel(window);
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.036 }),
    );

    // 3. Primary <select> opened (pointerdown -> focus select -> blur rf -> pointerup) MUST NOT prematurely flush!
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '3.75' } });
    const primarySel = screen.getByLabelText('Primary:') as HTMLSelectElement;
    fireEvent.pointerDown(primarySel);
    primarySel.focus();
    fireEvent.blur(rfInput, { relatedTarget: primarySel });
    fireEvent.pointerUp(window);
    await new Promise((r) => setTimeout(r, 45));
    expect(onChangeFilters).toHaveBeenCalledTimes(2);
    expect(primarySel).not.toBeDisabled();
    // Blurring Primary <select> without changing flushes the pending edit
    fireEvent.blur(primarySel, { relatedTarget: null });
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0375 }),
    );

    // 4. Primary <select> blur onto 5Y button defers so 5Y click merges both in 1 request
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '3.85' } });
    primarySel.focus();
    fireEvent.blur(rfInput, { relatedTarget: primarySel });
    const fiveYrBtn = screen.getByRole('button', { name: '5Y' });
    fireEvent.pointerDown(fiveYrBtn);
    fireEvent.blur(primarySel, { relatedTarget: null });
    expect(fiveYrBtn).not.toBeDisabled();
    fireEvent.pointerUp(window);
    fireEvent.click(fiveYrBtn);
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('5Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0385 }),
    );

    // 5. Custom Blend… opened then closed via Close button -> flushes
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '4.25' } });
    pressAfterEditing(screen.getByRole('button', { name: /Custom Blend/i }));
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0425 }),
    );

    // 6. Custom Blend… opened, RF edited while open, then toggled closed via Custom Blend… button -> flushes
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    fireEvent.change(rfInput, { target: { value: '4.35' } });
    pressAfterEditing(screen.getByRole('button', { name: /Custom Blend/i }));
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0435 }),
    );

    // 7. Editing RF while Custom Blend is open then clicking Apply Blend merges both in 1 request
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    fireEvent.change(rfInput, { target: { value: '4.45' } });
    const applyBlendBtn = screen.getByRole('button', { name: 'Apply Blend' });
    pressAfterEditing(applyBlendBtn);
    await waitFor(() =>
      expect(onChangeFilters).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], {
        custom_benchmark: { VT: 0.7, AGG: 0.3 },
        risk_free_rate: 0.0445,
      }),
    );
  });

  it('handles Safari non-focus-stealing clicks, keyboard Tab away from Apply, superseded requests, and Retry error clearing', async () => {
    const onChange = vi.fn(async (): Promise<boolean | void> => false);
    const { rerender, rfInput } = setup(onChange);

    // 1. Superseded request (returns false) keeps rfDirtyRef true for the next click
    fireEvent.change(rfInput, { target: { value: '3.25' } });
    fireEvent.click(screen.getByRole('button', { name: '5Y' }));
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(1));
    expect(onChange).toHaveBeenLastCalledWith('5Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 });

    onChange.mockResolvedValueOnce(true);
    await waitFor(() => expect(screen.getByRole('button', { name: '1Y' })).not.toBeDisabled());
    fireEvent.click(screen.getByRole('button', { name: '1Y' }));
    await waitFor(() => expect(onChange).toHaveBeenCalledTimes(2));
    expect(onChange).toHaveBeenLastCalledWith('1Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0325 });

    // 2. Safari non-focus-stealing pointerdown + pointerup (NO click, NO blur) still clears filterPressRef via pointerup
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.pointerDown(screen.getByRole('button', { name: '5Y' }));
    fireEvent.pointerUp(window);
    await new Promise((r) => setTimeout(r, 45));
    fireEvent.change(rfInput, { target: { value: '2.5' } });
    fireEvent.blur(rfInput, { relatedTarget: null });
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.025 }),
    );

    // 2b. Non-primary mouse button (right-click) on 5Y does NOT absorb blur -> blur commits immediately
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '2.6' } });
    fireEvent.pointerDown(screen.getByRole('button', { name: '5Y' }), { pointerType: 'mouse', button: 2 });
    fireEvent.blur(rfInput, { relatedTarget: null });
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.026 }),
    );

    // 2c. Clicking Preset inside open Custom Blend panel does NOT commit RF mid-build; blurring out to a tab flushes it
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '2.65' } });
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    const presetBtn = screen.getByRole('button', { name: /80\/20 US/i });
    fireEvent.pointerDown(presetBtn);
    fireEvent.blur(rfInput, { relatedTarget: presetBtn });
    fireEvent.pointerUp(window);
    fireEvent.click(presetBtn);
    await new Promise((r) => setTimeout(r, 45));
    expect(onChange).toHaveBeenCalledTimes(4);
    fireEvent.blur(presetBtn, { relatedTarget: screen.getByRole('tab', { name: 'Summary' }) });
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0265 }),
    );

    // 3. Keyboard Tab from rfInput to Apply defers commit, and tabbing onward outside filter bar flushes it!
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    const applyBtn = screen.getByRole('button', { name: 'Apply' });
    fireEvent.change(rfInput, { target: { value: '2.75' } });
    fireEvent.blur(rfInput, { relatedTarget: applyBtn });
    expect(applyBtn).not.toBeDisabled();
    fireEvent.blur(applyBtn, { relatedTarget: screen.getByRole('tab', { name: 'X-Ray & Holdings' }) });
    await waitFor(() =>
      expect(onChange).toHaveBeenCalledWith('3Y', ['^GSPC', 'AGG'], { risk_free_rate: 0.0275 }),
    );

    // 4. actionError clears when performance prop refreshes (e.g. App Retry)
    await waitFor(() => expect(rfInput).not.toBeDisabled());
    fireEvent.change(rfInput, { target: { value: '2.85' } });
    onChange.mockRejectedValueOnce(new Error('transient fail'));
    fireEvent.click(applyBtn);
    await screen.findByText('transient fail');
    rerender(
      <AnalystTab
        performance={{ ...RICH_PERFORMANCE }}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC', 'AGG']}
        riskFreeRate={0.04}
        primaryBenchmark="^GSPC"
        bridge={makeBridge()}
        onChangeFilters={onChange}
      />,
    );
    expect(screen.queryByText('transient fail')).not.toBeInTheDocument();
  });

  it('renders per-row benchmark notes, partial/YTD heatmap Annual markers, overflow-safe blend sum, and Rebuild History guidance', () => {
    const perfWithNote: PortfolioPerformance = {
      ...RICH_PERFORMANCE,
      benchmarks: [
        {
          ...RICH_PERFORMANCE.benchmarks[0],
          note: 'Compared on month-end returns because benchmark bars are monthly.',
        },
        ...RICH_PERFORMANCE.benchmarks.slice(1),
      ],
      calendar_returns: [
        { year: 2024, portfolio_pct: 12.4, benchmarks: { '^GSPC': 11.0 }, is_partial: true, is_ytd: false },
        { year: 2025, portfolio_pct: 5.2, benchmarks: { '^GSPC': 4.8 }, is_partial: false, is_ytd: true },
      ],
      monthly_returns: [
        { year: 2024, month: 6, return_pct: 2.1 },
        { year: 2025, month: 1, return_pct: 5.2 },
      ],
      xray: { ...RICH_PERFORMANCE.xray, holdings_risk: undefined },
    };
    render(
      <AnalystTab
        performance={perfWithNote}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={['^GSPC']}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => true)}
      />,
    );

    // Custom blend overflow guard
    fireEvent.click(screen.getByRole('button', { name: /Custom Blend/i }));
    const wt1 = screen.getByLabelText('Component 1 weight percent');
    const wt2 = screen.getByLabelText('Component 2 weight percent');
    fireEvent.change(wt1, { target: { value: '1e308' } });
    fireEvent.change(wt2, { target: { value: '1e308' } });
    expect(screen.getByText(/Sum: overflow/)).toBeInTheDocument();
    expect(screen.queryByText(/Infinity%/)).not.toBeInTheDocument();

    // Per-row benchmark note in Benchmarks & Risk
    fireEvent.click(screen.getByRole('tab', { name: 'Benchmarks & Risk' }));
    expect(
      screen.getByText('Compared on month-end returns because benchmark bars are monthly.'),
    ).toBeInTheDocument();

    // Charts & Tear Sheet: updated partial legend & Annual partial (*) / YTD markers in heatmap
    fireEvent.click(screen.getByRole('tab', { name: 'Charts & Tear Sheet' }));
    expect(screen.getByText(/partial year \(incomplete start\/end coverage\)/i)).toBeInTheDocument();
    const heatmapTable = screen
      .getByRole('heading', { name: 'Monthly Returns Heatmap (%)' })
      .closest('.fp-card')!
      .querySelector('table')!;
    const row2024 = within(heatmapTable).getByRole('row', { name: /^2024/ });
    const row2025 = within(heatmapTable).getByRole('row', { name: /^2025/ });
    expect(within(row2024).getByText(/\(partial year\)/)).toBeInTheDocument();
    expect(within(row2025).getByText('YTD')).toBeInTheDocument();

    // X-Ray & Holdings: Rebuild History guidance without GLOBAL
    fireEvent.click(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    expect(screen.getByText(/Run Rebuild History/)).not.toHaveTextContent(/GLOBAL/);
  });

  it('renders available holdings_risk.note in X-Ray & disables extra benchmark toggles at MAX_ANALYST_BENCHMARKS (12)', () => {
    const perfWithHrNote: PortfolioPerformance = {
      ...RICH_PERFORMANCE,
      xray: {
        ...RICH_PERFORMANCE.xray,
        holdings_risk: {
          ...RICH_PERFORMANCE.xray.holdings_risk!,
          available: true,
          note: 'Benchmark regression uses 9 of 10 months (through 2026-10) due to shorter settled benchmark history.',
        },
      },
    };
    const twelveSelected = ['^GSPC', 'S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8', 'S9', 'S10', 'S11'];
    render(
      <AnalystTab
        performance={perfWithHrNote}
        currency="USD"
        timeframe="3Y"
        selectedBenchmarks={twelveSelected}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => true)}
      />,
    );
    expect(screen.getByRole('button', { name: 'S&P 500' })).not.toBeDisabled();
    expect(screen.getByRole('button', { name: 'Nasdaq-100' })).toBeDisabled();

    fireEvent.click(screen.getByRole('tab', { name: 'X-Ray & Holdings' }));
    expect(
      screen.getByText(/Benchmark regression uses 9 of 10 months/),
    ).toBeInTheDocument();
  });
});
