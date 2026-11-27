import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  AccumulationPlanReport,
  DrawdownSimulationReport,
  PlanningTab,
  PlanningTabFilters,
} from '../components/PlanningTab';
import { RealEstateSummaryReport, RealEstateTab } from '../components/RealEstateTab';
import { HostBridge } from '../types';

const SAMPLE_REAL_ESTATE: RealEstateSummaryReport = {
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  summary: {
    total_real_estate_value_usd: 940000,
    total_mortgage_debt_usd: 420000,
    primary_residence_equity_usd: 320000,
    rental_equity_usd: 200000,
    rental_annual_noi_usd: 28800,
    rental_annual_debt_service_usd: 18000,
    rental_annual_net_cashflow_usd: 9600,
    portfolio_cap_rate_pct: 7.2,
    portfolio_roe_pct: 4.8,
    rental_count: 2,
    primary_residence_count: 1,
  },
  primary_residences: [
    {
      id: 'prop_primary',
      name: 'Demo Madrid Primary Home',
      property_role: 'primary_residence',
      country: 'ES',
      currency: 'EUR',
      estimated_value_local: 473684,
      estimated_value_usd: 540000,
      mortgage_balance_usd: 220000,
      equity_usd: 320000,
      ltv_pct: 40.7,
      annual_carrying_cost_usd: 15600,
      mortgages: [
        {
          id: 'mtg_primary',
          servicer: null,
          currency: 'EUR',
          principal_balance_local: 192982,
          principal_balance_usd: 220000,
          interest_rate_pct: 2.85,
          monthly_pi_local: 1140,
          monthly_pi_usd: 1300,
          maturity_date: '2041-06-01',
          projected_payoff_date: '2041-06-01',
          months_remaining: 175,
          total_interest_remaining_usd: 49200,
        },
      ],
      excluded_from_rental_noi: true,
    },
  ],
  rentals: [
    {
      id: 'prop_managed',
      name: 'Demo Austin Rental',
      property_role: 'managed_rental',
      property_manager: 'AppFolio PM',
      country: 'US',
      currency: 'USD',
      estimated_value_local: 260000,
      estimated_value_usd: 260000,
      mortgage_balance_usd: 140000,
      equity_usd: 120000,
      ltv_pct: 53.8,
      cashflow_basis: 'observed_statements',
      months_observed: 6,
      annual_gross_rent_usd: 28800,
      annual_operating_expenses_usd: 9600,
      annual_noi_usd: 19200,
      annual_capex_usd: 1200,
      annual_debt_service_usd: 12000,
      annual_net_cashflow_usd: 6000,
      cap_rate_pct: 7.38,
      cash_on_equity_roe_pct: 5.0,
      dscr: 1.6,
      mortgages: [
        {
          id: 'mtg_austin',
          servicer: 'Demo US Loan Servicing',
          currency: 'USD',
          principal_balance_local: 140000,
          principal_balance_usd: 140000,
          interest_rate_pct: 4.5,
          monthly_pi_local: 1000,
          monthly_pi_usd: 1000,
          maturity_date: '2043-09-01',
          projected_payoff_date: '2043-09-01',
          months_remaining: 202,
          total_interest_remaining_usd: 62000,
        },
      ],
      recent_statements: [
        {
          month: '2026-10',
          source: 'appfolio_pdf',
          gross_rent: 2400,
          noi: 1600,
          net_cashflow: 500,
          checksum_verified: true,
          source_document_id: 91,
          filename: '2026-10_Austin_AppFolio.pdf',
          source_url: 'https://drive.google.com/file/d/DEMO_APPFOLIO/view',
        },
      ],
    },
    {
      id: 'prop_self',
      name: 'Demo Valencia Flat',
      property_role: 'self_managed_rental',
      property_manager: null,
      country: 'ES',
      currency: 'EUR',
      estimated_value_local: 122807,
      estimated_value_usd: 140000,
      mortgage_balance_usd: 60000,
      equity_usd: 80000,
      ltv_pct: 42.9,
      cashflow_basis: 'estimated_targets',
      months_observed: 0,
      annual_gross_rent_usd: 13200,
      annual_operating_expenses_usd: 3600,
      annual_noi_usd: 9600,
      annual_capex_usd: 0,
      annual_debt_service_usd: 6000,
      annual_net_cashflow_usd: 3600,
      cap_rate_pct: 6.86,
      cash_on_equity_roe_pct: 4.5,
      dscr: 1.6,
      mortgages: [],
      recent_statements: [
        {
          // Backend stores recent_statements monetary fields in USD (€1,000 * 1.14 = $1,140)
          month: '2026-09',
          source: 'propertyware_pdf',
          gross_rent: 1140,
          noi: 912,
          net_cashflow: 342,
          checksum_verified: false,
          source_document_id: 92,
          filename: '2026-09_Valencia.pdf',
          source_url: null,
        },
      ],
    },
  ],
  warnings: ['Valencia rental currently uses estimated target cash flows.'],
  advisory_disclaimer: 'Real estate estimates only; verify payoff quotes and tax depreciation with a CPA.',
};

