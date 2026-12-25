import React, { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, MessageSquare, SlidersHorizontal, TrendingUp } from 'lucide-react';
import {
  AnalystSubViewId,
  CurrencyCode,
  HostBridge,
  PortfolioPerformance,
  TimeframeId,
  formatMoney,
} from '../types';
import { errMsg, formatFxPairLabel, resolveFxRates } from '../lib/format';
import { useChatHandoff } from '../hooks/useChatHandoff';
import { LoadingCard } from './LoadingCard';
import {
  BENCHMARK_OPTIONS,
  TIMEFRAMES,
  benchmarkShortLabel,
  fmtNum,
  fmtPct,
} from './analyst/analystConstants';
import { CustomBenchmarkBuilder } from './analyst/CustomBenchmarkBuilder';
import { AnalystOverviewView } from './analyst/AnalystOverviewView';
import { AnalystBenchmarksRiskView } from './analyst/AnalystBenchmarksRiskView';
import { AnalystTearSheetView } from './analyst/AnalystTearSheetView';
import { AnalystXRayView } from './analyst/AnalystXRayView';

export interface AnalystFilterExtras {
  risk_free_rate?: number;
  primary_benchmark?: string | null;
  custom_benchmark?: Record<string, number> | null;
}

interface Props {
  performance: PortfolioPerformance | null;
  currency: CurrencyCode;
  timeframe: TimeframeId;
  selectedBenchmarks: string[];
  riskFreeRate?: number;
  primaryBenchmark?: string | null;
  customBenchmark?: Record<string, number> | null;
  bridge: HostBridge;
  onChangeFilters: (
    timeframe: TimeframeId,
    benchmarks: string[],
    extras?: AnalystFilterExtras,
  ) => Promise<void>;
}

const SUBVIEWS: ReadonlyArray<{ id: AnalystSubViewId; label: string }> = [
  { id: 'overview', label: 'Summary' },
  { id: 'benchmarks', label: 'Benchmarks & Risk' },
  { id: 'tearsheet', label: 'Charts & Tear Sheet' },
  { id: 'xray', label: 'X-Ray & Holdings' },
];

/** Format a risk-free rate percentage preserving hundredths (e.g. `3.25` -> `"3.25"`, `4.0` -> `"4.0"`). */
function formatRfPct(val: number): string {
  const safe = Object.is(val, -0) ? 0 : val;
  const rounded = Math.round(safe * 100) / 100;
  return Math.round(rounded * 100) % 10 === 0 ? rounded.toFixed(1) : rounded.toFixed(2);
}

