import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { HelpCircle } from 'lucide-react';

interface MetricGlossaryEntry {
  title: string;
  formula?: string;
  explanation: string;
}

const METRIC_GLOSSARY: Record<string, MetricGlossaryEntry> = {
  twr: {
    title: 'Time-Weighted Return (TWR)',
    formula: '∏(1 + Rᵢ) − 1 (Modified Dietz)',
    explanation:
      'Measures pure investment performance independent of deposit or withdrawal timing, allowing apples-to-apples comparison against market benchmarks.',
  },
  xirr: {
    title: 'Money-Weighted Return (XIRR)',
    explanation:
      'Annualized internal rate of return accounting for the exact size and timing of deposits and withdrawals. Compare against CAGR to see cashflow timing impact.',
  },
  timing_gap: {
    title: 'Cashflow Timing Gap (XIRR − CAGR)',
    explanation:
      'Positive values mean deposits arrived ahead of gains (or withdrawals before drops); negative values mean larger cashflows arrived near market highs.',
  },
  cagr: {
    title: 'Compound Annual Growth Rate (CAGR)',
    formula: '(1 + TWR)^(365.25 / days) − 1',
    explanation: 'Annualized geometric rate of return over the selected period. Omitted for windows shorter than 30 days.',
  },
  sharpe: {
    title: 'Sharpe Ratio',
    formula: '(Ann. Return − Rf) / Ann. Volatility',
    explanation:
      'Excess return earned per unit of total volatility. Above 1.0 is generally strong for a diversified portfolio.',
  },
  sortino: {
    title: 'Sortino Ratio',
    formula: '(Ann. Return − Rf) / Downside Deviation',
    explanation:
      'Like Sharpe, but penalizes only downside volatility below the risk-free hurdle rather than upside surges.',
  },
  max_drawdown: {
    title: 'Max Drawdown & Ulcer Index',
    formula: 'MaxDD = min((Wₜ − Peakₜ) / Peakₜ)',
    explanation:
      'Largest peak-to-trough percentage decline in the window along with recovery duration. The accompanying Ulcer Index captures both drawdown depth and duration.',
  },
  mer_yield: {
    title: 'Weighted Expense Ratio (MER) & Yield',
    formula: 'Σ wᵢ · MERᵢ (bps); Σ wᵢ · Yieldᵢ (%)',
    explanation:
      'Value-weighted annual fund management fee in basis points (100 bps = 1.00%) and trailing dividend yield across metadata-covered holdings, alongside Effective Holdings (N_eff).',
  },
  calmar: {
    title: 'Calmar Ratio',
    formula: 'CAGR / |Max Drawdown|',
    explanation: 'Annualized return per unit of worst peak-to-trough drawdown pain. Higher values indicate stronger drawdown-adjusted growth.',
  },
  ulcer: {
    title: 'Ulcer Index & Martin Ratio (UPI)',
    formula: 'UI = √(mean(DD²)); UPI = (CAGR − Rf) / UI',
    explanation:
      'Measures both the depth and duration of underwater drawdowns (lower Ulcer Index = smoother ride). UPI rewards excess return per unit of drawdown stress.',
  },
  omega: {
    title: 'Omega Ratio',
    formula: 'Σ max(r − Rf/P, 0) / Σ max(Rf/P − r, 0)',
    explanation:
      'Probability-weighted ratio of upside gains to downside losses relative to the risk-free threshold. Values above 1.0 indicate upside dominates downside.',
  },
  capm: {
    title: 'CAPM Regression (Alpha, Beta & R²)',
    formula: 'rₚ − Rf = α + β(r_b − Rf) + ε',
    explanation:
      'Beta measures sensitivity to benchmark moves (1.0 = moves with benchmark). Jensen’s Alpha is annualized return above CAPM expectation. R² (0–100%) shows how much portfolio movement the benchmark explains — treat Beta and Alpha cautiously when R² < 50%.',
  },
  capture: {
    title: 'Up / Down Capture & Capture Ratio',
    explanation:
      'Geometric share of benchmark gains captured in up periods (higher is better) vs. losses absorbed in down periods (lower is better; negative means gains during benchmark drops). Capture Ratio > 1.0 signals favorable asymmetry.',
  },
  var_cvar: {
    title: 'Historical VaR (95%) & CVaR (Expected Shortfall)',
    explanation:
      'VaR 95% is the empirical 5th-percentile worst period return; CVaR 95% is the average return of periods at or below VaR. Gated on ≥ 20 periods to avoid false precision.',
  },
  skewness: {
    title: 'Return Skewness',
    explanation:
      'Asymmetry of period returns (requires ≥ 6 periods). Positive skew means larger upside tail gains; negative skew indicates occasional sharper left-tail drops.',
  },
  fx_attribution: {
    title: 'FX Return Attribution',
    explanation:
      'Decomposes display-currency TWR into underlying USD portfolio return plus currency translation impact so you can separate investment return from FX moves.',
  },
  concentration: {
    title: 'HHI & Effective Holdings (N_eff)',
    formula: 'HHI = Σ wᵢ² (× 10,000); N_eff = 1 / Σ wᵢ²',
    explanation:
      'Effective Holdings translates uneven position weights into an equivalent count of equal-weighted holdings. Lower HHI (< 1,500) signals broader diversification.',
  },
  holdings_risk: {
    title: 'Current-Mix Holdings Risk',
    explanation:
      'Forward-looking risk estimate computed from trailing monthly price history of your current holdings weighted at today’s allocation — useful right after rebalancing or with short snapshot history.',
  },
};

