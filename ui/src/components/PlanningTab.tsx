import React, { useEffect, useId, useRef, useState } from 'react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { keepSeriesOrder } from '../lib/charts';
import {
  AlertTriangle,
  Compass,
  ExternalLink,
  Flame,
  Info,
  MessageSquare,
  Settings,
  ShieldCheck,
  TrendingUp,
} from 'lucide-react';
import {
  CURRENCY_META,
  CurrencyCode,
  FxRatesUsd,
  HostBridge,
  SUPPORTED_CURRENCIES,
  SettingsSectionId,
  convertUsdToDisplay,
  formatMoney,
  formatSignedCurrency,
  isCurrencyCode,
  isSafeHttpUrl,
} from '../types';
import {
  errMsg,
  formatCompactCurrency,
  formatFxPairLabel,
  resolveFxRates,
} from '../lib/format';
import { LoadingCard } from './LoadingCard';
import {
  WithdrawalStrategyId,
  getSafeStrategyLinks,
  getWithdrawalStrategyGuide,
} from './planning/strategyGuides';

export interface AccumulationPlanReport {
  inputs: Record<string, unknown>;
  summary: {
    current_investable_usd: number;
    monthly_surplus_usd: number;
    annual_spend_usd: number;
    rental_offset_annual_usd: number;
    fi_target_usd: number;
    coast_fi_target_usd: number;
    years_to_fi: number | null;
    fi_age: number | null;
    emergency_fund_target_usd: number;
    emergency_fund_current_usd: number;
    emergency_fund_gap_usd: number;
  };
  waterfall: Array<{
    step: string;
    label: string;
    monthly_usd: number;
    share_pct: number;
    note: string;
  }>;
  mortgage_vs_invest: {
    target_mortgage_id: number | string | null;
    property_name: string | null;
    mortgage_apr_pct: number | null;
    extra_monthly_usd: number;
    interest_saved_usd: number;
    months_shaved: number;
    projected_invest_value_usd: number;
    net_invest_advantage_usd: number;
    recommendation: string;
  };
  diversification_schedule: Array<{
    ticker: string;
    name: string;
    current_weight_pct: number;
    target_weight_pct: number;
    excess_value_usd: number;
    annual_tranches: Array<{
      year: number;
      sell_usd: number;
      est_ltcg_tax_usd: number;
      post_weight_pct: number;
    }>;
  }>;
  trajectory: Array<{
    year: number;
    age: number;
    projected_portfolio_usd: number;
    fi_target_usd: number;
    progress_pct: number;
  }>;
  warnings: string[];
  advisory_disclaimer: string;
  fx_usd_per_eur?: number;
  fx_rates_usd?: FxRatesUsd;
}

export interface SafeWithdrawalTier {
  label: string;
  target_success_pct: number;
  achievable: boolean;
  safe_annual_spend_usd: number | null;
  safe_annual_spend_in_spend_ccy: number | null;
  safe_initial_withdrawal_usd: number | null;
  safe_initial_withdrawal_rate_pct: number | null;
  achieved_success_pct: number | null;
}

export interface SafeWithdrawalGuide {
  mode: 'target_success' | 'dynamic_vpw';
  spend_currency: CurrencyCode | string;
  vpw_initial_rate_pct?: number;
  vpw_year1_withdrawal_usd?: number;
  vpw_year1_withdrawal_in_spend_ccy?: number;
  vpw_year1_total_spend_usd?: number;
  vpw_year1_total_spend_in_spend_ccy?: number;
  tiers: SafeWithdrawalTier[];
}

export interface DrawdownCashflowRow {
  year: number;
  age: number;
  total_spend_usd: number;
  rental_net_usd: number;
  pensions_usd: number;
  rmd_usd: number;
  portfolio_withdrawal_usd: number;
  mortgage_payoff_note: string | null;
  total_withdraw_usd?: number;
  taxable_brokerage_usd?: number;
  cash_usd?: number;
  private_pensions_usd?: number;
  govt_pension_usd?: number;
  rental_properties_usd?: number;
  other_investments_usd?: number;
  estimated_cap_gains_tax_usd?: number;
  estimated_income_tax_usd?: number;
  excess_reinvested_usd?: number;
  ending_balance_usd?: number;
}

export interface DrawdownSimulationReport {
  inputs: Record<string, unknown>;
  summary: {
    success_probability_pct: number;
    median_ending_balance_usd: number;
    p10_ending_balance_usd: number;
    p90_ending_balance_usd: number;
    starting_portfolio_at_retirement_usd: number;
    starting_buckets_usd?: {
      cash: number;
      taxable_brokerage: number;
      other_investments: number;
      private_pensions: number;
    };
    initial_withdrawal_rate_pct: number | null;
    fx_usd_per_eur_stressed: number;
    spend_fx_currency?: CurrencyCode;
    spend_fx_usd_rate?: number;
    spend_fx_usd_stressed?: number;
    mortgage_payoff_events: Array<{
      property_name: string;
      property_role: string;
      payoff_year: number;
      annual_cashflow_stepup_usd: number;
    }>;
    lifetime_total_withdraw_usd?: number;
    lifetime_estimated_cap_gains_tax_usd?: number;
    lifetime_estimated_income_tax_usd?: number;
  };
  safe_withdrawal_guide?: SafeWithdrawalGuide | null;
  trajectories: Array<{
    year: number;
    age: number;
    p10_usd: number;
    p25_usd: number;
    p50_usd: number;
    p75_usd: number;
    p90_usd: number;
  }>;
  cashflow_bridge: DrawdownCashflowRow[];
  historical_stress: Array<{
    scenario: string;
    start_year: number;
    survived: boolean;
    ending_balance_usd: number;
    min_balance_usd: number;
    depletion_age: number | null;
  }>;
  warnings: string[];
  advisory_disclaimer: string;
  fx_usd_per_eur?: number;
  fx_rates_usd?: FxRatesUsd;
}

export interface PlanningTabFilters {
  mode: 'accumulation' | 'drawdown';
  monthly_surplus_usd: number;
  horizon_years: number;
  extra_mortgage_usd: number;
  retirement_age: number;
  life_expectancy: number;
  annual_spend: number;
  annual_spend_currency: CurrencyCode;
  strategy: 'fixed_real' | 'guardrails' | 'vpw';
  runs: number;
  fx_stress_pct: number;
}

export interface PlanningTabProps {
  accumulation: AccumulationPlanReport | null;
  drawdown: DrawdownSimulationReport | null;
  currency: CurrencyCode;
  filters: PlanningTabFilters;
  bridge: HostBridge;
  dataMode?: 'demo' | 'live';
  modeSwitching?: boolean;
  onLoadDemo?: () => Promise<void> | void;
  onGoConnections?: () => void;
  onRecalculate: (next: PlanningTabFilters) => Promise<boolean | void>;
  onOpenSettings?: (section: SettingsSectionId) => void;
}

const DEFAULT_DISCLAIMER =
  'Planning simulations and Monte Carlo projections are deterministic educational models based on historical/parametric assumptions — not guaranteed future outcomes or licensed financial advice.';

export function parseOptionalFiniteNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (trimmed === '') return null;
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) return null;
  return parsed === 0 ? 0 : parsed;
}

function parseStrictNumber(
  raw: string,
  label: string,
  min: number,
  max?: number,
): { ok: true; value: number } | { ok: false; error: string } {
  const trimmed = raw.trim();
  if (trimmed === '') {
    return { ok: false, error: `${label} is required.` };
  }
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return { ok: false, error: `${label} must be a valid number.` };
  }
  if (parsed < min) {
    return { ok: false, error: `${label} must be at least ${min}.` };
  }
  if (max !== undefined && parsed > max) {
    return { ok: false, error: `${label} must be at most ${max}.` };
  }
  return { ok: true, value: parsed };
}

function resolvePlanningFxRates(
  accumulation: AccumulationPlanReport | null,
  drawdown: DrawdownSimulationReport | null,
): Record<CurrencyCode, number> {
  return resolveFxRates(
    drawdown?.fx_rates_usd ?? accumulation?.fx_rates_usd,
    drawdown?.fx_usd_per_eur,
    accumulation?.fx_usd_per_eur,
    typeof drawdown?.inputs?.fx_usd_per_eur === 'number' ? drawdown.inputs.fx_usd_per_eur : undefined,
    typeof accumulation?.inputs?.fx_usd_per_eur === 'number'
      ? accumulation.inputs.fx_usd_per_eur
      : undefined,
    drawdown?.summary.fx_usd_per_eur_stressed,
  );
}

function successBadgeClass(prob: number): string {
  if (prob >= 85) return 'fp-badge--ok';
  if (prob >= 70) return 'fp-badge--warn';
  return 'fp-badge--danger';
}

function successLabel(prob: number): string {
  if (prob >= 85) return 'Strong';
  if (prob >= 70) return 'Moderate';
  return 'At Risk';
}