const DEFAULT_PLANNING_FILTERS: PlanningTabFilters = {
  mode: 'accumulation',
  monthly_surplus_usd: 4500,
  horizon_years: 10,
  extra_mortgage_usd: 500,
  retirement_age: 55,
  life_expectancy: 92,
  annual_spend_usd: 48000,
  annual_spend_eur: 24000,
  strategy: 'guardrails',
  runs: 2000,
  fx_stress_pct: 10,
};

const SAMPLE_ACCUMULATION: AccumulationPlanReport = {
  inputs: { fx_usd_per_eur: 1.14 },
  summary: {
    current_investable_usd: 750000,
    monthly_surplus_usd: 4500,
    annual_spend_usd: 75000,
    rental_offset_annual_usd: 9600,
    fi_target_usd: 1635000,
    coast_fi_target_usd: 720000,
    years_to_fi: 8.5,
    fi_age: 52,
    emergency_fund_target_usd: 37500,
    emergency_fund_current_usd: 50000,
    emergency_fund_gap_usd: 0,
  },
  waterfall: [
    {
      step: 'emergency_fund',
      label: 'Emergency Fund Top-Up',
      monthly_usd: 0,
      share_pct: 0,
      note: 'Emergency fund already funded',
    },
    {
      step: 'tax_advantaged',
      label: 'Tax-Advantaged Retirement Caps',
      monthly_usd: 2500,
      share_pct: 55.6,
      note: '401k + Roth / EU pension caps',
    },
    {
      step: 'taxable_index',
      label: 'Taxable Broad Index ETFs',
      monthly_usd: 1500,
      share_pct: 33.3,
      note: 'Low-turnover VOO / VEA core',
    },
    {
      step: 'extra_mortgage',
      label: 'Extra Mortgage Principal',
      monthly_usd: 500,
      share_pct: 11.1,
      note: 'Highest-APR loan paydown',
    },
  ],
  mortgage_vs_invest: {
    target_mortgage_id: 'mtg_austin',
    property_name: 'Demo Austin Rental',
    mortgage_apr_pct: 4.5,
    extra_monthly_usd: 500,
    interest_saved_usd: 18400,
    months_shaved: 38,
    projected_invest_value_usd: 89200,
    net_invest_advantage_usd: 11500,
    recommendation: 'Investing expected return exceeds 4.50% guaranteed mortgage APR over 10 years.',
  },
  diversification_schedule: [
    {
      ticker: 'ACME',
      name: 'Acme Tech Corp',
      current_weight_pct: 16.0,
      target_weight_pct: 10.0,
      excess_value_usd: 45000,
      annual_tranches: [
        { year: 2026, sell_usd: 22500, est_ltcg_tax_usd: 2025, post_weight_pct: 13.0 },
        { year: 2027, sell_usd: 22500, est_ltcg_tax_usd: 2025, post_weight_pct: 10.0 },
      ],
    },
  ],
  trajectory: [
    { year: 2026, age: 44, projected_portfolio_usd: 750000, fi_target_usd: 1635000, progress_pct: 45.9 },
    { year: 2031, age: 49, projected_portfolio_usd: 1290000, fi_target_usd: 1635000, progress_pct: 78.9 },
    { year: 2036, age: 54, projected_portfolio_usd: 1880000, fi_target_usd: 1635000, progress_pct: 115.0 },
  ],
  warnings: [],
  advisory_disclaimer: 'Accumulation model is for planning education only.',
};