function supportsPopoverApi(): boolean {
  return (
    typeof HTMLElement !== 'undefined' &&
    typeof HTMLElement.prototype.showPopover === 'function' &&
    typeof HTMLElement.prototype.hidePopover === 'function'
  );
}

function supportsPopoverHint(): boolean {
  if (typeof document === 'undefined' || !supportsPopoverApi()) {
    return false;
  }
  try {
    const probe = document.createElement('div');
    (probe as HTMLElement & { popover: string }).popover = 'hint';
    return (probe as HTMLElement & { popover: string }).popover === 'hint';
  } catch {
    return false;
  }
}

interface Props {
  metricKey: keyof typeof METRIC_GLOSSARY;
  label?: string;
}

/**
 * Accessible WCAG 1.4.13 info toggletip using declarative native Popover API
 * (`popover="hint"` with `popover="auto"` fallback + `popoverTarget`/`popoverTargetAction="toggle"`)
 * paired with CSS Anchor Positioning (`anchor-name`/`position-anchor`), plus a deterministic
 * React fallback when the Popover API is unavailable.
 */
export const MetricHelpTip: React.FC<Props> = ({ metricKey, label }) => {
  const entry = METRIC_GLOSSARY[metricKey];
  const rawId = useId();
  const popoverId = `fp-help-${rawId.replace(/[^a-zA-Z0-9_-]/g, '')}`;
  const anchorName = `--${popoverId}`;
  const wrapRef = useRef<HTMLSpanElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const [open, setOpen] = useState(false);

  const useNativePopover = useMemo(() => supportsPopoverApi(), []);
  const effectivePopoverMode = useMemo(
    () => (useNativePopover && supportsPopoverHint() ? 'hint' : 'auto'),
    [useNativePopover],
  );

  useEffect(() => {
    const el = popoverRef.current;
    if (!useNativePopover || !el) return;
    const onToggle = (evt: Event) => {
      const te = evt as Event & { newState?: string };
      setOpen(te.newState === 'open');
    };
    el.addEventListener('toggle', onToggle);
    return () => {
      el.removeEventListener('toggle', onToggle);
    };
  }, [useNativePopover]);

  useEffect(() => {
    if (useNativePopover || !open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setOpen(false);
        if (wrapRef.current?.contains(document.activeElement)) {
          triggerRef.current?.focus();
        }
      }
    };
    const onPointerDown = (e: MouseEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    document.addEventListener('mousedown', onPointerDown);
    return () => {
      document.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('mousedown', onPointerDown);
    };
  }, [useNativePopover, open]);

  if (!entry) return null;

  const triggerStyle = useNativePopover
    ? ({ anchorName } as React.CSSProperties)
    : undefined;
  const popoverStyle = useNativePopover
    ? ({ positionAnchor: anchorName } as React.CSSProperties)
    : undefined;

  return (
    <span ref={wrapRef} className="fp-help-wrap">
      <button
        ref={triggerRef}
        type="button"
        className="fp-help-trigger"
        style={triggerStyle}
        aria-label={`About ${label || entry.title}`}
        aria-expanded={open}
        aria-controls={useNativePopover || open ? popoverId : undefined}
        aria-describedby={open ? popoverId : undefined}
        popoverTarget={useNativePopover ? popoverId : undefined}
        popoverTargetAction={useNativePopover ? 'toggle' : undefined}
        onClick={useNativePopover ? undefined : () => setOpen((prev) => !prev)}
      >
        <HelpCircle size={12} aria-hidden="true" />
      </button>
      {(useNativePopover || open) && (
        <div
          id={popoverId}
          ref={popoverRef}
          role="tooltip"
          style={popoverStyle}
          className={`fp-help-popover${!useNativePopover ? ' fp-help-popover--open' : ''}`}
          {...(useNativePopover ? ({ popover: effectivePopoverMode } as Record<string, unknown>) : {})}
        >
          <div className="fp-help-popover-title">{entry.title}</div>
          {entry.formula && <code className="fp-help-popover-formula">{entry.formula}</code>}
          <p className="fp-help-popover-body">{entry.explanation}</p>
        </div>
      )}
    </span>
  );
};