export const AnalystTab: React.FC<Props> = ({
  performance,
  currency,
  timeframe,
  selectedBenchmarks,
  riskFreeRate,
  primaryBenchmark,
  customBenchmark,
  bridge,
  onChangeFilters,
}) => {
  const [subView, setSubView] = useState<AnalystSubViewId>('overview');
  const [busyFilters, setBusyFilters] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [showBlendBuilder, setShowBlendBuilder] = useState(false);
  const { busyChat, chatError, clearChatError, handoffToChat } = useChatHandoff(bridge);

  const mountedRef = useRef(true);
  const pendingFiltersCountRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const effectiveRfPct = useMemo(() => {
    if (performance && Number.isFinite(performance.risk_free_rate_pct)) {
      return performance.risk_free_rate_pct;
    }
    if (typeof riskFreeRate === 'number' && Number.isFinite(riskFreeRate)) {
      return Number((riskFreeRate * 100).toFixed(2));
    }
    return 4.0;
  }, [performance, riskFreeRate]);

  const [rfInput, setRfInput] = useState<string>(() => formatRfPct(effectiveRfPct));
  const [rfError, setRfError] = useState<string | null>(null);
  /** True while the typed risk-free rate has not been applied yet. */
  const rfDirtyRef = useRef(false);
  /** True between pressing a filter control and the blur that press causes on the risk-free input. */
  const filterPressRef = useRef(false);
  const subTabRefs = useRef<Partial<Record<AnalystSubViewId, HTMLButtonElement | null>>>({});

  useEffect(() => {
    setRfInput(formatRfPct(effectiveRfPct));
    setRfError(null);
    rfDirtyRef.current = false;
  }, [effectiveRfPct]);

  if (!performance) {
    return <LoadingCard message="Loading Portfolio Analyst & benchmark comparisons..." />;
  }

  const fx = resolveFxRates(performance.fx_rates_usd, performance.fx_usd_per_eur);
  // Format pre-converted chart series in performance.currency so symbols never desync during an in-flight toggle!
  const seriesCcy: CurrencyCode = performance.currency || currency;
  const m = performance.metrics;
  const xray = performance.xray;
  const activeBenchmarks = performance.benchmarks.filter((b) => b.available);

  const primaryBenchmarkObj =
    activeBenchmarks.find((b) => b.symbol === (performance.primary_benchmark ?? primaryBenchmark)) ||
    activeBenchmarks[0] ||
    null;

  const primarySelectOptions = Array.from(
    new Set([
      ...selectedBenchmarks,
      ...(customBenchmark || performance.benchmarks.some((b) => b.symbol === 'CUSTOM') ? ['CUSTOM'] : []),
    ]),
  );
  const effectivePrimaryValue =
    (primaryBenchmark && primarySelectOptions.includes(primaryBenchmark)
      ? primaryBenchmark
      : performance.primary_benchmark && primarySelectOptions.includes(performance.primary_benchmark)
        ? performance.primary_benchmark
        : primarySelectOptions[0]) || '';

  /** Validate the typed rate: `rate` is set only when it differs from the applied one. */
  const readRiskFreeInput = (): { rate?: number; error?: string } => {
    const trimmed = rfInput.trim();
    if (!trimmed) return { error: 'Enter a risk-free rate between -50% and 100%.' };
    const parsedPct = Number(trimmed);
    if (!Number.isFinite(parsedPct) || parsedPct < -50 || parsedPct > 100) {
      return { error: 'Risk-free rate must be between -50% and 100%.' };
    }
    const rawRounded = Number(parsedPct.toFixed(2));
    const normalizedPct = Object.is(rawRounded, -0) ? 0 : rawRounded;
    if (Math.abs(normalizedPct - effectiveRfPct) <= 0.005) return {};
    return { rate: Number((normalizedPct / 100).toFixed(4)) };
  };

  const applyFilterChange = async (
    nextTf: TimeframeId,
    nextBench: string[],
    extras?: AnalystFilterExtras,
  ): Promise<boolean> => {
    if (pendingFiltersCountRef.current > 0) return false;
    pendingFiltersCountRef.current += 1;
    setBusyFilters(true);
    setActionError(null);
    // Carry an edited but not yet applied risk-free rate along, so one click never drops the other change
    let nextExtras = extras;
    if (rfDirtyRef.current && extras?.risk_free_rate === undefined) {
      const { rate, error } = readRiskFreeInput();
      setRfError(error ?? null);
      if (rate !== undefined) nextExtras = { ...extras, risk_free_rate: rate };
    }
    try {
      await onChangeFilters(nextTf, nextBench, nextExtras);
      if (nextExtras?.risk_free_rate !== undefined) rfDirtyRef.current = false;
      return true;
    } catch (err) {
      if (mountedRef.current) {
        setActionError(errMsg(err));
      }
      return false;
    } finally {
      pendingFiltersCountRef.current = Math.max(0, pendingFiltersCountRef.current - 1);
      if (mountedRef.current && pendingFiltersCountRef.current === 0) {
        setBusyFilters(false);
      }
    }
  };

  const handleToggleBenchmark = async (sym: string) => {
    const exists = selectedBenchmarks.includes(sym);
    if (exists && selectedBenchmarks.length <= 1) {
      // The toggle itself is a no-op, but its press deferred any pending risk-free edit
      if (rfDirtyRef.current) await handleCommitRiskFreeRate();
      return;
    }
    const next = exists ? selectedBenchmarks.filter((s) => s !== sym) : [...selectedBenchmarks, sym];
    const nextPrimary =
      effectivePrimaryValue && (effectivePrimaryValue === 'CUSTOM' || next.includes(effectivePrimaryValue))
        ? effectivePrimaryValue
        : next[0] ?? null;
    await applyFilterChange(timeframe, next, { primary_benchmark: nextPrimary });
  };

  const handleCommitRiskFreeRate = async () => {
    if (pendingFiltersCountRef.current > 0) return;
    const { rate, error } = readRiskFreeInput();
    setRfError(error ?? null);
    if (error) return;
    if (rate === undefined) {
      setRfInput(formatRfPct(effectiveRfPct));
      rfDirtyRef.current = false;
      return;
    }
    await applyFilterChange(timeframe, selectedBenchmarks, { risk_free_rate: rate });
  };

  /**
   * Pressing a filter control blurs the risk-free input before the click arrives. Committing on that blur would
   * disable the control and lose the click, so the press defers the edit to the control's own request.
   */
  const handleFilterPointerDown = (e: React.PointerEvent<HTMLElement>) => {
    const control = (e.target as Element).closest('button, select, input');
    filterPressRef.current = control !== null && control.id !== 'fp-analyst-rf-rate';
  };

  const handleSubTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, currentIdx: number) => {
    let nextIdx: number | null = null;
    if (e.key === 'ArrowRight') nextIdx = (currentIdx + 1) % SUBVIEWS.length;
    else if (e.key === 'ArrowLeft') nextIdx = (currentIdx - 1 + SUBVIEWS.length) % SUBVIEWS.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = SUBVIEWS.length - 1;
    if (nextIdx === null) return;
    e.preventDefault();
    const nextId = SUBVIEWS[nextIdx].id;
    setSubView(nextId);
    const btn = subTabRefs.current[nextId];
    btn?.focus();
    btn?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
  };

  const handleDiscuss = async () => {
    setActionError(null);
    clearChatError();
    const benchSummary = activeBenchmarks
      .map(
        (b) =>
          `${b.label}: ${fmtPct(b.total_return_pct)} (Beta ${fmtNum(b.beta)}, Alpha ${fmtPct(b.alpha_ann_pct)}, R² ${fmtPct(b.r_squared_pct, false, 1)}, TE ${fmtPct(b.tracking_error_pct, false)}, IR ${fmtNum(b.information_ratio)}, Up/Down Cap ${fmtPct(b.up_capture_pct, false, 0)}/${fmtPct(b.down_capture_pct, false, 0)}, Excess ${fmtPct(b.excess_return_pct)})`,
      )
      .join('; ');
    const concNote = xray.concentration
      ? ` Effective holdings N_eff=${xray.concentration.effective_holdings_count.toFixed(1)} (HHI ${xray.concentration.hhi_score.toFixed(0)}).`
      : '';
    const hRiskNote =
      xray.holdings_risk && xray.holdings_risk.available
        ? ` Current-mix holdings Beta=${fmtNum(xray.holdings_risk.beta)}, Vol=${fmtPct(xray.holdings_risk.volatility_pct, false)} (${xray.holdings_risk.coverage_pct.toFixed(0)}% covered).`
        : '';
    const fxNote = performance.fx_attribution
      ? ` FX Attribution (${performance.fx_attribution.display_currency}): USD TWR ${fmtPct(performance.fx_attribution.local_usd_twr_pct)}, FX Impact ${fmtPct(performance.fx_attribution.fx_impact_pct)}.`
      : '';
    const ctx = `Portfolio Analyst (${performance.timeframe}, ${seriesCcy}, ${formatFxPairLabel(seriesCcy, fx)}, stats cadence ${performance.stats_frequency || performance.series_frequency}): TWR ${fmtPct(m.twr_pct)}, XIRR ${fmtPct(m.xirr_pct)}, CAGR ${fmtPct(m.cagr_pct)}, Timing Gap ${fmtPct(m.timing_gap_pct)}, Vol ${fmtPct(m.volatility_pct, false)}, Sharpe ${fmtNum(m.sharpe_ratio)}, Sortino ${fmtNum(m.sortino_ratio)}, Calmar ${fmtNum(m.calmar_ratio)}, Ulcer ${fmtPct(m.ulcer_index_pct, false)}, MaxDD ${fmtPct(m.max_drawdown_pct, false)}. Weighted MER: ${xray.weighted_expense_ratio_bps.toFixed(1)} bps (${formatMoney(xray.estimated_annual_fee_usd, seriesCcy, fx)}/yr), Yield: ${xray.weighted_dividend_yield_pct.toFixed(2)}%.${concNote}${hRiskNote}${fxNote} Benchmarks: ${benchSummary || 'none'}.`;
    const prompt = `Analyze my ${performance.timeframe} portfolio performance vs. ${primarySelectOptions.join(', ')}, including Alpha/Beta/R², Tracking Error, Information Ratio, Up/Down Capture, drawdown pain (Calmar/Ulcer), diversification (HHI/N_eff), current-mix holdings risk, fee drag, and concentration alerts.`;
    await handoffToChat(prompt, ctx);
  };

  const statsCadenceDesc = performance.resampled_for_stats
    ? `Stats: ${performance.stats_frequency || 'monthly'} resampled (${performance.stats_observations ?? 0}p)`
    : `${performance.data_points} ${performance.series_frequency} points`;

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <TrendingUp size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Portfolio Analyst &
            Benchmarks
          </h3>
          {bridge.canMessage && (
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              disabled={busyChat}
              aria-busy={busyChat}
              aria-disabled={busyChat}
              onClick={handleDiscuss}
            >
              <MessageSquare size={13} aria-hidden="true" /> Discuss Analysis in Chat
            </button>
          )}
        </div>

        <div style={{ display: 'contents' }} onPointerDownCapture={handleFilterPointerDown}>
          <div className="fp-form-row" role="group" aria-label="Timeframe Selector">
            <span className="fp-kpi-sub">Window:</span>
            {TIMEFRAMES.map((tf) => (
              <button
                key={tf}
                type="button"
                disabled={busyFilters}
                aria-pressed={timeframe === tf}
                className={`fp-btn ${timeframe === tf ? 'fp-btn--primary' : ''}`}
                onClick={() => applyFilterChange(tf, selectedBenchmarks)}
              >
                {tf}
              </button>
            ))}
          </div>

          <div className="fp-form-row" role="group" aria-label="Benchmark Toggles">
            <span className="fp-kpi-sub">Benchmarks:</span>
            {BENCHMARK_OPTIONS.map((b) => {
              const active = selectedBenchmarks.includes(b.symbol);
              return (
                <button
                  key={b.symbol}
                  type="button"
                  disabled={busyFilters}
                  aria-pressed={active}
                  className={`fp-btn ${active ? 'fp-btn--primary' : ''}`}
                  onClick={() => handleToggleBenchmark(b.symbol)}
                >
                  {b.label}
                </button>
              );
            })}
            <button
              type="button"
              disabled={busyFilters}
              aria-expanded={showBlendBuilder}
              className={`fp-btn ${customBenchmark ? 'fp-btn--primary' : ''}`}
              onClick={() => setShowBlendBuilder((prev) => !prev)}
            >
              <SlidersHorizontal size={12} aria-hidden="true" />{' '}
              {customBenchmark ? 'Custom Blend (Active)' : 'Custom Blend…'}
            </button>
          </div>

          <div className="fp-form-row fp-analyst-controls-row">
            <label className="fp-inline-field" htmlFor="fp-analyst-primary-bm">
              <span className="fp-kpi-sub">Primary:</span>
              <select
                id="fp-analyst-primary-bm"
                className="fp-select fp-select--compact"
                value={effectivePrimaryValue}
                disabled={busyFilters || primarySelectOptions.length === 0}
                onChange={(e) => {
                  const nextPrimary = e.target.value || null;
                  void applyFilterChange(timeframe, selectedBenchmarks, { primary_benchmark: nextPrimary });
                }}
              >
                {primarySelectOptions.map((sym) => (
                  <option key={sym} value={sym}>
                    {benchmarkShortLabel(sym)}
                  </option>
                ))}
              </select>
            </label>

            <form
              className="fp-inline-field"
              noValidate
              onSubmit={(e) => {
                e.preventDefault();
                void handleCommitRiskFreeRate();
              }}
            >
              <label htmlFor="fp-analyst-rf-rate" className="fp-kpi-sub">
                Risk-Free (%):
              </label>
              <input
                id="fp-analyst-rf-rate"
                type="number"
                min="-50"
                max="100"
                step="any"
                className="fp-input fp-input--compact"
                style={{ width: 68, minWidth: 0 }}
                value={rfInput}
                disabled={busyFilters}
                onChange={(e) => {
                  setRfInput(e.target.value);
                  setRfError(null);
                  rfDirtyRef.current = true;
                }}
                onFocus={() => {
                  filterPressRef.current = false;
                }}
                onBlur={() => {
                  const deferred = filterPressRef.current;
                  filterPressRef.current = false;
                  if (!deferred) void handleCommitRiskFreeRate();
                }}
              />
              <button type="submit" className="fp-btn fp-btn--xs" disabled={busyFilters}>
                Apply
              </button>
            </form>
          </div>

          {rfError && (
            <div role="alert" className="fp-alert fp-alert--danger" style={{ marginTop: 4 }}>
              {rfError}
            </div>
          )}

          {showBlendBuilder && (
            <CustomBenchmarkBuilder
              availableBenchmarks={performance.available_benchmarks}
              activeBlend={customBenchmark ?? null}
              busy={busyFilters}
              onApply={async (blend) => {
                const ok = await applyFilterChange(timeframe, selectedBenchmarks, { custom_benchmark: blend });
                if (ok && mountedRef.current) {
                  setShowBlendBuilder(false);
                }
              }}
              onClear={async () => {
                const nextPrimary =
                  effectivePrimaryValue === 'CUSTOM' ? selectedBenchmarks[0] ?? null : effectivePrimaryValue || null;
                const ok = await applyFilterChange(timeframe, selectedBenchmarks, {
                  custom_benchmark: null,
                  primary_benchmark: nextPrimary,
                });
                if (ok && mountedRef.current) {
                  setShowBlendBuilder(false);
                }
              }}
              onClose={() => setShowBlendBuilder(false)}
            />
          )}
        </div>

        {(actionError || chatError) && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError || `Could not send analysis to chat: ${chatError}`}
          </div>
        )}

        <div className="fp-kpi-sub">
          {performance.start_date && performance.end_date
            ? `Period: ${performance.start_date} → ${performance.end_date} (${statsCadenceDesc} • Display ${seriesCcy} • Risk-free ${formatRfPct(performance.risk_free_rate_pct)}%)`
            : 'Load demo data or sync brokers + GLOBAL market benchmarks to populate historical performance.'}
        </div>

        <div className="fp-subtabs" role="tablist" aria-label="Analyst Sections">
          {SUBVIEWS.map((sv, idx) => {
            const selected = subView === sv.id;
            return (
              <button
                key={sv.id}
                ref={(el) => {
                  subTabRefs.current[sv.id] = el;
                }}
                id={`fp-analyst-subtab-${sv.id}`}
                type="button"
                role="tab"
                aria-selected={selected}
                aria-controls={selected ? `fp-analyst-subpanel-${sv.id}` : undefined}
                tabIndex={selected ? 0 : -1}
                className="fp-subtab"
                onClick={() => setSubView(sv.id)}
                onKeyDown={(e) => handleSubTabKeyDown(e, idx)}
              >
                {sv.label}
              </button>
            );
          })}
        </div>
      </div>

      {performance.warnings.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Data & Alignment Notes
          </strong>
          {performance.warnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
        </div>
      )}

      {xray.concentration_alerts.length > 0 && (
        <div className="fp-alert fp-alert--warn">
          <strong>Single-Stock Concentration Alert ({xray.concentration_alerts.length})</strong>
          {xray.concentration_alerts.map((a) => (
            <span key={a.ticker}>
              • <strong>{a.ticker}</strong> ({a.name}): {a.weight_pct.toFixed(1)}% (
              {formatMoney(a.value_usd, currency, fx)}) — {a.note}
            </span>
          ))}
        </div>
      )}

      <div
        role="tabpanel"
        id={`fp-analyst-subpanel-${subView}`}
        aria-labelledby={`fp-analyst-subtab-${subView}`}
        className="fp-analyst-subpanel"
      >
        {subView === 'overview' && (
          <AnalystOverviewView
            performance={performance}
            currency={currency}
            seriesCcy={seriesCcy}
            fx={fx}
            activeBenchmarks={activeBenchmarks}
            primaryBenchmarkObj={primaryBenchmarkObj}
          />
        )}
        {subView === 'benchmarks' && <AnalystBenchmarksRiskView performance={performance} />}
        {subView === 'tearsheet' && (
          <AnalystTearSheetView
            performance={performance}
            activeBenchmarks={activeBenchmarks}
            primaryBenchmarkObj={primaryBenchmarkObj}
          />
        )}
        {subView === 'xray' && <AnalystXRayView performance={performance} currency={currency} fx={fx} />}
      </div>

      <div className="fp-kpi-sub">{performance.advisory_disclaimer}</div>
    </>
  );
};
