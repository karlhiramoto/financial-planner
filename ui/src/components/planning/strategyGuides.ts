import { isSafeHttpUrl } from '../../types';

export type WithdrawalStrategyId = 'guardrails' | 'fixed_real' | 'vpw';

export interface StrategyExplainerLink {
  label: string;
  source: string;
  url: string;
}

export interface WithdrawalStrategyGuide {
  id: WithdrawalStrategyId;
  title: string;
  shortSummary: string;
  howItWorks: string;
  annualSpendNote: string;
  tradeoff: string;
  links: readonly StrategyExplainerLink[];
}

export const WITHDRAWAL_STRATEGY_GUIDES: Record<WithdrawalStrategyId, WithdrawalStrategyGuide> = {
  guardrails: {
    id: 'guardrails',
    title: 'Guardrails (Guyton-Klinger)',
    shortSummary:
      'Adjusts retirement spending dynamically when your withdrawal rate drifts ±20% from its starting rate, allowing higher initial spending than a rigid fixed rule.',
    howItWorks:
      'Cuts spending by 10% (floor: 70% of base) if current withdrawal rate rises >20% above your initial rate; raises spending by 10% (ceiling: 130%) if it drops >20% below.',
    annualSpendNote:
      'Adjust Annual Spend to set your starting lifestyle and initial withdrawal rate — or apply a tier from the Safe Withdrawal Rate Guide below.',
    tradeoff: 'Higher starting spend and resilience to downturns, in exchange for occasional 10% belt-tightening.',
    links: [
      {
        label: 'Guyton-Klinger Guardrails Explained',
        source: 'Kitces',
        url: 'https://www.kitces.com/blog/guyton-klinger-guardrails-retirement-income-rules-risk-based/',
      },
      {
        label: 'Dynamic Withdrawal Methods',
        source: 'Bogleheads Wiki',
        url: 'https://www.bogleheads.org/wiki/Withdrawal_methods',
      },
    ],
  },
  fixed_real: {
    id: 'fixed_real',
    title: 'Fixed Real (Constant Inflation-Adjusted)',
    shortSummary:
      'Withdraws the same inflation-adjusted Annual Spend every year regardless of market swings — the classic "4% Rule" / Trinity Study approach.',
    howItWorks:
      'Each year draws Annual Spend minus rental net cash flow and pensions in real terms, never trimming spend during bear markets or raising it during booms.',
    annualSpendNote:
      'Adjust Annual Spend to test your constant real budget — or apply a tier from the Safe Withdrawal Rate Guide below.',
    tradeoff: 'Maximum income predictability, but highest sensitivity to early bear markets (sequence-of-returns risk).',
    links: [
      {
        label: 'Safe Withdrawal Rates',
        source: 'Bogleheads Wiki',
        url: 'https://www.bogleheads.org/wiki/Safe_withdrawal_rates',
      },
      {
        label: 'Trinity Study Overview',
        source: 'Wikipedia',
        url: 'https://en.wikipedia.org/wiki/Trinity_study',
      },
    ],
  },
  vpw: {
    id: 'vpw',
    title: 'VPW (Variable Percentage Withdrawal)',
    shortSummary:
      'Recalculates withdrawals each year as a rising percentage of your remaining portfolio based on years left and expected real return — designed not to run out.',
    howItWorks:
      'Uses a start-of-year annuity-due rate over remaining horizon (life expectancy − age + 2) plus rental and pension offsets.',
    annualSpendNote:
      'Annual Spend is not used by VPW — withdrawals adapt automatically to portfolio performance each year (see projected Year-1 spend below).',
    tradeoff: 'Virtually eliminates portfolio depletion risk, at the cost of year-to-year spending fluctuations.',
    links: [
      {
        label: 'Variable Percentage Withdrawal (VPW)',
        source: 'Bogleheads Wiki',
        url: 'https://www.bogleheads.org/wiki/Variable_percentage_withdrawal',
      },
      {
        label: 'Withdrawal Methods Comparison',
        source: 'Bogleheads Wiki',
        url: 'https://www.bogleheads.org/wiki/Withdrawal_methods',
      },
    ],
  },
};

export function getWithdrawalStrategyGuide(strategy: WithdrawalStrategyId): WithdrawalStrategyGuide {
  return WITHDRAWAL_STRATEGY_GUIDES[strategy] ?? WITHDRAWAL_STRATEGY_GUIDES.guardrails;
}

export function getSafeStrategyLinks(strategy: WithdrawalStrategyId): StrategyExplainerLink[] {
  return getWithdrawalStrategyGuide(strategy).links.filter((link) => isSafeHttpUrl(link.url));
}