export const PlanningTab: React.FC<PlanningTabProps> = ({
  accumulation,
  drawdown,
  currency,
  filters,
  bridge,
  dataMode,
  modeSwitching = false,
  onLoadDemo,
  onGoConnections,
  onRecalculate,
  onOpenSettings,
}) => {
  const strategyDescId = useId();
  const vpwSpendNoteId = useId();
  const yearlyTableHeadingId = useId();
  const mountedRef = useRef(true);
  const busyRef = useRef(false);
  const busyChatRef = useRef(false);
  const openLinkSeqRef = useRef(0);
  const spendSyncSeqRef = useRef(0);
  const drawdownFormSeqRef = useRef(0);
  const [activeMode, setActiveMode] = useState<'accumulation' | 'drawdown'>(filters.mode);
  const [explainerLinkError, setExplainerLinkError] = useState<string | null>(null);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Accumulation inputs
  const [monthlySurplus, setMonthlySurplus] = useState(String(filters.monthly_surplus_usd));
  const [horizonYears, setHorizonYears] = useState(String(filters.horizon_years));
  const [extraMortgage, setExtraMortgage] = useState(String(filters.extra_mortgage_usd));

  // Drawdown inputs
  const [retirementAge, setRetirementAge] = useState(String(filters.retirement_age));
  const [lifeExpectancy, setLifeExpectancy] = useState(String(filters.life_expectancy));
  const [annualSpend, setAnnualSpend] = useState(String(filters.annual_spend));
  const [annualSpendCurrency, setAnnualSpendCurrency] = useState<CurrencyCode>(filters.annual_spend_currency);
  const [strategy, setStrategy] = useState<PlanningTabFilters['strategy']>(filters.strategy);
  const [runs, setRuns] = useState(String(filters.runs));
  const [fxStressPct, setFxStressPct] = useState(String(filters.fx_stress_pct));

  const [busy, setBusy] = useState(false);
  const [busyChat, setBusyChat] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);

  useEffect(() => {
    setActiveMode(filters.mode);
  }, [filters.mode]);

  useEffect(() => {
    setMonthlySurplus(String(filters.monthly_surplus_usd));
    setHorizonYears(String(filters.horizon_years));
    setExtraMortgage(String(filters.extra_mortgage_usd));
    setRetirementAge(String(filters.retirement_age));
    setLifeExpectancy(String(filters.life_expectancy));
    setAnnualSpend(String(filters.annual_spend));
    setAnnualSpendCurrency(filters.annual_spend_currency);
    setStrategy(filters.strategy);
    spendSyncSeqRef.current += 1;
    drawdownFormSeqRef.current += 1;
    openLinkSeqRef.current += 1;
    setActionError(null);
    setExplainerLinkError(null);
    setRuns(String(filters.runs));
    setFxStressPct(String(filters.fx_stress_pct));
  }, [
    filters.monthly_surplus_usd,
    filters.horizon_years,
    filters.extra_mortgage_usd,
    filters.retirement_age,
    filters.life_expectancy,
    filters.annual_spend,
    filters.annual_spend_currency,
    filters.strategy,
    filters.runs,
    filters.fx_stress_pct,
  ]);

  useEffect(() => {
    setActionError(null);
  }, [drawdown]);

  if (!accumulation && !drawdown) {
    return <LoadingCard message="Loading Accumulation & Retirement Drawdown Planning models..." />;
  }

  const fx = resolvePlanningFxRates(accumulation, drawdown);

  const renderedDrawdownStrategy: WithdrawalStrategyId =
    typeof drawdown?.inputs?.strategy === 'string' &&
    (drawdown.inputs.strategy === 'fixed_real' ||
      drawdown.inputs.strategy === 'guardrails' ||
      drawdown.inputs.strategy === 'vpw')
      ? drawdown.inputs.strategy
      : filters.strategy;

  const renderedSwrGuideCurrency: CurrencyCode =
    drawdown?.safe_withdrawal_guide && isCurrencyCode(drawdown.safe_withdrawal_guide.spend_currency)
      ? drawdown.safe_withdrawal_guide.spend_currency
      : filters.annual_spend_currency;

  const areNonSpendDrawdownInputsModified = (): boolean => {
    const parsedRetAge = parseOptionalFiniteNumber(retirementAge);
    const parsedLifeExp = parseOptionalFiniteNumber(lifeExpectancy);
    const parsedRuns = parseOptionalFiniteNumber(runs);
    const parsedFxStress = parseOptionalFiniteNumber(fxStressPct);

    return (
      parsedRetAge === null ||
      parsedRetAge !== filters.retirement_age ||
      parsedLifeExp === null ||
      parsedLifeExp !== filters.life_expectancy ||
      annualSpendCurrency !== filters.annual_spend_currency ||
      strategy !== filters.strategy ||
      parsedRuns === null ||
      parsedRuns !== filters.runs ||
      parsedFxStress === null ||
      parsedFxStress !== filters.fx_stress_pct
    );
  };

  const isRenderedDrawdownMismatched = (): boolean => {
    const ddInputs = drawdown?.inputs;
    const ddRetAge =
      typeof ddInputs?.retirement_age === 'number' && Number.isFinite(ddInputs.retirement_age)
        ? ddInputs.retirement_age
        : null;
    const ddLifeExp =
      typeof ddInputs?.life_expectancy === 'number' && Number.isFinite(ddInputs.life_expectancy)
        ? ddInputs.life_expectancy
        : null;
    const ddRuns =
      typeof ddInputs?.runs === 'number' && Number.isFinite(ddInputs.runs) ? ddInputs.runs : null;
    const ddFxStress =
      typeof ddInputs?.fx_stress_pct === 'number' && Number.isFinite(ddInputs.fx_stress_pct)
        ? ddInputs.fx_stress_pct
        : null;

    const parsedRetAge = parseOptionalFiniteNumber(retirementAge);
    const parsedLifeExp = parseOptionalFiniteNumber(lifeExpectancy);
    const parsedRuns = parseOptionalFiniteNumber(runs);
    const parsedFxStress = parseOptionalFiniteNumber(fxStressPct);

    return (
      (ddRetAge !== null && (parsedRetAge === null || parsedRetAge !== ddRetAge)) ||
      (ddLifeExp !== null && (parsedLifeExp === null || parsedLifeExp !== ddLifeExp)) ||
      annualSpendCurrency !== renderedSwrGuideCurrency ||
      strategy !== renderedDrawdownStrategy ||
      (ddRuns !== null && (parsedRuns === null || parsedRuns !== ddRuns)) ||
      (ddFxStress !== null &&
        (parsedFxStress === null || Math.abs(parsedFxStress - ddFxStress) > 0.005 + 1e-9))
    );
  };

  const isSwrGuideStale = (): boolean =>
    areNonSpendDrawdownInputsModified() || isRenderedDrawdownMismatched();

  const areInputsModified = (): boolean =>
    monthlySurplus.trim() !== String(filters.monthly_surplus_usd) ||
    horizonYears.trim() !== String(filters.horizon_years) ||
    extraMortgage.trim() !== String(filters.extra_mortgage_usd) ||
    annualSpend.trim() !== String(filters.annual_spend) ||
    areNonSpendDrawdownInputsModified();

  const buildNextFilters = (modeOverride: 'accumulation' | 'drawdown'): PlanningTabFilters | null => {
    if (modeOverride === 'accumulation') {
      const surplusRes = parseStrictNumber(monthlySurplus, 'Monthly Surplus (USD)', 0);
      if (!surplusRes.ok) {
        setActionError(surplusRes.error);
        return null;
      }
      const horizonRes = parseStrictNumber(horizonYears, 'Horizon (Years)', 1, 50);
      if (!horizonRes.ok) {
        setActionError(horizonRes.error);
        return null;
      }
      const extraMtgRes = parseStrictNumber(extraMortgage, 'Extra Mortgage Paydown (USD)', 0);
      if (!extraMtgRes.ok) {
        setActionError(extraMtgRes.error);
        return null;
      }
      return {
        ...filters,
        mode: 'accumulation',
        monthly_surplus_usd: surplusRes.value,
        horizon_years: Math.round(horizonRes.value),
        extra_mortgage_usd: extraMtgRes.value,
      };
    }

    const retAgeRes = parseStrictNumber(retirementAge, 'Retirement Age', 18, 100);
    if (!retAgeRes.ok) {
      setActionError(retAgeRes.error);
      return null;
    }
    const lifeExpRes = parseStrictNumber(lifeExpectancy, 'Life Expectancy', 25, 120);
    if (!lifeExpRes.ok) {
      setActionError(lifeExpRes.error);
      return null;
    }
    const nextRetirementAge = Math.round(retAgeRes.value);
    const nextLifeExpectancy = Math.round(lifeExpRes.value);
    if (nextLifeExpectancy <= nextRetirementAge) {
      setActionError('Life expectancy must be greater than retirement age.');
      return null;
    }
    const spendRes = parseStrictNumber(annualSpend, 'Annual Spend', 0, 1e11);
    if (!spendRes.ok) {
      setActionError(spendRes.error);
      return null;
    }
    const runsRes = parseStrictNumber(runs, 'Monte Carlo Runs', 100, 10000);
    if (!runsRes.ok) {
      setActionError(runsRes.error);
      return null;
    }
    const fxStressRes = parseStrictNumber(fxStressPct, 'FX Stress (%)', -50, 50);
    if (!fxStressRes.ok) {
      setActionError(fxStressRes.error);
      return null;
    }

    const roundedFxStress = Math.round(fxStressRes.value * 100) / 100;

    return {
      ...filters,
      mode: 'drawdown',
      retirement_age: nextRetirementAge,
      life_expectancy: nextLifeExpectancy,
      annual_spend: spendRes.value,
      annual_spend_currency: annualSpendCurrency,
      strategy,
      runs: Math.round(runsRes.value),
      fx_stress_pct: roundedFxStress === 0 ? 0 : roundedFxStress,
    };
  };

  const submitPlan = async (modeOverride: 'accumulation' | 'drawdown') => {
    if (busyRef.current) return;
    openLinkSeqRef.current += 1;
    setActionError(null);
    setExplainerLinkError(null);
    const next = buildNextFilters(modeOverride);
    if (!next) return;
    const startDrawdownFormSeq = ++drawdownFormSeqRef.current;
    busyRef.current = true;
    setBusy(true);
    try {
      const applied = await onRecalculate(next);
      if (
        modeOverride === 'drawdown' &&
        applied !== false &&
        mountedRef.current &&
        drawdownFormSeqRef.current === startDrawdownFormSeq
      ) {
        setRetirementAge(String(next.retirement_age));
        setLifeExpectancy(String(next.life_expectancy));
        setRuns(String(next.runs));
        setFxStressPct(String(next.fx_stress_pct));
      }
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not run planning simulation: ${errMsg(err)}`);
      }
    } finally {
      busyRef.current = false;
      if (mountedRef.current) {
        setBusy(false);
      }
    }
  };

  const handleApplySafeSpend = async (tier: SafeWithdrawalTier, guideCcy: CurrencyCode) => {
    if (
      busyRef.current ||
      !tier.achievable ||
      typeof tier.safe_annual_spend_in_spend_ccy !== 'number' ||
      !Number.isFinite(tier.safe_annual_spend_in_spend_ccy) ||
      isSwrGuideStale()
    ) {
      return;
    }
    const nextSpend = tier.safe_annual_spend_in_spend_ccy;
    const prevSpend = annualSpend;
    const prevCcy = annualSpendCurrency;
    const startSpendSyncSeq = ++spendSyncSeqRef.current;
    openLinkSeqRef.current += 1;
    setActionError(null);
    setExplainerLinkError(null);
    setAnnualSpend(String(nextSpend));
    setAnnualSpendCurrency(guideCcy);
    const next: PlanningTabFilters = {
      ...filters,
      mode: 'drawdown',
      annual_spend: nextSpend,
      annual_spend_currency: guideCcy,
    };
    busyRef.current = true;
    setBusy(true);
    try {
      const applied = await onRecalculate(next);
      if (applied === false && mountedRef.current && spendSyncSeqRef.current === startSpendSyncSeq) {
        setAnnualSpend(prevSpend);
        setAnnualSpendCurrency(prevCcy);
      }
    } catch (err) {
      if (mountedRef.current && spendSyncSeqRef.current === startSpendSyncSeq) {
        setAnnualSpend(prevSpend);
        setAnnualSpendCurrency(prevCcy);
        setActionError(`Could not apply safe withdrawal spend: ${errMsg(err)}`);
      }
    } finally {
      busyRef.current = false;
      if (mountedRef.current) {
        setBusy(false);
      }
    }
  };

  const handleOpenExplainerLink = async (url: string) => {
    if (!bridge.canOpenLinks || !isSafeHttpUrl(url)) return;
    const seq = ++openLinkSeqRef.current;
    setExplainerLinkError(null);
    try {
      await bridge.openLink(url);
    } catch (err) {
      if (mountedRef.current && openLinkSeqRef.current === seq) {
        setExplainerLinkError(`Could not open explainer link: ${errMsg(err)}`);
      }
    }
  };

  const handleSwitchMode = async (nextMode: 'accumulation' | 'drawdown') => {
    if (busyRef.current) return;
    openLinkSeqRef.current += 1;
    setActiveMode(nextMode);
    setActionError(null);
    setExplainerLinkError(null);
    const hasLoadedTarget = nextMode === 'accumulation' ? Boolean(accumulation) : Boolean(drawdown);
    if (hasLoadedTarget && !areInputsModified()) {
      return;
    }
    await submitPlan(nextMode);
  };

  const handleSubmitForm = async (e: React.FormEvent) => {
    e.preventDefault();
    await submitPlan(activeMode);
  };

  const handleDiscuss = async () => {
    if (busyChatRef.current) return;
    busyChatRef.current = true;
    setBusyChat(true);
    setActionError(null);
    try {
      const ctxParts: string[] = [
        `Planning Snapshot (mode=${activeMode}, ${currency}, ${formatFxPairLabel(currency, fx)}):`,
      ];
      if (accumulation) {
        const as = accumulation.summary;
        const yearsToFiText =
          as.years_to_fi === 0
            ? 'Reached (0 yrs)'
            : as.years_to_fi === null
              ? '> 50 yrs (outside 50y horizon)'
              : `${as.years_to_fi.toFixed(1)} yrs`;
        ctxParts.push(
          `Accumulation: Investable ${formatMoney(as.current_investable_usd, currency, fx)}, Monthly Surplus ${formatMoney(as.monthly_surplus_usd, currency, fx)}, ` +
            `FI Target ${formatMoney(as.fi_target_usd, currency, fx)} (Coast-FI ${formatMoney(as.coast_fi_target_usd, currency, fx)}), ` +
            `Years to FI ${yearsToFiText}, ` +
            `Mortgage-vs-Invest: ${accumulation.mortgage_vs_invest.recommendation}.`,
        );
      }
      if (drawdown) {
        const ds = drawdown.summary;
        const ddSwrGuide = drawdown.safe_withdrawal_guide;
        const swrTiers = Array.isArray(ddSwrGuide?.tiers) ? ddSwrGuide.tiers : [];
        const balancedTier =
          ddSwrGuide?.mode === 'target_success'
            ? swrTiers.find((t) => t.target_success_pct === 90 && t.achievable)
            : undefined;
        const swrNote =
          balancedTier &&
          typeof balancedTier.safe_annual_spend_usd === 'number' &&
          typeof balancedTier.safe_initial_withdrawal_rate_pct === 'number'
            ? `, 90% Safe Spend ${formatMoney(balancedTier.safe_annual_spend_usd, currency, fx)}/yr (${balancedTier.safe_initial_withdrawal_rate_pct.toFixed(2)}% WR)`
            : ddSwrGuide?.mode === 'dynamic_vpw' &&
                typeof ddSwrGuide.vpw_initial_rate_pct === 'number' &&
                typeof ddSwrGuide.vpw_year1_total_spend_usd === 'number'
              ? `, VPW Yr-1 ${ddSwrGuide.vpw_initial_rate_pct.toFixed(2)}% (${formatMoney(ddSwrGuide.vpw_year1_total_spend_usd, currency, fx)}/yr total)`
              : '';
        const ctxRuns =
          typeof drawdown.inputs?.runs === 'number' && Number.isFinite(drawdown.inputs.runs)
            ? drawdown.inputs.runs
            : filters.runs;
        const ctxFxStress =
          typeof drawdown.inputs?.fx_stress_pct === 'number' && Number.isFinite(drawdown.inputs.fx_stress_pct)
            ? drawdown.inputs.fx_stress_pct
            : filters.fx_stress_pct;
        const hasFiniteIncTax =
          typeof ds.lifetime_estimated_income_tax_usd === 'number' &&
          Number.isFinite(ds.lifetime_estimated_income_tax_usd);
        const hasFiniteCgTax =
          typeof ds.lifetime_estimated_cap_gains_tax_usd === 'number' &&
          Number.isFinite(ds.lifetime_estimated_cap_gains_tax_usd);
        const taxNote =
          hasFiniteIncTax || hasFiniteCgTax
            ? `, Lifetime Est. Taxes: Income ${formatMoney(hasFiniteIncTax ? ds.lifetime_estimated_income_tax_usd! : 0, currency, fx)} / Cap Gains ${formatMoney(hasFiniteCgTax ? ds.lifetime_estimated_cap_gains_tax_usd! : 0, currency, fx)}`
            : '';
        ctxParts.push(
          `Drawdown (${renderedDrawdownStrategy}, ${ctxRuns} runs, FX stress ${ctxFxStress}%): ` +
            `Success ${ds.success_probability_pct.toFixed(1)}%, Median Ending ${formatMoney(ds.median_ending_balance_usd, currency, fx)}, ` +
            `p10 Ending ${formatMoney(ds.p10_ending_balance_usd, currency, fx)}, Initial WR ${ds.initial_withdrawal_rate_pct !== null ? `${ds.initial_withdrawal_rate_pct.toFixed(2)}%` : '—'}${swrNote}${taxNote}, ` +
            `Payoff Events: ${ds.mortgage_payoff_events.map((ev) => `${ev.property_name} (${ev.payoff_year})`).join(', ') || 'none'}.`,
        );
      }

      if (bridge.canUpdateContext) {
        await bridge.updateModelContext(ctxParts.join(' '));
      }
      if (bridge.canMessage) {
        const prompt =
          activeMode === 'accumulation'
            ? 'Review my working-years accumulation plan: evaluate my monthly savings waterfall, mortgage paydown vs. invest trade-off, RSU/single-stock diversification schedule, and FI / Coast-FI timeline.'
            : `Review my retirement drawdown Monte Carlo simulation: evaluate my success probability, ${renderedAnnualSpendCurrency} spending and FX stress exposure, mortgage payoff cash-flow step-ups, RMD tax sequencing, and historical stress-test resilience.`;
        await bridge.sendMessage(prompt);
      }
    } catch (err) {
      if (mountedRef.current) {
        setActionError(`Could not send plan to chat: ${errMsg(err)}`);
      }
    } finally {
      busyChatRef.current = false;
      if (mountedRef.current) {
        setBusyChat(false);
      }
    }
  };

  const activeStrategyGuide = getWithdrawalStrategyGuide(strategy);
  const activeStrategyLinks = getSafeStrategyLinks(strategy);
  const isVpwSelected = strategy === 'vpw';
  const drawdownParamsEdited = isSwrGuideStale();
  const swrGuide = drawdown?.safe_withdrawal_guide ?? null;
  const swrGuideCurrency: CurrencyCode = renderedSwrGuideCurrency;
  const swrGuideTiers = Array.isArray(swrGuide?.tiers) ? swrGuide.tiers : [];
  const renderedAnnualSpend =
    typeof drawdown?.inputs?.annual_spend === 'number' && Number.isFinite(drawdown.inputs.annual_spend)
      ? drawdown.inputs.annual_spend
      : filters.annual_spend;
  const renderedAnnualSpendCurrency: CurrencyCode =
    isCurrencyCode(drawdown?.inputs?.annual_spend_currency)
      ? drawdown.inputs.annual_spend_currency
      : filters.annual_spend_currency;
  const accSummary = accumulation?.summary;
  const ddSummary = drawdown?.summary;

  const accTrajectoryData = (accumulation?.trajectory || []).map((pt) => ({
    label: `${pt.year} (${pt.age})`,
    Portfolio: Math.round(convertUsdToDisplay(pt.projected_portfolio_usd, currency, fx)),
    FiTarget: Math.round(convertUsdToDisplay(pt.fi_target_usd, currency, fx)),
  }));

  const ddFanData = (drawdown?.trajectories || []).map((pt) => ({
    label: `${pt.year} (${pt.age})`,
    p90: Math.round(convertUsdToDisplay(pt.p90_usd, currency, fx)),
    p75: Math.round(convertUsdToDisplay(pt.p75_usd, currency, fx)),
    p50: Math.round(convertUsdToDisplay(pt.p50_usd, currency, fx)),
    p25: Math.round(convertUsdToDisplay(pt.p25_usd, currency, fx)),
    p10: Math.round(convertUsdToDisplay(pt.p10_usd, currency, fx)),
  }));

  const ddBridgeData = (drawdown?.cashflow_bridge || []).map((pt) => ({
    label: `${pt.year} (${pt.age})`,
    RentalNet: Math.round(convertUsdToDisplay(pt.rental_net_usd, currency, fx)),
    Pensions: Math.round(convertUsdToDisplay(pt.pensions_usd, currency, fx)),
    PortfolioWithdrawal: Math.round(convertUsdToDisplay(pt.portfolio_withdrawal_usd, currency, fx)),
  }));

  const finiteOr = (val: unknown, fallback = 0): number => {
    if (typeof val === 'number' && Number.isFinite(val)) {
      return val === 0 ? 0 : val;
    }
    return fallback === 0 ? 0 : fallback;
  };

  const drawdownColLabels = {
    totalWithdraw: 'Total Withdraw',
    taxable: 'Taxable Brokerage',
    cash: 'Cash',
    privatePensions: 'Private Pensions',
    govtPension: 'Govt Pension',
    rentals: 'Rental Properties',
    otherInv: 'Other Investments',
    capGainsTax: 'Est. Cap Gains Tax',
    incomeTax: 'Est. Income Tax',
  } as const;

  const yearlyRows = (drawdown?.cashflow_bridge || []).map((row) => {
    const rmd = finiteOr(row.rmd_usd, 0);
    const legacyPortDraw = finiteOr(row.portfolio_withdrawal_usd, 0);
    const taxable = finiteOr(row.taxable_brokerage_usd, Math.max(0, legacyPortDraw - rmd));
    const cash = finiteOr(row.cash_usd, 0);
    const privatePensions = finiteOr(row.private_pensions_usd, rmd);
    const govtPension = finiteOr(row.govt_pension_usd, finiteOr(row.pensions_usd, 0));
    const rentals = finiteOr(row.rental_properties_usd, finiteOr(row.rental_net_usd, 0));
    const otherInv = finiteOr(row.other_investments_usd, 0);
    const totalWithdraw = finiteOr(
      row.total_withdraw_usd,
      taxable + cash + privatePensions + govtPension + rentals + otherInv,
    );
    const capGainsTax = finiteOr(row.estimated_cap_gains_tax_usd, 0);
    const incomeTax = finiteOr(row.estimated_income_tax_usd, 0);
    const excessReinvested = finiteOr(row.excess_reinvested_usd, 0);
    return {
      year: row.year,
      age: row.age,
      rmd,
      mortgagePayoffNote: row.mortgage_payoff_note,
      totalWithdraw,
      taxable,
      cash,
      privatePensions,
      govtPension,
      rentals,
      otherInv,
      capGainsTax,
      incomeTax,
      excessReinvested,
    };
  });

  const amountCellClass = (val: number, allowNeg = false): string => {
    const disp = convertUsdToDisplay(val, currency, fx);
    if (!Number.isFinite(disp) || Math.abs(disp) < 0.5) return 'num fp-muted';
    if (allowNeg && disp <= -0.5) return 'num fp-neg';
    return 'num';
  };

  const footerCellClass = (val: number, allowNeg = false): string => {
    const disp = convertUsdToDisplay(val, currency, fx);
    if (allowNeg && Number.isFinite(disp) && disp <= -0.5) return 'num fp-neg';
    return 'num';
  };

  const yearlyTotals = yearlyRows.reduce(
    (acc, r) => ({
      totalWithdraw: acc.totalWithdraw + r.totalWithdraw,
      taxable: acc.taxable + r.taxable,
      cash: acc.cash + r.cash,
      privatePensions: acc.privatePensions + r.privatePensions,
      govtPension: acc.govtPension + r.govtPension,
      rentals: acc.rentals + r.rentals,
      otherInv: acc.otherInv + r.otherInv,
      capGainsTax: acc.capGainsTax + r.capGainsTax,
      incomeTax: acc.incomeTax + r.incomeTax,
    }),
    {
      totalWithdraw: 0,
      taxable: 0,
      cash: 0,
      privatePensions: 0,
      govtPension: 0,
      rentals: 0,
      otherInv: 0,
      capGainsTax: 0,
      incomeTax: 0,
    },
  );

  const readInputPct = (key: string): number | null => {
    const v = drawdown?.inputs?.[key];
    return typeof v === 'number' && Number.isFinite(v) ? v : null;
  };
  const ddIncomeTaxPct = readInputPct('effective_income_tax_rate_pct');
  const ddCapGainsPct = readInputPct('capital_gains_tax_rate_pct');
  const ddRentalVacPct = readInputPct('rental_vacancy_rate_pct');
  const ddRentalMaintPct = readInputPct('rental_maintenance_pct');
  const ddRentalCapexPct = readInputPct('rental_capex_pct');
  const ddRentalMgmtPct = readInputPct('rental_management_fee_pct');
  const ddRentalGrowthPct = readInputPct('rental_real_growth_rate_pct');
  const assumptionsSummaryParts: string[] = [];
  if (ddIncomeTaxPct !== null) assumptionsSummaryParts.push(`Income Tax ${ddIncomeTaxPct}%`);
  if (ddCapGainsPct !== null) assumptionsSummaryParts.push(`Cap Gains ${ddCapGainsPct}%`);
  if (ddRentalVacPct !== null) assumptionsSummaryParts.push(`Rental Vac ${ddRentalVacPct}%`);
  if (ddRentalMaintPct !== null) assumptionsSummaryParts.push(`Maint ${ddRentalMaintPct}%`);
  if (ddRentalCapexPct !== null) assumptionsSummaryParts.push(`CapEx ${ddRentalCapexPct}%`);
  if (ddRentalMgmtPct !== null && ddRentalMgmtPct > 0) {
    assumptionsSummaryParts.push(`Mgmt Fallback ${ddRentalMgmtPct}%`);
  }
  if (ddRentalGrowthPct !== null && ddRentalGrowthPct !== 0) {
    assumptionsSummaryParts.push(
      `Rent Growth ${ddRentalGrowthPct > 0 ? '+' : ''}${ddRentalGrowthPct}%/yr`,
    );
  }

  const activeWarnings =
    activeMode === 'accumulation' ? accumulation?.warnings || [] : drawdown?.warnings || [];
  const activeDisclaimer =
    (activeMode === 'accumulation'
      ? accumulation?.advisory_disclaimer
      : drawdown?.advisory_disclaimer) ||
    accumulation?.advisory_disclaimer ||
    drawdown?.advisory_disclaimer ||
    DEFAULT_DISCLAIMER;

  const currencyAxisTick = (v: unknown) => formatCompactCurrency(v, currency);

  const currencyTooltipFmt = (val: unknown) =>
    typeof val === 'number' && Number.isFinite(val)
      ? formatSignedCurrency(val, currency, 0)
      : String(val ?? '—');

  const activeCurrentAge =
    typeof drawdown?.inputs?.current_age === 'number'
      ? drawdown.inputs.current_age
      : typeof accumulation?.inputs?.current_age === 'number'
        ? accumulation.inputs.current_age
        : null;
  const activeBirthDate =
    typeof drawdown?.inputs?.birth_date === 'string' && drawdown.inputs.birth_date
      ? drawdown.inputs.birth_date
      : typeof accumulation?.inputs?.birth_date === 'string' && accumulation.inputs.birth_date
        ? accumulation.inputs.birth_date
        : null;

  const isEmptyLivePortfolio =
    dataMode === 'live' &&
    (activeMode === 'drawdown'
      ? Boolean(ddSummary && ddSummary.starting_portfolio_at_retirement_usd <= 0)
      : Boolean(accSummary && accSummary.current_investable_usd <= 0));

  return (
    <>
      <div className="fp-card">
        <div className="fp-card-header">
          <h3 className="fp-card-title">
            <Compass size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Financial
            Independence & Retirement Planning
          </h3>
          <div className="fp-form-row">
            {activeCurrentAge !== null && (
              <span className="fp-badge" data-testid="planning-age-badge">
                Age {activeCurrentAge}
                {activeBirthDate ? ` (DOB ${activeBirthDate})` : ' (profile)'}
              </span>
            )}
            {onOpenSettings && (
              <button
                type="button"
                className="fp-btn"
                data-testid="planning-edit-assumptions-btn"
                onClick={() => onOpenSettings('planning')}
              >
                <Settings size={13} aria-hidden="true" /> Edit Assumptions
              </button>
            )}
            <span className="fp-badge fp-badge--readonly">
              <ShieldCheck size={12} aria-hidden="true" /> Read-Only Simulator
            </span>
            {bridge.canMessage && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                disabled={busyChat}
                aria-busy={busyChat}
                onClick={handleDiscuss}
              >
                <MessageSquare size={13} aria-hidden="true" /> Discuss Plan in Chat
              </button>
            )}
          </div>
        </div>

        <div className="fp-form-row" role="group" aria-label="Planning Mode">
          <button
            type="button"
            disabled={busy}
            aria-pressed={activeMode === 'accumulation'}
            className={`fp-btn ${activeMode === 'accumulation' ? 'fp-btn--primary' : ''}`}
            onClick={() => handleSwitchMode('accumulation')}
          >
            <TrendingUp size={13} aria-hidden="true" /> Working Years Accumulation
          </button>
          <button
            type="button"
            disabled={busy}
            aria-pressed={activeMode === 'drawdown'}
            className={`fp-btn ${activeMode === 'drawdown' ? 'fp-btn--primary' : ''}`}
            onClick={() => handleSwitchMode('drawdown')}
          >
            <Flame size={13} aria-hidden="true" /> Retirement Drawdown
          </button>
        </div>

        {activeMode === 'accumulation' ? (
          <form
            className="fp-form-row"
            noValidate
            onSubmit={handleSubmitForm}
            aria-label="Accumulation Controls"
          >
            <label htmlFor="fp-plan-surplus" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <span className="fp-kpi-sub">Monthly Surplus (USD):</span>
              <input
                id="fp-plan-surplus"
                type="number"
                min={0}
                step={250}
                className="fp-input"
                style={{ width: 98 }}
                value={monthlySurplus}
                onChange={(e) => setMonthlySurplus(e.target.value)}
              />
            </label>
            <label htmlFor="fp-plan-horizon" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <span className="fp-kpi-sub">Horizon (Years):</span>
              <input
                id="fp-plan-horizon"
                type="number"
                min={1}
                max={50}
                className="fp-input"
                style={{ width: 68 }}
                value={horizonYears}
                onChange={(e) => setHorizonYears(e.target.value)}
              />
            </label>
            <label htmlFor="fp-plan-extra-mtg" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
              <span className="fp-kpi-sub">Extra Mortgage Paydown (USD):</span>
              <input
                id="fp-plan-extra-mtg"
                type="number"
                min={0}
                step={100}
                className="fp-input"
                style={{ width: 96 }}
                value={extraMortgage}
                onChange={(e) => setExtraMortgage(e.target.value)}
              />
            </label>
            <button type="submit" className="fp-btn fp-btn--primary" disabled={busy}>
              {busy ? 'Calculating...' : 'Recalculate'}
            </button>
          </form>
        ) : (
          <>
            <form
              className="fp-form-row"
              noValidate
              onSubmit={handleSubmitForm}
              aria-label="Drawdown Controls"
            >
              <label htmlFor="fp-plan-ret-age" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">Retirement Age:</span>
                <input
                  id="fp-plan-ret-age"
                  type="number"
                  min={18}
                  max={100}
                  className="fp-input"
                  style={{ width: 64 }}
                  value={retirementAge}
                  onChange={(e) => {
                    drawdownFormSeqRef.current += 1;
                    setRetirementAge(e.target.value);
                  }}
                />
              </label>
              <label htmlFor="fp-plan-life-exp" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">Life Expectancy:</span>
                <input
                  id="fp-plan-life-exp"
                  type="number"
                  min={25}
                  max={120}
                  className="fp-input"
                  style={{ width: 64 }}
                  value={lifeExpectancy}
                  onChange={(e) => {
                    drawdownFormSeqRef.current += 1;
                    setLifeExpectancy(e.target.value);
                  }}
                />
              </label>
              <label htmlFor="fp-plan-spend" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">
                  Annual Spend{isVpwSelected ? ' (unused by VPW)' : ''}:
                </span>
                <input
                  id="fp-plan-spend"
                  type="number"
                  min={0}
                  step={annualSpendCurrency === 'JPY' ? 10000 : 1000}
                  className={`fp-input${isVpwSelected ? ' fp-input--muted' : ''}`}
                  style={{ width: 108 }}
                  aria-describedby={isVpwSelected ? vpwSpendNoteId : undefined}
                  value={annualSpend}
                  onChange={(e) => {
                    spendSyncSeqRef.current += 1;
                    setAnnualSpend(e.target.value);
                  }}
                />
              </label>
              <label htmlFor="fp-plan-spend-ccy" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">Spend Currency:</span>
                <select
                  id="fp-plan-spend-ccy"
                  className="fp-select"
                  value={annualSpendCurrency}
                  onChange={(e) => {
                    spendSyncSeqRef.current += 1;
                    setAnnualSpendCurrency(e.target.value as CurrencyCode);
                  }}
                >
                  {SUPPORTED_CURRENCIES.map((ccy) => (
                    <option key={ccy} value={ccy}>
                      {CURRENCY_META[ccy].label}
                    </option>
                  ))}
                </select>
              </label>
              <label htmlFor="fp-plan-strategy" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">Strategy:</span>
                <select
                  id="fp-plan-strategy"
                  className="fp-select"
                  aria-describedby={strategyDescId}
                  value={strategy}
                  onChange={(e) => {
                    openLinkSeqRef.current += 1;
                    setExplainerLinkError(null);
                    setStrategy(e.target.value as WithdrawalStrategyId);
                  }}
                >
                  <option value="guardrails">Guardrails (Guyton-Klinger)</option>
                  <option value="fixed_real">Fixed Real (Constant Inflation-Adjusted)</option>
                  <option value="vpw">VPW (Variable Percentage)</option>
                </select>
              </label>
              <label htmlFor="fp-plan-runs" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">Monte Carlo Runs:</span>
                <input
                  id="fp-plan-runs"
                  type="number"
                  min={100}
                  max={10000}
                  step={100}
                  className="fp-input"
                  style={{ width: 82 }}
                  value={runs}
                  onChange={(e) => {
                    drawdownFormSeqRef.current += 1;
                    setRuns(e.target.value);
                  }}
                />
              </label>
              <label htmlFor="fp-plan-fx-stress" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <span className="fp-kpi-sub">FX Stress (%):</span>
                <input
                  id="fp-plan-fx-stress"
                  type="number"
                  min={-50}
                  max={50}
                  step={5}
                  className="fp-input"
                  style={{ width: 68 }}
                  value={fxStressPct}
                  onChange={(e) => {
                    drawdownFormSeqRef.current += 1;
                    setFxStressPct(e.target.value);
                  }}
                />
              </label>
              <button type="submit" className="fp-btn fp-btn--primary" disabled={busy}>
                {busy ? 'Simulating...' : 'Run Simulation'}
              </button>
            </form>

            <div className="fp-strategy-explainer" data-testid="strategy-explainer">
              <div className="fp-strategy-explainer__header">
                <strong className="fp-strategy-explainer__title">
                  <Info size={13} aria-hidden="true" /> {activeStrategyGuide.title}
                </strong>
                {bridge.canOpenLinks && activeStrategyLinks.length > 0 && (
                  <div className="fp-strategy-explainer__links">
                    {activeStrategyLinks.map((link) => (
                      <button
                        key={link.url}
                        type="button"
                        className="fp-btn fp-btn--xs"
                        onClick={() => handleOpenExplainerLink(link.url)}
                      >
                        <ExternalLink size={11} aria-hidden="true" /> {link.label} ({link.source})
                      </button>
                    ))}
                  </div>
                )}
              </div>
              <p className="fp-strategy-explainer__body">
                <span id={strategyDescId}>{activeStrategyGuide.shortSummary}</span>{' '}
                <span className="fp-muted">{activeStrategyGuide.howItWorks}</span>
              </p>
              <p
                id={isVpwSelected ? vpwSpendNoteId : undefined}
                className={`fp-strategy-explainer__note${isVpwSelected ? ' fp-strategy-explainer__note--warn' : ''}`}
              >
                {activeStrategyGuide.annualSpendNote} <strong>Trade-off:</strong> {activeStrategyGuide.tradeoff}
              </p>
              {explainerLinkError && (
                <div role="alert" className="fp-alert fp-alert--danger">
                  {explainerLinkError}
                </div>
              )}
            </div>
          </>
        )}

        {actionError && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {actionError}
          </div>
        )}
      </div>

      {(activeWarnings.length > 0 || (isEmptyLivePortfolio && (onLoadDemo || onGoConnections))) && (
        <div className="fp-alert fp-alert--warn">
          <strong>
            <AlertTriangle size={13} aria-hidden="true" style={{ verticalAlign: 'middle' }} /> Planning
            Notes
          </strong>
          {activeWarnings.map((w, idx) => (
            <span key={`${idx}-${w}`} className="fp-muted">
              • {w}
            </span>
          ))}
          {isEmptyLivePortfolio && activeWarnings.length === 0 && (
            <span className="fp-muted">
              • Current investable portfolio is $0 in your Live Ledger; sync broker accounts in Connections
              or load the isolated Demo Dataset to explore a sample plan.
            </span>
          )}
          {isEmptyLivePortfolio && (onLoadDemo || onGoConnections) && (
            <div className="fp-form-row" style={{ marginTop: 8 }}>
              {onLoadDemo && (
                <button
                  type="button"
                  className="fp-btn fp-btn--primary"
                  data-testid="planning-load-demo-btn"
                  disabled={modeSwitching || busy}
                  aria-busy={modeSwitching}
                  onClick={() => void onLoadDemo()}
                >
                  {modeSwitching ? 'Loading Demo Dataset…' : 'Load Demo Dataset'}
                </button>
              )}
              {onGoConnections && (
                <button
                  type="button"
                  className="fp-btn"
                  data-testid="planning-open-connections-btn"
                  disabled={modeSwitching}
                  onClick={onGoConnections}
                >
                  Open Connections
                </button>
              )}
            </div>
          )}
        </div>
      )}

      {activeMode === 'accumulation' && (
        <>
          {!accumulation || !accSummary ? (
            <div className="fp-card">
              <p className="fp-muted" style={{ margin: 0 }}>
                Click Recalculate to run the Working Years Accumulation projection.
              </p>
            </div>
          ) : (
            <>
              <div className="fp-grid">
                <div className="fp-card">
                  <div className="fp-card-title">Current Investable</div>
                  <div className="fp-kpi-value">
                    {formatMoney(accSummary.current_investable_usd, currency, fx)}
                  </div>
                  <div className="fp-kpi-sub">
                    Surplus: {formatMoney(accSummary.monthly_surplus_usd, currency, fx)}/mo
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">FI Target (Net of Rental)</div>
                  <div className="fp-kpi-value">{formatMoney(accSummary.fi_target_usd, currency, fx)}</div>
                  <div className="fp-kpi-sub">
                    Spend {formatMoney(accSummary.annual_spend_usd, currency, fx)}/yr − Rental{' '}
                    {formatMoney(accSummary.rental_offset_annual_usd, currency, fx)}/yr
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Years to FI / FI Age</div>
                  <div
                    className="fp-kpi-value"
                    style={{
                      color:
                        accSummary.years_to_fi === null ? 'var(--fp-warning)' : 'var(--fp-success)',
                    }}
                  >
                    {accSummary.years_to_fi === 0
                      ? 'Reached'
                      : accSummary.years_to_fi === null
                        ? '> 50 yrs'
                        : `${accSummary.years_to_fi.toFixed(1)} yrs`}
                  </div>
                  <div className="fp-kpi-sub">
                    {accSummary.years_to_fi === 0
                      ? 'FI achieved'
                      : accSummary.years_to_fi === null
                        ? 'Outside 50y horizon'
                        : accSummary.fi_age !== null
                          ? `Projected FI Age ${Math.round(accSummary.fi_age)}`
                          : 'Within 50y horizon'}
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Coast-FI Target</div>
                  <div className="fp-kpi-value">
                    {formatMoney(accSummary.coast_fi_target_usd, currency, fx)}
                  </div>
                  <div className="fp-kpi-sub">
                    {accSummary.current_investable_usd >= accSummary.coast_fi_target_usd
                      ? 'Coast-FI Achieved'
                      : `Gap ${formatMoney(accSummary.coast_fi_target_usd - accSummary.current_investable_usd, currency, fx)}`}
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Emergency Fund</div>
                  <div className="fp-kpi-value">
                    {formatMoney(accSummary.emergency_fund_current_usd, currency, fx)}
                  </div>
                  <div className="fp-kpi-sub">
                    Target {formatMoney(accSummary.emergency_fund_target_usd, currency, fx)} •{' '}
                    {accSummary.emergency_fund_gap_usd > 0
                      ? `Gap ${formatMoney(accSummary.emergency_fund_gap_usd, currency, fx)}`
                      : 'Fully Funded'}
                  </div>
                </div>
              </div>

              <div className="fp-grid-2">
                <div className="fp-card">
                  <h3 className="fp-card-title">Monthly Surplus Savings Waterfall</h3>
                  {accumulation.waterfall.length === 0 ? (
                    <p className="fp-muted" style={{ margin: 0 }}>
                      Enter a positive monthly surplus to view the priority allocation waterfall.
                    </p>
                  ) : (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                      {accumulation.waterfall.map((w) => (
                        <div key={w.step}>
                          <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
                            <strong>{w.label}</strong>
                            <span className="fp-muted">
                              {formatMoney(w.monthly_usd, currency, fx)}/mo ({w.share_pct.toFixed(1)}%)
                            </span>
                          </div>
                          <div className="fp-bar-track" aria-hidden="true">
                            <div
                              className="fp-bar-fill"
                              style={{
                                width: `${w.share_pct > 0 ? Math.min(100, Math.max(2, w.share_pct)) : 0}%`,
                              }}
                            />
                          </div>
                          {w.note && <div className="fp-kpi-sub">{w.note}</div>}
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                <div className="fp-card">
                  <div className="fp-card-header">
                    <h3 className="fp-card-title">Mortgage Paydown vs. Invest Comparison</h3>
                    {accumulation.mortgage_vs_invest.mortgage_apr_pct !== null && (
                      <span className="fp-badge">
                        {accumulation.mortgage_vs_invest.mortgage_apr_pct.toFixed(2)}% APR
                      </span>
                    )}
                  </div>
                  {!accumulation.mortgage_vs_invest.property_name ? (
                    <p className="fp-muted" style={{ margin: 0 }}>
                      {accumulation.mortgage_vs_invest.recommendation ||
                        'No active mortgage detected for paydown vs. invest comparison.'}
                    </p>
                  ) : (
                    <>
                      <div className="fp-kpi-sub">
                        Target Mortgage: <strong>{accumulation.mortgage_vs_invest.property_name}</strong> • Extra{' '}
                        {formatMoney(accumulation.mortgage_vs_invest.extra_monthly_usd, currency, fx)}/mo
                      </div>
                      <div className="fp-grid">
                        <div className="fp-alert">
                          <span className="fp-kpi-sub">Interest Saved</span>
                          <strong>
                            {formatMoney(accumulation.mortgage_vs_invest.interest_saved_usd, currency, fx)}
                          </strong>
                          <span className="fp-kpi-sub">
                            {accumulation.mortgage_vs_invest.months_shaved} months shaved
                          </span>
                        </div>
                        <div className="fp-alert">
                          <span className="fp-kpi-sub">Projected Invest Value</span>
                          <strong>
                            {formatMoney(
                              accumulation.mortgage_vs_invest.projected_invest_value_usd,
                              currency,
                              fx,
                            )}
                          </strong>
                          <span className="fp-kpi-sub">
                            Net Adv:{' '}
                            {formatMoney(
                              accumulation.mortgage_vs_invest.net_invest_advantage_usd,
                              currency,
                              fx,
                            )}
                          </span>
                        </div>
                      </div>
                      <div className="fp-alert">
                        <strong>Recommendation:</strong>
                        <span className="fp-muted">{accumulation.mortgage_vs_invest.recommendation}</span>
                      </div>
                    </>
                  )}
                </div>
              </div>

              {accTrajectoryData.length >= 2 && (
                <div className="fp-card">
                  <h3 className="fp-card-title">FI Portfolio Trajectory ({currency})</h3>
                  <div style={{ width: '100%', height: 230 }}>
                    <ResponsiveContainer>
                      <AreaChart data={accTrajectoryData}>
                        <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                        <XAxis dataKey="label" tick={{ fontSize: 10 }} />
                        <YAxis tick={{ fontSize: 10 }} tickFormatter={currencyAxisTick} />
                        <Tooltip formatter={currencyTooltipFmt} itemSorter={keepSeriesOrder} />
                        <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                        <Area
                          type="monotone"
                          dataKey="Portfolio"
                          name="Projected Portfolio"
                          stroke="#0d9488"
                          fill="#0d9488"
                          fillOpacity={0.22}
                          strokeWidth={2}
                        />
                        <Area
                          type="monotone"
                          dataKey="FiTarget"
                          name="FI Target"
                          stroke="#64748b"
                          fill="#64748b"
                          fillOpacity={0.06}
                          strokeDasharray="4 3"
                        />
                      </AreaChart>
                    </ResponsiveContainer>
                  </div>
                </div>
              )}

              <div className="fp-card">
                <div className="fp-card-header">
                  <h3 className="fp-card-title">
                    RSU / Single-Stock Diversification Schedule ({accumulation.diversification_schedule.length})
                  </h3>
                  <span className="fp-badge fp-badge--readonly">Read-Only Tranche Plan</span>
                </div>

                {accumulation.diversification_schedule.length === 0 ? (
                  <p className="fp-muted" style={{ margin: 0 }}>
                    No single-stock positions currently exceed your concentration limit.
                  </p>
                ) : (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                    {accumulation.diversification_schedule.map((item) => (
                      <div key={item.ticker} className="fp-alert">
                        <div className="fp-card-header">
                          <span>
                            <code>{item.ticker}</code> <strong>{item.name}</strong>
                          </span>
                          <span className="fp-badge fp-badge--warn">
                            {item.current_weight_pct.toFixed(1)}% → {item.target_weight_pct.toFixed(1)}% (Excess{' '}
                            {formatMoney(item.excess_value_usd, currency, fx)})
                          </span>
                        </div>
                        <div className="fp-table-wrap">
                          <table className="fp-table">
                            <thead>
                              <tr>
                                <th>Year</th>
                                <th className="num">Planned Sale</th>
                                <th className="num">Est. LTCG Tax</th>
                                <th className="num">Post-Sale Weight</th>
                              </tr>
                            </thead>
                            <tbody>
                              {item.annual_tranches.map((tr) => (
                                <tr key={`${item.ticker}-${tr.year}`}>
                                  <td>
                                    <strong>{tr.year}</strong>
                                  </td>
                                  <td className="num">{formatMoney(tr.sell_usd, currency, fx)}</td>
                                  <td className="num">{formatMoney(tr.est_ltcg_tax_usd, currency, fx)}</td>
                                  <td className="num">{tr.post_weight_pct.toFixed(1)}%</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </>
      )}

      {activeMode === 'drawdown' && (
        <>
          {!drawdown || !ddSummary ? (
            <div className="fp-card">
              <p className="fp-muted" style={{ margin: 0 }}>
                Click Run Simulation to model your Retirement Drawdown Monte Carlo plan.
              </p>
            </div>
          ) : (
            <>
              <div className="fp-grid">
                <div className="fp-card">
                  <div className="fp-card-header">
                    <div className="fp-card-title">Success Probability</div>
                    <span className={`fp-badge ${successBadgeClass(ddSummary.success_probability_pct)}`}>
                      {successLabel(ddSummary.success_probability_pct)}
                    </span>
                  </div>
                  <div className="fp-kpi-value">{ddSummary.success_probability_pct.toFixed(1)}%</div>
                  <div className="fp-kpi-sub">
                    Portfolio &gt; 0 through age{' '}
                    {typeof drawdown.inputs?.life_expectancy === 'number' &&
                    Number.isFinite(drawdown.inputs.life_expectancy)
                      ? drawdown.inputs.life_expectancy
                      : filters.life_expectancy}
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Median Ending Balance (p50)</div>
                  <div className="fp-kpi-value">
                    {formatMoney(ddSummary.median_ending_balance_usd, currency, fx)}
                  </div>
                  <div className="fp-kpi-sub">
                    p90: {formatMoney(ddSummary.p90_ending_balance_usd, currency, fx)}
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">p10 Ending Balance</div>
                  <div
                    className="fp-kpi-value"
                    style={{
                      color: ddSummary.p10_ending_balance_usd > 0 ? 'var(--fp-success)' : 'var(--fp-danger)',
                    }}
                  >
                    {formatMoney(ddSummary.p10_ending_balance_usd, currency, fx)}
                  </div>
                  <div className="fp-kpi-sub">10th percentile adverse sequence</div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Initial Withdrawal Rate</div>
                  <div className="fp-kpi-value">
                    {ddSummary.initial_withdrawal_rate_pct !== null
                      ? `${ddSummary.initial_withdrawal_rate_pct.toFixed(2)}%`
                      : '—'}
                  </div>
                  <div className="fp-kpi-sub">
                    Start: {formatMoney(ddSummary.starting_portfolio_at_retirement_usd, currency, fx)}
                  </div>
                </div>

                <div className="fp-card">
                  <div className="fp-card-title">Stressed FX & Payoffs</div>
                  {(() => {
                    const spendCcy = isCurrencyCode(ddSummary.spend_fx_currency)
                      ? ddSummary.spend_fx_currency
                      : 'EUR';
                    const hasNonUsdSpendFx =
                      spendCcy !== 'USD' &&
                      typeof ddSummary.spend_fx_usd_stressed === 'number' &&
                      Number.isFinite(ddSummary.spend_fx_usd_stressed) &&
                      ddSummary.spend_fx_usd_stressed > 0;
                    const stressedLabel = hasNonUsdSpendFx
                      ? formatFxPairLabel(spendCcy, { [spendCcy]: ddSummary.spend_fx_usd_stressed as number })
                      : formatFxPairLabel('EUR', ddSummary.fx_usd_per_eur_stressed);
                    const payoffText = `${ddSummary.mortgage_payoff_events.length} mortgage payoff step-up${
                      ddSummary.mortgage_payoff_events.length === 1 ? '' : 's'
                    }`;
                    return (
                      <>
                        <div className="fp-kpi-value">{stressedLabel}</div>
                        <div className="fp-kpi-sub">
                          {!hasNonUsdSpendFx ? `EUR/USD non-USD flow stress • ${payoffText}` : payoffText}
                        </div>
                      </>
                    );
                  })()}
                </div>
              </div>

              {swrGuide && (
                <div className="fp-card" data-testid="drawdown-swr-guide">
                  <div className="fp-card-header">
                    <h3 className="fp-card-title">
                      Safe Withdrawal Rate Guide ({getWithdrawalStrategyGuide(renderedDrawdownStrategy).title})
                    </h3>
                    {drawdownParamsEdited && (
                      <span className="fp-badge fp-badge--warn">
                        Inputs edited — click Run Simulation to refresh
                      </span>
                    )}
                  </div>
                  {swrGuide.mode === 'dynamic_vpw' ? (
                    <div className="fp-swr-vpw-summary">
                      <p className="fp-muted" style={{ margin: 0 }}>
                        VPW recalculates withdrawals every year from your remaining portfolio and horizon rather than
                        testing a fixed Annual Spend for depletion.
                      </p>
                      <div className="fp-swr-grid">
                        <div className="fp-swr-tier">
                          <span className="fp-kpi-sub">Year-1 VPW Rate</span>
                          <strong className="fp-swr-tier__value">
                            {typeof swrGuide.vpw_initial_rate_pct === 'number' &&
                            Number.isFinite(swrGuide.vpw_initial_rate_pct)
                              ? `${swrGuide.vpw_initial_rate_pct.toFixed(2)}%`
                              : '—'}
                          </strong>
                          <span className="fp-kpi-sub">Of starting portfolio at retirement</span>
                        </div>
                        <div className="fp-swr-tier">
                          <span className="fp-kpi-sub">Projected Year-1 Portfolio Draw</span>
                          <strong className="fp-swr-tier__value">
                            {typeof swrGuide.vpw_year1_withdrawal_in_spend_ccy === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_withdrawal_in_spend_ccy)
                              ? `${formatSignedCurrency(swrGuide.vpw_year1_withdrawal_in_spend_ccy, swrGuideCurrency, 0)}/yr`
                              : typeof swrGuide.vpw_year1_withdrawal_usd === 'number' &&
                                  Number.isFinite(swrGuide.vpw_year1_withdrawal_usd)
                                ? `${formatMoney(swrGuide.vpw_year1_withdrawal_usd, currency, fx)}/yr`
                                : '—'}
                          </strong>
                          <span className="fp-kpi-sub">
                            {swrGuideCurrency !== currency &&
                            typeof swrGuide.vpw_year1_withdrawal_in_spend_ccy === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_withdrawal_in_spend_ccy) &&
                            typeof swrGuide.vpw_year1_withdrawal_usd === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_withdrawal_usd)
                              ? `≈ ${formatMoney(swrGuide.vpw_year1_withdrawal_usd, currency, fx)}/yr • Combined with rentals & pensions`
                              : 'Combined with rentals & pensions'}
                          </span>
                        </div>
                        <div className="fp-swr-tier">
                          <span className="fp-kpi-sub">Projected Year-1 Total Spend</span>
                          <strong className="fp-swr-tier__value">
                            {typeof swrGuide.vpw_year1_total_spend_in_spend_ccy === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_total_spend_in_spend_ccy)
                              ? `${formatSignedCurrency(swrGuide.vpw_year1_total_spend_in_spend_ccy, swrGuideCurrency, 0)}/yr`
                              : typeof swrGuide.vpw_year1_total_spend_usd === 'number' &&
                                  Number.isFinite(swrGuide.vpw_year1_total_spend_usd)
                                ? `${formatMoney(swrGuide.vpw_year1_total_spend_usd, currency, fx)}/yr`
                                : '—'}
                          </strong>
                          <span className="fp-kpi-sub">
                            {swrGuideCurrency !== currency &&
                            typeof swrGuide.vpw_year1_total_spend_in_spend_ccy === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_total_spend_in_spend_ccy) &&
                            typeof swrGuide.vpw_year1_total_spend_usd === 'number' &&
                            Number.isFinite(swrGuide.vpw_year1_total_spend_usd)
                              ? `≈ ${formatMoney(swrGuide.vpw_year1_total_spend_usd, currency, fx)}/yr • Portfolio draw + Year-1 offsets`
                              : 'Portfolio draw + Year-1 offsets'}
                          </span>
                        </div>
                      </div>
                    </div>
                  ) : (
                    <>
                      <p className="fp-kpi-sub" style={{ margin: 0 }}>
                        Maximum sustainable Annual Spend (including your rental payoffs, pensions, RMDs, and FX stress)
                        solved on the same Monte Carlo scenarios. Click <strong>Apply to Annual Spend</strong> to test a
                        tier.
                      </p>
                      <div className="fp-swr-grid">
                        {swrGuideTiers.map((tier) => {
                          const spendLabel =
                            tier.achievable &&
                            typeof tier.safe_annual_spend_in_spend_ccy === 'number' &&
                            Number.isFinite(tier.safe_annual_spend_in_spend_ccy)
                              ? `${formatSignedCurrency(tier.safe_annual_spend_in_spend_ccy, swrGuideCurrency, 0)}/yr`
                              : 'Not achievable';
                          const secondarySpend =
                            tier.achievable &&
                            typeof tier.safe_annual_spend_usd === 'number' &&
                            Number.isFinite(tier.safe_annual_spend_usd) &&
                            swrGuideCurrency !== currency
                              ? ` (≈ ${formatMoney(tier.safe_annual_spend_usd, currency, fx)}/yr)`
                              : '';
                          const isCurrentSpend =
                            !drawdownParamsEdited &&
                            tier.achievable &&
                            typeof tier.safe_annual_spend_in_spend_ccy === 'number' &&
                            Math.abs(renderedAnnualSpend - tier.safe_annual_spend_in_spend_ccy) < 0.5 &&
                            renderedAnnualSpendCurrency === swrGuideCurrency;
                          const applyButtonText = isCurrentSpend ? 'Applied' : 'Apply to Annual Spend';
                          return (
                            <div
                              key={tier.target_success_pct}
                              className="fp-swr-tier"
                              data-testid={`swr-tier-${tier.target_success_pct}`}
                            >
                              <div className="fp-swr-tier__top">
                                <strong>{tier.label}</strong>
                                <span
                                  className={`fp-badge ${
                                    tier.target_success_pct >= 90 ? 'fp-badge--ok' : 'fp-badge--warn'
                                  }`}
                                >
                                  {tier.target_success_pct}% target
                                </span>
                              </div>
                              <div className="fp-swr-tier__value">
                                {spendLabel}
                                {secondarySpend && <span className="fp-kpi-sub">{secondarySpend}</span>}
                              </div>
                              <div className="fp-kpi-sub">
                                {tier.achievable &&
                                typeof tier.safe_initial_withdrawal_rate_pct === 'number' &&
                                Number.isFinite(tier.safe_initial_withdrawal_rate_pct) ? (
                                  <>
                                    Initial WR:{' '}
                                    <strong>{tier.safe_initial_withdrawal_rate_pct.toFixed(2)}%</strong>
                                    {typeof tier.achieved_success_pct === 'number' &&
                                    Number.isFinite(tier.achieved_success_pct)
                                      ? ` • ${tier.achieved_success_pct.toFixed(1)}% success`
                                      : ''}
                                  </>
                                ) : (
                                  'Not achievable with current portfolio & cash flows'
                                )}
                              </div>
                              <button
                                type="button"
                                className={`fp-btn fp-btn--xs${isCurrentSpend ? ' fp-btn--primary' : ''}`}
                                disabled={busy || !tier.achievable || drawdownParamsEdited}
                                aria-label={`${applyButtonText} — ${tier.label} ${tier.target_success_pct}% safe annual spend`}
                                onClick={() => handleApplySafeSpend(tier, swrGuideCurrency)}
                              >
                                {applyButtonText}
                              </button>
                            </div>
                          );
                        })}
                      </div>
                    </>
                  )}
                </div>
              )}

              {ddSummary.mortgage_payoff_events.length > 0 && (
                <div className="fp-alert" aria-label="Mortgage Payoff Events">
                  <strong>Mortgage Payoff Cash-Flow Inflection Points:</strong>
                  <div className="fp-form-row">
                    {ddSummary.mortgage_payoff_events.map((ev, idx) => {
                      const isPrimary = ev.property_role.trim().toLowerCase() === 'primary_residence';
                      return (
                        <span
                          key={`${ev.property_name}-${ev.payoff_year}-${idx}`}
                          className={`fp-badge ${isPrimary ? 'fp-badge--readonly' : 'fp-badge--ok'}`}
                        >
                          {isPrimary
                            ? `${ev.property_name} (Primary Residence Paid Off ${ev.payoff_year} — Housing Debt Free: ${formatMoney(ev.annual_cashflow_stepup_usd, currency, fx)}/yr P&I)`
                            : `${ev.property_name} (${ev.payoff_year}): +${formatMoney(ev.annual_cashflow_stepup_usd, currency, fx)}/yr rental step-up`}
                        </span>
                      );
                    })}
                  </div>
                </div>
              )}

              <div className="fp-grid-2">
                <div className="fp-card">
                  <h3 className="fp-card-title">Monte Carlo Percentile Fan Chart ({currency})</h3>
                  {ddFanData.length < 2 ? (
                    <p className="fp-muted" style={{ margin: 0 }}>
                      Insufficient trajectory points for fan chart.
                    </p>
                  ) : (
                    <div style={{ width: '100%', height: 240 }}>
                      <ResponsiveContainer>
                        <AreaChart data={ddFanData}>
                          <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                          <XAxis dataKey="label" tick={{ fontSize: 10 }} />
                          <YAxis tick={{ fontSize: 10 }} tickFormatter={currencyAxisTick} />
                          <Tooltip formatter={currencyTooltipFmt} itemSorter={keepSeriesOrder} />
                          <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                          <Area
                            type="monotone"
                            dataKey="p90"
                            name="p90"
                            stroke="#0f766e"
                            fill="#0f766e"
                            fillOpacity={0.08}
                            strokeWidth={1.2}
                          />
                          <Area
                            type="monotone"
                            dataKey="p75"
                            name="p75"
                            stroke="#14b8a6"
                            fill="#14b8a6"
                            fillOpacity={0.12}
                            strokeWidth={1.3}
                          />
                          <Area
                            type="monotone"
                            dataKey="p50"
                            name="p50 (Median)"
                            stroke="#0d9488"
                            fill="#0d9488"
                            fillOpacity={0.18}
                            strokeWidth={2.4}
                          />
                          <Area
                            type="monotone"
                            dataKey="p25"
                            name="p25"
                            stroke="#f59e0b"
                            fill="#f59e0b"
                            fillOpacity={0.08}
                            strokeWidth={1.3}
                          />
                          <Area
                            type="monotone"
                            dataKey="p10"
                            name="p10"
                            stroke="#dc2626"
                            fill="#dc2626"
                            fillOpacity={0.06}
                            strokeDasharray="4 2"
                            strokeWidth={1.5}
                          />
                        </AreaChart>
                      </ResponsiveContainer>
                    </div>
                  )}
                </div>

                <div className="fp-card">
                  <h3 className="fp-card-title">Yearly Cash-Flow Bridge ({currency})</h3>
                  {ddBridgeData.length === 0 ? (
                    <p className="fp-muted" style={{ margin: 0 }}>
                      No cash-flow bridge points generated.
                    </p>
                  ) : (
                    <div style={{ width: '100%', height: 240 }}>
                      <ResponsiveContainer>
                        <BarChart data={ddBridgeData}>
                          <CartesianGrid strokeDasharray="3 3" opacity={0.25} />
                          <XAxis dataKey="label" tick={{ fontSize: 10 }} />
                          <YAxis tick={{ fontSize: 10 }} tickFormatter={currencyAxisTick} />
                          <Tooltip formatter={currencyTooltipFmt} itemSorter={keepSeriesOrder} />
                          <Legend wrapperStyle={{ fontSize: 11 }} itemSorter={keepSeriesOrder} />
                          <Bar dataKey="RentalNet" name="Rental Net" stackId="bridge" fill="#10b981" />
                          <Bar dataKey="Pensions" name="Pensions" stackId="bridge" fill="#3b82f6" />
                          <Bar
                            dataKey="PortfolioWithdrawal"
                            name="Portfolio Withdrawal"
                            stackId="bridge"
                            fill="#f59e0b"
                          />
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  )}
                </div>
              </div>

              <div className="fp-card">
                <h3 className="fp-card-title">Historical Sequence Stress Tests</h3>
                {drawdown.historical_stress.length === 0 ? (
                  <p className="fp-muted" style={{ margin: 0 }}>
                    No historical stress-test scenarios returned.
                  </p>
                ) : (
                  <div className="fp-table-wrap">
                    <table className="fp-table">
                      <thead>
                        <tr>
                          <th>Scenario</th>
                          <th className="num">Start Year</th>
                          <th>Outcome</th>
                          <th className="num">Ending Balance</th>
                          <th className="num">Minimum Balance</th>
                          <th className="num">Depletion Age</th>
                        </tr>
                      </thead>
                      <tbody>
                        {drawdown.historical_stress.map((row) => (
                          <tr key={`${row.scenario}-${row.start_year}`}>
                            <td>
                              <strong>{row.scenario}</strong>
                            </td>
                            <td className="num">{row.start_year}</td>
                            <td>
                              <span
                                className={`fp-badge ${
                                  row.survived ? 'fp-badge--ok' : 'fp-badge--danger'
                                }`}
                              >
                                {row.survived ? 'Survived' : 'Depleted'}
                              </span>
                            </td>
                            <td className="num">{formatMoney(row.ending_balance_usd, currency, fx)}</td>
                            <td className="num">{formatMoney(row.min_balance_usd, currency, fx)}</td>
                            <td className="num">{row.depletion_age ?? '—'}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </div>

              <div className="fp-card" data-testid="drawdown-yearly-card">
                <div className="fp-card-header fp-wrap">
                  <h3 id={yearlyTableHeadingId} className="fp-card-title">
                    Yearly Drawdown &amp; Tax Schedule ({currency})
                  </h3>
                  <div className="fp-form-row">
                    {assumptionsSummaryParts.length > 0 && (
                      <span className="fp-badge" data-testid="drawdown-assumptions-summary">
                        {assumptionsSummaryParts.join(' • ')}
                      </span>
                    )}
                    {onOpenSettings && (
                      <button
                        type="button"
                        className="fp-btn fp-btn--xs"
                        data-testid="drawdown-table-edit-assumptions-btn"
                        onClick={() => onOpenSettings('planning')}
                      >
                        <Settings size={12} aria-hidden="true" /> Edit Rental &amp; Tax Assumptions
                      </button>
                    )}
                  </div>
                </div>
                <p className="fp-kpi-sub" style={{ margin: 0 }}>
                  Median expected real-return projection by source. After-tax Annual Spend is grossed up so
                  withdrawals cover estimated taxes; Total Withdraw equals the sum of all six categories.
                </p>

                {yearlyRows.length === 0 ? (
                  <p className="fp-muted" style={{ margin: 0 }}>
                    No yearly drawdown schedule generated.
                  </p>
                ) : (
                  <div
                    tabIndex={0}
                    role="region"
                    aria-labelledby={yearlyTableHeadingId}
                    className="fp-drawdown-table-wrap"
                    data-testid="drawdown-yearly-table"
                  >
                    <table className="fp-table fp-drawdown-table">
                      <caption className="fp-sr-only">
                        Year-by-year retirement drawdown by source category and estimated capital gains and income taxes
                      </caption>
                      <thead>
                        <tr>
                          <th scope="col">Year</th>
                          <th scope="col" className="num">{drawdownColLabels.totalWithdraw}</th>
                          <th scope="col" className="num">{drawdownColLabels.taxable}</th>
                          <th scope="col" className="num">{drawdownColLabels.cash}</th>
                          <th
                            scope="col"
                            className="num"
                            title="Traditional IRA, 401(k), EU Private Pension, and Roth IRA withdrawals (including age-73 RMDs)"
                          >
                            {drawdownColLabels.privatePensions}
                          </th>
                          <th
                            scope="col"
                            className="num"
                            title="US Social Security and EU Government Pension benefits"
                          >
                            {drawdownColLabels.govtPension}
                          </th>
                          <th
                            scope="col"
                            className="num"
                            title="Stabilized net rental property cash flow after mortgage P&I, vacancy, maintenance, and CapEx reserves"
                          >
                            {drawdownColLabels.rentals}
                          </th>
                          <th
                            scope="col"
                            className="num"
                            title="Bonds, Private Notes, and Other non-retirement investment accounts"
                          >
                            {drawdownColLabels.otherInv}
                          </th>
                          <th
                            scope="col"
                            className="num"
                            title="Estimated capital gains tax on the realized gain portion of Taxable Brokerage and Other Investment withdrawals"
                          >
                            {drawdownColLabels.capGainsTax}
                          </th>
                          <th
                            scope="col"
                            className="num"
                            title="Estimated ordinary income tax on IRA/401(k) & RMD draws, EU private pensions, Govt pensions, and positive net rental income"
                          >
                            {drawdownColLabels.incomeTax}
                          </th>
                        </tr>
                      </thead>
                      <tbody>
                        {yearlyRows.map((r) => {
                          const rowNotes: string[] = [];
                          if (r.mortgagePayoffNote) rowNotes.push(r.mortgagePayoffNote);
                          if (r.rmd > 0.01) {
                            rowNotes.push(`IRS RMD: ${formatMoney(r.rmd, currency, fx)}`);
                          }
                          if (r.excessReinvested > 0.01) {
                            rowNotes.push(
                              `Surplus reinvested into Taxable: ${formatMoney(r.excessReinvested, currency, fx)}`,
                            );
                          }
                          return (
                            <tr key={r.year}>
                              <th scope="row" title={rowNotes.length > 0 ? rowNotes.join(' • ') : undefined}>
                                <span className="fp-drawdown-year-cell">
                                  <strong>{r.year}</strong>
                                  <span className="fp-muted">({r.age})</span>
                                  {r.mortgagePayoffNote && (
                                    <span className="fp-drawdown-tag fp-drawdown-tag--ok">Payoff</span>
                                  )}
                                  {r.rmd > 0.01 && (
                                    <span className="fp-drawdown-tag">RMD</span>
                                  )}
                                  {r.excessReinvested > 0.01 && (
                                    <span className="fp-drawdown-tag fp-drawdown-tag--info">+Reinv</span>
                                  )}
                                </span>
                              </th>
                              <td
                                className={amountCellClass(r.totalWithdraw, true)}
                                data-label={drawdownColLabels.totalWithdraw}
                              >
                                <strong>{formatMoney(r.totalWithdraw, currency, fx)}</strong>
                              </td>
                              <td
                                className={amountCellClass(r.taxable)}
                                data-label={drawdownColLabels.taxable}
                              >
                                {formatMoney(r.taxable, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.cash)}
                                data-label={drawdownColLabels.cash}
                              >
                                {formatMoney(r.cash, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.privatePensions)}
                                data-label={drawdownColLabels.privatePensions}
                              >
                                {formatMoney(r.privatePensions, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.govtPension)}
                                data-label={drawdownColLabels.govtPension}
                              >
                                {formatMoney(r.govtPension, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.rentals, true)}
                                data-label={drawdownColLabels.rentals}
                              >
                                {formatMoney(r.rentals, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.otherInv)}
                                data-label={drawdownColLabels.otherInv}
                              >
                                {formatMoney(r.otherInv, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.capGainsTax)}
                                data-label={drawdownColLabels.capGainsTax}
                              >
                                {formatMoney(r.capGainsTax, currency, fx)}
                              </td>
                              <td
                                className={amountCellClass(r.incomeTax)}
                                data-label={drawdownColLabels.incomeTax}
                              >
                                {formatMoney(r.incomeTax, currency, fx)}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                      <tfoot>
                        <tr>
                          <th scope="row">Total ({yearlyRows.length} yrs)</th>
                          <td
                            className={footerCellClass(yearlyTotals.totalWithdraw, true)}
                            data-label={drawdownColLabels.totalWithdraw}
                          >
                            <strong>{formatMoney(yearlyTotals.totalWithdraw, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.taxable}>
                            <strong>{formatMoney(yearlyTotals.taxable, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.cash}>
                            <strong>{formatMoney(yearlyTotals.cash, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.privatePensions}>
                            <strong>{formatMoney(yearlyTotals.privatePensions, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.govtPension}>
                            <strong>{formatMoney(yearlyTotals.govtPension, currency, fx)}</strong>
                          </td>
                          <td
                            className={footerCellClass(yearlyTotals.rentals, true)}
                            data-label={drawdownColLabels.rentals}
                          >
                            <strong>{formatMoney(yearlyTotals.rentals, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.otherInv}>
                            <strong>{formatMoney(yearlyTotals.otherInv, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.capGainsTax}>
                            <strong>{formatMoney(yearlyTotals.capGainsTax, currency, fx)}</strong>
                          </td>
                          <td className="num" data-label={drawdownColLabels.incomeTax}>
                            <strong>{formatMoney(yearlyTotals.incomeTax, currency, fx)}</strong>
                          </td>
                        </tr>
                      </tfoot>
                    </table>
                  </div>
                )}
              </div>
            </>
          )}
        </>
      )}

      <div className="fp-alert" role="note" aria-label="Planning Advisory Disclaimer">
        <span className="fp-muted">{activeDisclaimer}</span>
      </div>
    </>
  );
};