const SAMPLE_DRAWDOWN: DrawdownSimulationReport = {
  inputs: { fx_usd_per_eur: 1.14, life_expectancy: 95 },
  summary: {
    success_probability_pct: 91.5,
    median_ending_balance_usd: 2150000,
    p10_ending_balance_usd: 480000,
    p90_ending_balance_usd: 4920000,
    starting_portfolio_at_retirement_usd: 1880000,
    initial_withdrawal_rate_pct: 3.65,
    fx_usd_per_eur_stressed: 1.254,
    mortgage_payoff_events: [
      {
        property_name: 'Demo Austin Rental',
        property_role: 'managed_rental',
        payoff_year: 2043,
        annual_cashflow_stepup_usd: 12000,
      },
      {
        property_name: 'Demo Madrid Primary Home',
        property_role: 'primary_residence',
        payoff_year: 2041,
        annual_cashflow_stepup_usd: 15600,
      },
    ],
  },
  trajectories: [
    { year: 2037, age: 55, p10_usd: 1600000, p25_usd: 1750000, p50_usd: 1880000, p75_usd: 2050000, p90_usd: 2250000 },
    { year: 2055, age: 73, p10_usd: 920000, p25_usd: 1450000, p50_usd: 2010000, p75_usd: 2900000, p90_usd: 3800000 },
    { year: 2074, age: 92, p10_usd: 480000, p25_usd: 1250000, p50_usd: 2150000, p75_usd: 3600000, p90_usd: 4920000 },
  ],
  cashflow_bridge: [
    {
      year: 2037,
      age: 55,
      total_spend_usd: 78096,
      rental_net_usd: 9600,
      pensions_usd: 0,
      rmd_usd: 0,
      portfolio_withdrawal_usd: 68496,
      mortgage_payoff_note: null,
    },
    {
      year: 2043,
      age: 61,
      total_spend_usd: 78096,
      rental_net_usd: 21600,
      pensions_usd: 0,
      rmd_usd: 0,
      portfolio_withdrawal_usd: 56496,
      mortgage_payoff_note: 'Demo Austin Rental mortgage paid off (+$12,000/yr)',
    },
  ],
  historical_stress: [
    {
      scenario: '1966 Stagflation',
      start_year: 1966,
      survived: true,
      ending_balance_usd: 610000,
      min_balance_usd: 420000,
      depletion_age: null,
    },
    {
      scenario: '2000 Dot-Com',
      start_year: 2000,
      survived: true,
      ending_balance_usd: 1320000,
      min_balance_usd: 950000,
      depletion_age: null,
    },
    {
      scenario: '2008 GFC',
      start_year: 2008,
      survived: true,
      ending_balance_usd: 1740000,
      min_balance_usd: 1120000,
      depletion_age: null,
    },
    {
      scenario: '2022 Bond/Equity Drawdown',
      start_year: 2022,
      survived: false,
      ending_balance_usd: 0,
      min_balance_usd: 0,
      depletion_age: 89,
    },
  ],
  warnings: ['FX stress +10% applied to EUR expenses and EU pension.'],
  advisory_disclaimer: 'Monte Carlo simulations are illustrative projections only.',
};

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

describe('RealEstateTab', () => {
  it('renders Primary Residence excluded badge, Rental Cap Rate/DSCR, observed_statements badge, USD-converted EUR rental statements, and Drive PDF openLink', async () => {
    const bridge = makeBridge();
    const { rerender } = render(
      <RealEstateTab realEstate={SAMPLE_REAL_ESTATE} currency="USD" bridge={bridge} />,
    );

    // Primary residence isolation badge, nullable servicer fallback, & payoff date
    expect(screen.getByText(/Primary Residence — Excluded from Rental NOI/i)).toBeInTheDocument();
    expect(screen.getByText('Demo Madrid Primary Home')).toBeInTheDocument();
    expect(screen.getByText('2041-06-01')).toBeInTheDocument();

    // Rental properties: Managed vs Self-Managed, observed_statements -> Owner Statements, Cap Rate, DSCR, Checksum OK & Mismatch
    expect(screen.getByText('Managed (AppFolio PM)')).toBeInTheDocument();
    expect(screen.getByText('Self-Managed')).toBeInTheDocument();
    expect(screen.getByText(/Owner Statements \(6m\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Portfolio Cap Rate: 7\.20%/i)).toBeInTheDocument();
    expect(screen.getAllByText('1.60x').length).toBe(2);
    expect(screen.getByText('Checksum OK')).toBeInTheDocument();
    expect(screen.getByText('Checksum Mismatch')).toBeInTheDocument();

    // Recent statements USD values display in USD ($1,140, $912, $342), NOT €1,140
    const valenciaRowUsd = screen.getByText('2026-09').closest('tr')!;
    expect(within(valenciaRowUsd).getByText('$1,140')).toBeInTheDocument();
    expect(within(valenciaRowUsd).getByText('$912')).toBeInTheDocument();
    expect(within(valenciaRowUsd).getByText('$342')).toBeInTheDocument();
    expect(within(valenciaRowUsd).queryByText('€1,140')).not.toBeInTheDocument();

    // Toggling display currency to EUR converts $1,140 / 1.14 -> €1,000 (and €800 NOI, €300 Net CF) cleanly
    rerender(<RealEstateTab realEstate={SAMPLE_REAL_ESTATE} currency="EUR" bridge={bridge} />);
    const valenciaRowEur = screen.getByText('2026-09').closest('tr')!;
    expect(within(valenciaRowEur).getByText('€1,000')).toBeInTheDocument();
    expect(within(valenciaRowEur).getByText('€800')).toBeInTheDocument();
    expect(within(valenciaRowEur).getByText('€300')).toBeInTheDocument();
    expect(within(valenciaRowEur).queryByText('€1,140')).not.toBeInTheDocument();

    // Clickable source PDF openLink
    fireEvent.click(screen.getByRole('button', { name: /2026-10_Austin_AppFolio\.pdf/i }));
    await waitFor(() => {
      expect(bridge.openLink).toHaveBeenCalledWith(
        'https://drive.google.com/file/d/DEMO_APPFOLIO/view',
      );
    });
  });

  it('hides chat button when canMessage is false and surfaces role="alert" when sendMessage rejects', async () => {
    const { rerender } = render(
      <RealEstateTab
        realEstate={SAMPLE_REAL_ESTATE}
        currency="USD"
        bridge={makeBridge({ canMessage: false, canOpenLinks: false })}
      />,
    );

    expect(screen.queryByRole('button', { name: /Discuss Real Estate in Chat/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /2026-10_Austin_AppFolio\.pdf/i })).not.toBeInTheDocument();

    const failingBridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat offline');
      }),
    });
    rerender(<RealEstateTab realEstate={SAMPLE_REAL_ESTATE} currency="USD" bridge={failingBridge} />);

    fireEvent.click(screen.getByRole('button', { name: /Discuss Real Estate in Chat/i }));
    await waitFor(() => {
      expect(failingBridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(failingBridge.sendMessage).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('alert')).toHaveTextContent(/Chat offline/i);
    });
  });
});

describe('PlanningTab', () => {
  it('renders Accumulation view, switches to Drawdown locally without redundant RPC when data is loaded, and distinguishes rental vs primary payoff badges', async () => {
    const onRecalculate = vi.fn(async () => {});
    const bridge = makeBridge();

    const { container } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={DEFAULT_PLANNING_FILTERS}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );

    // Accumulation view KPIs, Waterfall (including 0% width bar), Mortgage vs Invest, RSU Diversification
    expect(screen.getByText('8.5 yrs')).toBeInTheDocument();
    expect(screen.getByText('Coast-FI Achieved')).toBeInTheDocument();
    expect(screen.getByText('Tax-Advantaged Retirement Caps')).toBeInTheDocument();
    expect(screen.getByText('Acme Tech Corp')).toBeInTheDocument();
    const barFills = container.querySelectorAll('.fp-bar-fill');
    expect((barFills[0] as HTMLElement).style.width).toBe('0%');

    // Switch to Retirement Drawdown mode with already-loaded data and unmodified inputs -> ZERO redundant RPC!
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    expect(onRecalculate).not.toHaveBeenCalled();

    // Drawdown KPIs, drawdown.inputs.life_expectancy (95), Primary vs Rental payoff badges, Historical Stress table
    expect(screen.getByText('91.5%')).toBeInTheDocument();
    expect(screen.getByText('Strong')).toBeInTheDocument();
    expect(screen.getByText(/Portfolio > 0 through age 95/i)).toBeInTheDocument();
    expect(
      screen.getByText(/Demo Austin Rental \(2043\): \+\$12,000\/yr rental step-up/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Demo Madrid Primary Home \(Primary Residence Paid Off 2041 — Housing Debt Free/i),
    ).toBeInTheDocument();
    expect(screen.getByText('1966 Stagflation')).toBeInTheDocument();
    expect(screen.getByText('2008 GFC')).toBeInTheDocument();
    expect(screen.getByText('2022 Bond/Equity Drawdown')).toBeInTheDocument();
    expect(screen.getByText('Depleted')).toBeInTheDocument();
    expect(screen.getByText('89')).toBeInTheDocument();

    // Switch back to Accumulation, edit surplus, and click Recalculate -> invokes onRecalculate
    fireEvent.click(screen.getByRole('button', { name: /Working Years Accumulation/i }));
    fireEvent.change(screen.getByLabelText(/Monthly Surplus \(USD\)/i), { target: { value: '6000' } });
    fireEvent.click(screen.getByRole('button', { name: /^Recalculate$/i }));

    await waitFor(() => {
      expect(onRecalculate).toHaveBeenCalledTimes(1);
      expect(onRecalculate).toHaveBeenCalledWith(
        expect.objectContaining({
          mode: 'accumulation',
          monthly_surplus_usd: 6000,
        }),
      );
    });
  });

  it('distinguishes years_to_fi === 0 (Reached) from years_to_fi === null (> 50 yrs) in UI and chat context', async () => {
    const bridge = makeBridge();
    const unreachableAcc: AccumulationPlanReport = {
      ...SAMPLE_ACCUMULATION,
      summary: { ...SAMPLE_ACCUMULATION.summary, years_to_fi: null, fi_age: null },
    };
    const reachedAcc: AccumulationPlanReport = {
      ...SAMPLE_ACCUMULATION,
      summary: { ...SAMPLE_ACCUMULATION.summary, years_to_fi: 0, fi_age: 44 },
    };

    const { rerender } = render(
      <PlanningTab
        accumulation={unreachableAcc}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={DEFAULT_PLANNING_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('> 50 yrs')).toBeInTheDocument();
    expect(screen.getByText('Outside 50y horizon')).toBeInTheDocument();
    expect(screen.queryByText('Reached')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledWith(
        expect.stringContaining('> 50 yrs (outside 50y horizon)'),
      );
    });

    rerender(
      <PlanningTab
        accumulation={reachedAcc}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={DEFAULT_PLANNING_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('Reached')).toBeInTheDocument();
    expect(screen.getByText('FI achieved')).toBeInTheDocument();
  });

  it('fetches when switching to Drawdown if drawdown payload is not yet loaded', async () => {
    const onRecalculate = vi.fn(async () => {});
    render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={null}
        currency="USD"
        filters={DEFAULT_PLANNING_FILTERS}
        bridge={makeBridge()}
        onRecalculate={onRecalculate}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    await waitFor(() => {
      expect(onRecalculate).toHaveBeenCalledWith(expect.objectContaining({ mode: 'drawdown' }));
    });
  });

  it('hides Discuss Plan in Chat when canMessage is false and surfaces role="alert" when sendMessage rejects', async () => {
    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={makeBridge({ canMessage: false })}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.queryByRole('button', { name: /Discuss Plan in Chat/i })).not.toBeInTheDocument();

    const failingBridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Host cannot send message');
      }),
    });
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={failingBridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(failingBridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(failingBridge.sendMessage).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('alert')).toHaveTextContent(/Host cannot send message/i);
    });
  });

  it('surfaces inline validation alerts for out-of-range horizon (>50), empty inputs, and life expectancy <= retirement age', async () => {
    const onRecalculate = vi.fn(async () => {});
    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={DEFAULT_PLANNING_FILTERS}
        bridge={makeBridge()}
        onRecalculate={onRecalculate}
      />,
    );

    const horizonInput = screen.getByLabelText(/Horizon \(Years\)/i) as HTMLInputElement;
    expect(horizonInput.max).toBe('50');
    fireEvent.change(horizonInput, { target: { value: '55' } });
    fireEvent.click(screen.getByRole('button', { name: /^Recalculate$/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Horizon \(Years\) must be at most 50/i);
    });
    expect(onRecalculate).not.toHaveBeenCalled();

    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={makeBridge()}
        onRecalculate={onRecalculate}
      />,
    );

    fireEvent.change(screen.getByLabelText(/Retirement Age/i), { target: { value: '' } });
    fireEvent.click(screen.getByRole('button', { name: /Run Simulation/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Retirement Age is required/i);
    });

    fireEvent.change(screen.getByLabelText(/Retirement Age/i), { target: { value: '55' } });
    fireEvent.change(screen.getByLabelText(/Life Expectancy/i), { target: { value: '50' } });
    fireEvent.click(screen.getByRole('button', { name: /Run Simulation/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Life expectancy must be greater than retirement age/i,
      );
    });
    expect(onRecalculate).not.toHaveBeenCalled();
  });
});
