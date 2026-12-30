import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  AccumulationPlanReport,
  DrawdownSimulationReport,
  PlanningTab,
  PlanningTabFilters,
  parseOptionalFiniteNumber,
} from '../components/PlanningTab';
import {
  WITHDRAWAL_STRATEGY_GUIDES,
  WithdrawalStrategyId,
  getSafeStrategyLinks,
  getWithdrawalStrategyGuide,
} from '../components/planning/strategyGuides';
import { RealEstateSummaryReport, RealEstateTab } from '../components/RealEstateTab';
import { isSafeHttpUrl } from '../types';
import { legendLabels, makeBridge } from './fixtures';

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
          repairs: 250,
          noi: 1600,
          net_cashflow: 500,
          checksum_verified: true,
          source_document_id: 91,
          filename: '2026-10_Austin_AppFolio.pdf',
          source_url: 'https://drive.google.com/file/d/DEMO_APPFOLIO/view',
        },
        {
          month: '2026-08',
          source: 'appfolio_pdf',
          gross_rent: 2400,
          repairs: 0,
          noi: 1850,
          net_cashflow: 750,
          checksum_verified: null,
          source_document_id: 90,
          filename: '2026-08_Austin_AppFolio.pdf',
          source_url: null,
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
  annual_spend: 75000,
  annual_spend_currency: 'USD',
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
  inputs: {
    fx_usd_per_eur: 1.14,
    life_expectancy: 95,
    strategy: 'guardrails',
    rental_vacancy_rate_pct: 5,
    rental_maintenance_pct: 8,
    rental_capex_pct: 5,
    rental_management_fee_pct: 0,
    rental_real_growth_rate_pct: 0,
    effective_income_tax_rate_pct: 22,
    capital_gains_tax_rate_pct: 15,
    initial_taxable_gain_ratio_pct: 35,
  },
  summary: {
    success_probability_pct: 91.5,
    median_ending_balance_usd: 2150000,
    p10_ending_balance_usd: 480000,
    p90_ending_balance_usd: 4920000,
    starting_portfolio_at_retirement_usd: 1880000,
    initial_withdrawal_rate_pct: 3.65,
    fx_usd_per_eur_stressed: 1.254,
    lifetime_total_withdraw_usd: 182500,
    lifetime_estimated_cap_gains_tax_usd: 3200,
    lifetime_estimated_income_tax_usd: 12800,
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
  safe_withdrawal_guide: {
    mode: 'target_success',
    spend_currency: 'USD',
    tiers: [
      {
        label: 'Conservative',
        target_success_pct: 95,
        achievable: true,
        safe_annual_spend_usd: 72000,
        safe_annual_spend_in_spend_ccy: 72000,
        safe_initial_withdrawal_usd: 62400,
        safe_initial_withdrawal_rate_pct: 3.32,
        achieved_success_pct: 95.2,
      },
      {
        label: 'Balanced',
        target_success_pct: 90,
        achievable: true,
        safe_annual_spend_usd: 84000,
        safe_annual_spend_in_spend_ccy: 84000,
        safe_initial_withdrawal_usd: 74400,
        safe_initial_withdrawal_rate_pct: 3.96,
        achieved_success_pct: 90.4,
      },
      {
        label: 'Flexible',
        target_success_pct: 85,
        achievable: true,
        safe_annual_spend_usd: 94000,
        safe_annual_spend_in_spend_ccy: 94000,
        safe_initial_withdrawal_usd: 84400,
        safe_initial_withdrawal_rate_pct: 4.49,
        achieved_success_pct: 85.1,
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
      total_withdraw_usd: 82500,
      taxable_brokerage_usd: 42900,
      cash_usd: 25000,
      private_pensions_usd: 0,
      govt_pension_usd: 0,
      rental_properties_usd: 9600,
      other_investments_usd: 5000,
      estimated_cap_gains_tax_usd: 2292,
      estimated_income_tax_usd: 2112,
      excess_reinvested_usd: 0,
      ending_balance_usd: 1850000,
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
      total_withdraw_usd: 100000,
      taxable_brokerage_usd: 30000,
      cash_usd: 0,
      private_pensions_usd: 48400,
      govt_pension_usd: 0,
      rental_properties_usd: 21600,
      other_investments_usd: 0,
      estimated_cap_gains_tax_usd: 908,
      estimated_income_tax_usd: 10688,
      excess_reinvested_usd: 0,
      ending_balance_usd: 1920000,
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

  it('supports Period switching, Portals 1-to-many CRUD + Sync Statements, Property/Mortgage/HOA CRUD, Expense Breakdown, Annual History, Bank Cross-Check, and canEdit=false gating', async () => {
    const richRealEstate: RealEstateSummaryReport = {
      ...SAMPLE_REAL_ESTATE,
      period: 'TTM',
      available_years: [2026, 2025],
      portals: [
        {
          id: 'pm_pw_demo',
          name: 'Demo Multi-Home PM',
          portal_kind: 'property_manager',
          platform: 'propertyware',
          portal_url: 'https://app.propertyware.com/pw/index.html#/login/owner/demo_pm',
          country_group: 'US',
          require_vpn_match: true,
          parser_hint: 'propertyware_pdf',
          last_synced_at: '2026-11-20T12:00:00Z',
          last_sync_status: 'ok',
          notes: null,
          linked_property_ids: ['prop_managed', 'prop_self'],
          linked_property_names: ['Demo Austin Rental', 'Demo Valencia Flat'],
          linked_mortgage_ids: [],
        },
      ],
      rentals: [
        {
          ...SAMPLE_REAL_ESTATE.rentals[0],
          pm_portal_id: 'pm_pw_demo',
          pm_portal_name: 'Demo Multi-Home PM',
          hoa_name: 'Oakridge HOA',
          annual_mortgage_principal_usd: 4200,
          total_return_roe_pct: 8.5,
          expense_breakdown: {
            vacancy_loss_usd: 0,
            management_fee_usd: 2880,
            repairs_usd: 1200,
            taxes_insurance_usd: 4320,
            hoa_usd: 1200,
            utilities_other_usd: 0,
            capex_usd: 1200,
            debt_service_pi_usd: 12000,
          },
          cost_sources: {
            tax_insurance_basis: 'observed_escrow',
            hoa_basis: 'observed_ledger',
            debt_service_basis: 'observed_ledger',
          },
          annual_history: [
            {
              year: 2025,
              months_observed: 12,
              gross_rent_usd: 28800,
              management_fee_usd: 2880,
              repairs_usd: 1350,
              taxes_insurance_usd: 4320,
              hoa_usd: 1050,
              utilities_other_usd: 0,
              operating_expenses_usd: 9600,
              noi_usd: 19200,
              capex_usd: 1200,
              debt_service_usd: 12000,
              mortgage_interest_usd: 7800,
              mortgage_principal_usd: 4200,
              owner_draw_usd: 18000,
              net_cashflow_usd: 6000,
              cap_rate_pct: 7.38,
              roe_pct: 5.0,
              rates_use_current_value: false,
            },
            {
              year: 2024,
              months_observed: 5,
              gross_rent_usd: 12000,
              management_fee_usd: 0,
              repairs_usd: null,
              taxes_insurance_usd: 0,
              hoa_usd: 0,
              utilities_other_usd: 400,
              operating_expenses_usd: 400,
              noi_usd: 11600,
              capex_usd: 0,
              debt_service_usd: 5000,
              mortgage_interest_usd: 3250,
              mortgage_principal_usd: 1750,
              owner_draw_usd: 0,
              net_cashflow_usd: 6600,
              cap_rate_pct: 6.25,
              roe_pct: null,
              rates_use_current_value: true,
            },
          ],
          recent_ledger_entries: [
            {
              id: 501,
              mortgage_id: null,
              entry_date: '2026-10-05',
              period_month: '2026-10',
              entry_type: 'hoa_dues',
              currency: 'USD',
              amount_total: 100,
              amount_usd: 100,
              principal_amount: 0,
              interest_amount: 0,
              escrow_amount: 0,
              fee_amount: 0,
              ending_balance: null,
              payee: 'Oakridge HOA',
              description: 'Monthly Dues',
              source: 'hoa_csv',
              source_document_id: null,
              filename: null,
              source_url: null,
            },
          ],
          bank_reconciliation: {
            tagged_tx_count: 6,
            bank_rent_inflows_usd: 9000,
            pm_owner_draws_usd: 9000,
            draw_variance_usd: 0,
            bank_expense_outflows_usd: 600,
            ledger_outflows_usd: 600,
            outflow_variance_usd: 0,
            reconciled: true,
          },
        },
        SAMPLE_REAL_ESTATE.rentals[1],
      ],
    };

    const onChangePeriod = vi.fn(async () => {});
    const onDataUpdated = vi.fn();
    const callServerTool = vi.fn(async (_name: string) => ({
      status: 'saved',
      real_estate: richRealEstate,
    }));
    const bridge = makeBridge({ callServerTool });

    const { rerender } = render(
      <RealEstateTab
        realEstate={richRealEstate}
        currency="USD"
        bridge={bridge}
        period="TTM"
        canEdit={true}
        onChangePeriod={onChangePeriod}
        onDataUpdated={onDataUpdated}
      />,
    );

    // 1. Multi-property portal badge, Expense Breakdown, Bank Cross-Check, Annual History, and Ledger rendered
    expect(screen.getByText('2 properties')).toBeInTheDocument();
    expect(screen.getByText(/Observed Escrow/i)).toBeInTheDocument();
    expect(screen.getByText(/Bank Cross-Check OK/i)).toBeInTheDocument();
    const annualHistoryHeading = screen.getByText(/Annual History \(Schedule E Summary\)/i);
    expect(annualHistoryHeading).toBeInTheDocument();
    const annualHistoryTable = annualHistoryHeading.closest('.fp-table-wrap')!.querySelector('table')!;
    const annualHeaders = within(annualHistoryTable).getAllByRole('columnheader').map((th) => th.textContent);
    expect(annualHeaders).toEqual(['Year', 'Mo', 'Rent', 'OpEx', 'Maint', 'NOI', 'Cap Rate', 'Mtg Int', 'Net CF', 'ROE']);
    const annualCells = within(annualHistoryTable)
      .getAllByRole('row')[1]
      .querySelectorAll('td');
    expect(annualCells[4]).toHaveTextContent('$1,350');
    expect(annualCells[6]).toHaveTextContent('7.38%');
    expect(annualCells[9]).toHaveTextContent('5.00%');
    expect(annualCells[6].textContent).toBe('7.38%');
    // Unclassified repairs render as unknown, and rates based on today's value carry a footnote marker
    const estimatedCells = within(annualHistoryTable).getAllByRole('row')[2].querySelectorAll('td');
    expect(estimatedCells[4].textContent).toBe('—');
    expect(estimatedCells[6].textContent).toBe('6.25%*');
    expect(estimatedCells[9].textContent).toBe('—');
    expect(screen.getByText(/Cap Rate & ROE annualized/i)).toBeInTheDocument();
    expect(screen.getByText(/\* No valuation on record for that year/i)).toBeInTheDocument();
    expect(screen.getByText(/Maint incl\. in OpEx/i)).toBeInTheDocument();
    const monthlyMaintHeaders = screen.getAllByRole('columnheader', { name: 'Maint (USD)' });
    expect(monthlyMaintHeaders).toHaveLength(2);
    const managedMonthlyTable = monthlyMaintHeaders[0].closest('table')!;
    const managedHeaders = within(managedMonthlyTable).getAllByRole('columnheader').map((th) => th.textContent);
    expect(managedHeaders).toEqual(['Month', 'Rent (USD)', 'Maint (USD)', 'NOI (USD)', 'Net CF (USD)', 'Checksum / Source']);
    const managedRows = within(managedMonthlyTable).getAllByRole('row');
    expect(managedRows[1].querySelectorAll('td')[2]).toHaveTextContent('$250');
    expect(managedRows[2].querySelectorAll('td')[2]).toHaveTextContent('$0');
    const selfMonthlyTable = monthlyMaintHeaders[1].closest('table')!;
    expect(within(selfMonthlyTable).getAllByRole('row')[1].querySelectorAll('td')[2]).toHaveTextContent('—');
    expect(screen.getByText(/Mortgage, HOA & Direct Payment Ledger/i)).toBeInTheDocument();

    // 2. Period switcher invokes onChangePeriod('2025')
    fireEvent.click(screen.getByRole('button', { name: '2025' }));
    await waitFor(() => {
      expect(onChangePeriod).toHaveBeenCalledWith('2025');
    });

    // 3. Portal Sync Statements triggers human-in-the-loop chat prompt
    fireEvent.click(screen.getByRole('button', { name: /Sync Statements/i }));
    await waitFor(() => {
      expect(bridge.sendMessage).toHaveBeenCalledWith(expect.stringContaining('imports/manual/pm_pw_demo/'));
    });
    const portalSyncMsg = (bridge.sendMessage as ReturnType<typeof vi.fn>).mock.calls[0][0] as string;
    expect(portalSyncMsg.startsWith('/browser')).toBe(false);
    expect(portalSyncMsg).toContain('external browser window by default');

    // 4. Add Property form calls app_upsert_property
    fireEvent.click(screen.getByRole('button', { name: /Add Property/i }));
    const propForm = screen.getByRole('form', { name: /Add Property/i });
    fireEvent.change(within(propForm).getByLabelText(/Property Display Name/i), {
      target: { value: '303 Birch Ln' },
    });
    fireEvent.change(within(propForm).getByLabelText(/Estimated Value/i), {
      target: { value: '275000' },
    });
    fireEvent.change(within(propForm).getByLabelText(/Taxes & Insurance Paid By/i), {
      target: { value: 'escrow' },
    });
    fireEvent.click(within(propForm).getByRole('button', { name: /Create Property/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property',
        expect.objectContaining({
          currency: 'USD',
          period: 'TTM',
          payload: expect.objectContaining({
            id: '303_birch_ln',
            name: '303 Birch Ln',
            estimated_value: 275000,
            tax_insurance_paid_by: 'escrow',
          }),
        }),
      );
      expect(onDataUpdated).toHaveBeenCalled();
    });

    // 5. Add Portal form with linked properties calls app_upsert_property_portal
    fireEvent.click(screen.getByRole('button', { name: /Add Portal/i }));
    const portalForm = screen.getByRole('form', { name: /Add Real Estate Portal/i });
    fireEvent.change(within(portalForm).getByLabelText(/Portal Name/i), {
      target: { value: 'Demo AppFolio PM' },
    });
    fireEvent.change(within(portalForm).getByLabelText(/Portal Login URL/i), {
      target: { value: 'https://demo.appfolio.com/oportal/users/log_in' },
    });
    fireEvent.click(within(portalForm).getByLabelText('Demo Austin Rental'));
    fireEvent.click(within(portalForm).getByRole('button', { name: /Create Portal/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property_portal',
        expect.objectContaining({
          payload: expect.objectContaining({
            name: 'Demo AppFolio PM',
            linked_property_ids: ['prop_managed'],
          }),
        }),
      );
    });

    // 6. Add HOA / Expense entry form calls app_upsert_property_ledger_entry
    fireEvent.click(screen.getByRole('button', { name: /Add HOA or expense for Demo Austin Rental/i }));
    const ledgerForm = screen.getByRole('form', { name: /Add HOA or Property Expense Entry/i });
    fireEvent.change(within(ledgerForm).getByLabelText(/Total Amount/i), { target: { value: '150' } });
    fireEvent.change(within(ledgerForm).getByLabelText(/Payee/i), { target: { value: 'Oakridge HOA' } });
    fireEvent.click(within(ledgerForm).getByRole('button', { name: /Record Entry/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property_ledger_entry',
        expect.objectContaining({
          payload: expect.objectContaining({
            property_id: 'prop_managed',
            entry_type: 'hoa_dues',
            amount_total: 150,
            payee: 'Oakridge HOA',
          }),
        }),
      );
    });

    // 7. Inline 2-step delete ledger entry calls app_delete_property_ledger_entry (never window.confirm)
    fireEvent.click(screen.getByRole('button', { name: /Delete ledger entry 2026-10-05 hoa_dues/i }));
    fireEvent.click(screen.getByRole('button', { name: /^Confirm$/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_delete_property_ledger_entry',
        expect.objectContaining({ entry_id: 501 }),
      );
    });

    // 8. canEdit=false hides all write buttons cleanly across properties, portals, mortgages, and ledger
    rerender(
      <RealEstateTab
        realEstate={richRealEstate}
        currency="USD"
        bridge={bridge}
        period="TTM"
        canEdit={false}
      />,
    );
    expect(screen.queryByRole('button', { name: /Add Property/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Add Portal/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Edit property/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete property/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Edit portal/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete portal/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Edit mortgage/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete mortgage/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete ledger entry/i })).not.toBeInTheDocument();
  });

  describe('sold properties', () => {
    const SOLD_RE: RealEstateSummaryReport = {
      ...SAMPLE_REAL_ESTATE,
      sold_properties: [{ id: 'prop_oak', name: 'Demo Oak Rental', property_role: 'managed_rental' }],
    };

    it('marks a rental as sold without deleting it and offers that choice before a delete', async () => {
      const callServerTool = vi.fn(async () => ({ status: 'saved', real_estate: SOLD_RE }));
      const bridge = makeBridge({ callServerTool });
      render(<RealEstateTab realEstate={SAMPLE_REAL_ESTATE} currency="USD" bridge={bridge} canEdit={true} />);
      const rental = SAMPLE_REAL_ESTATE.rentals[0];

      fireEvent.click(screen.getByRole('button', { name: `Delete property ${rental.name}` }));
      expect(screen.getByText(/returns its linked bank transactions to personal spending/i)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /^Cancel$/i }));

      fireEvent.click(screen.getByRole('button', { name: `Mark ${rental.name} as sold` }));
      await waitFor(() => {
        expect(callServerTool).toHaveBeenCalledWith(
          'app_upsert_property',
          expect.objectContaining({ payload: { id: String(rental.id), active: false } }),
        );
      });
      expect(callServerTool).toHaveBeenCalledTimes(1);
      expect(await screen.findByText(`Marked '${rental.name}' as sold. Its history is kept.`)).toBeInTheDocument();
    });

    it('lists sold properties and reactivates one', async () => {
      const callServerTool = vi.fn(async () => ({ status: 'saved', real_estate: SAMPLE_REAL_ESTATE }));
      const bridge = makeBridge({ callServerTool });
      const { rerender } = render(
        <RealEstateTab realEstate={SOLD_RE} currency="USD" bridge={bridge} canEdit={true} />,
      );
      expect(screen.getByRole('heading', { name: 'Sold Properties (1)' })).toBeInTheDocument();

      fireEvent.click(screen.getByRole('button', { name: 'Reactivate Demo Oak Rental' }));
      await waitFor(() => {
        expect(callServerTool).toHaveBeenCalledWith(
          'app_upsert_property',
          expect.objectContaining({ payload: { id: 'prop_oak', active: true } }),
        );
      });

      rerender(<RealEstateTab realEstate={SOLD_RE} currency="USD" bridge={bridge} canEdit={false} />);
      expect(screen.getByText('Demo Oak Rental')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Reactivate Demo Oak Rental' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: /as sold$/i })).not.toBeInTheDocument();
    });

    it('refuses to add a property whose slug belongs to a sold one', () => {
      const callServerTool = vi.fn(async () => ({ status: 'saved' }));
      const reWithMultiWordSold: RealEstateSummaryReport = {
        ...SOLD_RE,
        sold_properties: [
          ...(SOLD_RE.sold_properties ?? []),
          { id: 'prop_oak_st', name: 'Demo Oak Street', property_role: 'managed_rental' },
        ],
      };
      render(
        <RealEstateTab
          realEstate={reWithMultiWordSold}
          currency="USD"
          bridge={makeBridge({ callServerTool })}
          canEdit={true}
        />,
      );
      fireEvent.click(screen.getByRole('button', { name: /Add Property/i }));
      const form = screen.getByRole('form', { name: /Add Property/i });
      fireEvent.change(within(form).getByLabelText(/Property Display Name/i), { target: { value: 'Oak again' } });
      fireEvent.change(within(form).getByLabelText(/Property Slug/i), { target: { value: 'prop_oak' } });
      fireEvent.submit(form);
      expect(screen.getByRole('alert')).toHaveTextContent(/already used by the sold property 'Demo Oak Rental'/i);
      expect(callServerTool).not.toHaveBeenCalled();

      // Spaces (including multiple spaces) and case normalize like the server before matching sold slugs
      fireEvent.change(within(form).getByLabelText(/Property Slug/i), { target: { value: '  PROP OAK  ' } });
      fireEvent.submit(form);
      expect(screen.getByRole('alert')).toHaveTextContent(/The slug 'prop_oak' is already used by the sold property 'Demo Oak Rental'/i);
      expect(callServerTool).not.toHaveBeenCalled();

      fireEvent.change(within(form).getByLabelText(/Property Slug/i), { target: { value: 'prop oak st' } });
      fireEvent.submit(form);
      expect(screen.getByRole('alert')).toHaveTextContent(/The slug 'prop_oak_st' is already used by the sold property 'Demo Oak Street'/i);
      expect(callServerTool).not.toHaveBeenCalled();

      // Blank slug auto-slugified from Display Name also collides with a sold property
      fireEvent.change(within(form).getByLabelText(/Property Display Name/i), { target: { value: 'Prop Oak' } });
      fireEvent.change(within(form).getByLabelText(/Property Slug/i), { target: { value: '' } });
      fireEvent.submit(form);
      expect(screen.getByRole('alert')).toHaveTextContent(/The slug 'prop_oak' is already used by the sold property 'Demo Oak Rental'/i);
      expect(callServerTool).not.toHaveBeenCalled();
    });

    it('lets the user save a Sale Date (disposed_date) directly from the Sold Properties card and resets stale draft on refresh', async () => {
      const callServerTool = vi.fn(async () => ({ status: 'saved', real_estate: SOLD_RE }));
      const { rerender } = render(
        <RealEstateTab
          realEstate={SOLD_RE}
          currency="USD"
          bridge={makeBridge({ callServerTool })}
          canEdit={true}
        />,
      );
      const saleInput = screen.getByLabelText(/Sale date for Demo Oak Rental/i, { selector: 'input' }) as HTMLInputElement;
      fireEvent.change(saleInput, { target: { value: '2024-06-15' } });
      fireEvent.click(screen.getByRole('button', { name: /Save sale date for Demo Oak Rental/i }));
      await waitFor(() =>
        expect(callServerTool).toHaveBeenCalledWith(
          'app_upsert_property',
          expect.objectContaining({
            payload: { id: 'prop_oak', disposed_date: '2024-06-15' },
          }),
        ),
      );

      // Re-rendering with refreshed server data (e.g., mode switch or external update) clears stale draft input
      fireEvent.change(saleInput, { target: { value: '2025-01-01' } });
      expect(saleInput.value).toBe('2025-01-01');
      rerender(
        <RealEstateTab
          realEstate={{
            ...SOLD_RE,
            sold_properties: [{ id: 'prop_oak', name: 'Demo Oak Rental', property_role: 'managed_rental', disposed_date: '2024-06-15' }],
          }}
          currency="USD"
          bridge={makeBridge({ callServerTool })}
          canEdit={true}
        />,
      );
      expect((screen.getByLabelText(/Sale date for Demo Oak Rental/i, { selector: 'input' }) as HTMLInputElement).value).toBe('2024-06-15');
    });
  });

  it('covers Edit/Delete Property, Portal, Mortgage, Mortgage-Payment ledger, Escape, client validation, Variance badge, Multi-Year chart, and Primary Escrow column', async () => {
    const callServerTool = vi.fn(async (toolName: string) => {
      if (toolName === 'app_upsert_mortgage') {
        return { status: 'saved', real_estate: multiYearRe };
      }
      if (toolName === 'app_delete_property') {
        throw new Error('Simulated delete failure');
      }
      return { status: 'ok', real_estate: multiYearRe };
    });
    const bridge = makeBridge({ callServerTool });

    const multiYearRe: RealEstateSummaryReport = {
      ...SAMPLE_REAL_ESTATE,
      period: '2025',
      available_years: [2026, 2025],
      portals: [
        {
          id: 'pm_pw_demo',
          name: 'Demo Regional PM',
          portal_kind: 'property_manager',
          platform: 'propertyware',
          portal_url: 'https://app.propertyware.com/pw/index.html#/login/owner/demo_pm',
          country_group: 'US',
          require_vpn_match: true,
          parser_hint: 'propertyware_pdf',
          last_synced_at: '2026-10-15T10:00:00Z',
          last_sync_status: 'ok',
          notes: null,
          linked_property_ids: ['prop_managed'],
          linked_property_names: ['Demo Austin Rental'],
          linked_mortgage_ids: [],
        },
      ],
      portfolio_annual_history: [
        {
          year: 2025,
          gross_rent_usd: 25000,
          operating_expenses_usd: 7500,
          noi_usd: 17500,
          capex_usd: 500,
          debt_service_usd: 12000,
          mortgage_interest_usd: 8200,
          mortgage_principal_usd: 3800,
          net_cashflow_usd: 5000,
        },
        {
          year: 2026,
          gross_rent_usd: 26400,
          operating_expenses_usd: 7800,
          noi_usd: 18600,
          capex_usd: 0,
          debt_service_usd: 12000,
          mortgage_interest_usd: 7900,
          mortgage_principal_usd: 4100,
          net_cashflow_usd: 6600,
        },
      ],
      primary_residences: [
        {
          ...SAMPLE_REAL_ESTATE.primary_residences[0],
          mortgages: [
            {
              ...SAMPLE_REAL_ESTATE.primary_residences[0].mortgages[0],
              monthly_escrow_local: 350,
              monthly_escrow_usd: 385,
            },
          ],
        },
      ],
      rentals: [
        {
          ...SAMPLE_REAL_ESTATE.rentals[0],
          bank_reconciliation: {
            tagged_tx_count: 2,
            bank_rent_inflows_usd: 1800,
            pm_owner_draws_usd: 2000,
            draw_variance_usd: -200,
            bank_expense_outflows_usd: 0,
            ledger_outflows_usd: 0,
            outflow_variance_usd: null,
            reconciled: false,
          },
        },
      ],
    };

    const { container } = render(
      <RealEstateTab
        realEstate={multiYearRe}
        currency="USD"
        bridge={bridge}
        period="2025"
        canEdit={true}
      />,
    );

    // Legend matches the left-to-right bar order, not Recharts 3's alphabetical default
    expect(legendLabels(container)).toEqual(['Rent', 'NOI', 'Net CF']);

    // Multi-Year chart, Bank Variance badge, non-TTM annualized KPI label, and Primary Escrow column all render
    expect(screen.getByText(/Multi-Year Rental Portfolio Performance \(USD\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Bank Cross-Check Variance/i)).toBeInTheDocument();
    expect(screen.getByText(/Rental Annual NOI & Cap Rate \(2025 annualized\)/i)).toBeInTheDocument();
    expect(screen.getByText(/\$385\/mo/i)).toBeInTheDocument();

    // 1. Edit Portal -> Primary Residence MUST NOT appear under PM portal Linked Properties, unsafe URL blocked client-side
    fireEvent.click(screen.getByRole('button', { name: /Edit portal Demo Regional PM/i }));
    const editPortalForm = screen.getByRole('form', { name: /Edit Real Estate Portal/i });
    expect(within(editPortalForm).queryByLabelText('Demo Madrid Primary Home')).not.toBeInTheDocument();
    fireEvent.change(within(editPortalForm).getByLabelText(/Portal Login URL/i), {
      target: { value: 'javascript:alert(1)' },
    });
    fireEvent.click(within(editPortalForm).getByRole('button', { name: /Save Portal/i }));
    expect(screen.getByRole('alert')).toHaveTextContent(/valid http:\/\/ or https:\/\/ URL/i);
    expect(callServerTool).not.toHaveBeenCalled();

    // Escape closes the open portal form cleanly
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByRole('form', { name: /Edit Real Estate Portal/i })).not.toBeInTheDocument();

    // 2. Delete Portal (2-step inline)
    fireEvent.click(screen.getByRole('button', { name: /Delete portal Demo Regional PM/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm Delete/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_delete_property_portal',
        expect.objectContaining({ portal_id: 'pm_pw_demo' }),
      );
    });

    // 3. Edit Property -> switching role to primary_residence clears rental fields & submits
    fireEvent.click(screen.getByRole('button', { name: /Edit property Demo Austin Rental/i }));
    const editPropForm = screen.getByRole('form', { name: /Edit Property/i });
    fireEvent.change(within(editPropForm).getByLabelText(/Property Display Name/i), {
      target: { value: 'Demo Austin Primary' },
    });
    fireEvent.change(within(editPropForm).getByLabelText(/Property Role/i), {
      target: { value: 'primary_residence' },
    });
    expect(within(editPropForm).queryByLabelText(/Property Manager Portal/i)).not.toBeInTheDocument();
    expect(within(editPropForm).queryByLabelText(/Monthly Rent Target/i)).not.toBeInTheDocument();
    fireEvent.click(within(editPropForm).getByRole('button', { name: /Save Property/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property',
        expect.objectContaining({
          payload: expect.objectContaining({
            id: 'prop_managed',
            name: 'Demo Austin Primary',
            property_role: 'primary_residence',
            pm_portal_id: null,
            property_manager: null,
            monthly_rent_target: 0,
          }),
        }),
      );
    });

    // 4. Add & Edit & Delete Mortgage
    fireEvent.click(screen.getByRole('button', { name: /Add mortgage for Demo Austin Rental/i }));
    const addMtgForm = screen.getByRole('form', { name: /Add Mortgage/i });
    fireEvent.change(within(addMtgForm).getByLabelText(/Mortgage Servicer/i), { target: { value: 'New Servicer' } });
    fireEvent.change(within(addMtgForm).getByLabelText(/Principal Balance/i), { target: { value: '120000' } });
    fireEvent.change(within(addMtgForm).getByLabelText(/Interest Rate APR %/i), { target: { value: '5.5' } });
    fireEvent.change(within(addMtgForm).getByLabelText(/Monthly P&I/i), { target: { value: '820' } });
    fireEvent.click(within(addMtgForm).getByRole('button', { name: /Save Mortgage/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_mortgage',
        expect.objectContaining({
          payload: expect.objectContaining({
            property_id: 'prop_managed',
            servicer: 'New Servicer',
            principal_balance: 120000,
          }),
        }),
      );
    });

    fireEvent.click(screen.getByRole('button', { name: /Edit mortgage Demo US Loan Servicing/i }));
    const editMtgForm = screen.getByRole('form', { name: /Edit Mortgage/i });
    fireEvent.click(within(editMtgForm).getByRole('button', { name: /Save Mortgage/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_mortgage',
        expect.objectContaining({
          payload: expect.objectContaining({ id: 'mtg_austin' }),
        }),
      );
    });

    fireEvent.click(screen.getByRole('button', { name: /Delete mortgage Demo US Loan Servicing/i }));
    fireEvent.click(screen.getByRole('button', { name: /^Confirm$/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_delete_mortgage',
        expect.objectContaining({ mortgage_id: 'mtg_austin' }),
      );
    });

    // 5. Mortgage payment ledger entry with P/I/Escrow split & visible Currency field
    fireEvent.click(screen.getByRole('button', { name: /Add HOA or expense for Demo Austin Rental/i }));
    const ledForm = screen.getByRole('form', { name: /Add HOA or Property Expense Entry/i });
    fireEvent.change(within(ledForm).getByLabelText(/Entry Type/i), { target: { value: 'mortgage_payment' } });
    fireEvent.change(within(ledForm).getByLabelText(/Entry Currency/i), { target: { value: 'USD' } });
    fireEvent.change(within(ledForm).getByLabelText(/Total Amount/i), { target: { value: '1400' } });
    fireEvent.change(within(ledForm).getByLabelText(/Principal Amount/i), { target: { value: '400' } });
    fireEvent.change(within(ledForm).getByLabelText(/Interest Amount/i), { target: { value: '650' } });
    fireEvent.change(within(ledForm).getByLabelText(/Escrow Amount/i), { target: { value: '350' } });
    fireEvent.click(within(ledForm).getByRole('button', { name: /Record Entry/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property_ledger_entry',
        expect.objectContaining({
          payload: expect.objectContaining({
            entry_type: 'mortgage_payment',
            currency: 'USD',
            amount_total: 1400,
            principal_amount: 400,
            interest_amount: 650,
            escrow_amount: 350,
          }),
        }),
      );
    });

    // 6. Delete Property error surfaces cleanly in role="alert"
    fireEvent.click(screen.getByRole('button', { name: /Delete property Demo Austin Rental/i }));
    fireEvent.click(screen.getByRole('button', { name: /Confirm Delete/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Simulated delete failure/i);
    });
  });

  it('keeps focus on custom slug inputs while typing and clears hidden mortgage split fields when switching ledger entry type', async () => {
    const callServerTool = vi.fn(async () => ({ real_estate: SAMPLE_REAL_ESTATE }));
    const bridge = makeBridge({ callServerTool });

    render(<RealEstateTab realEstate={SAMPLE_REAL_ESTATE} currency="USD" bridge={bridge} />);

    // 1. Property Slug input must retain focus across multiple edits (no focus-stealing useEffect)
    fireEvent.click(screen.getByRole('button', { name: /^Add Property$/i }));
    const propForm = screen.getByRole('form', { name: /Add Property/i });
    const propSlug = within(propForm).getByLabelText(/Property Slug/i);
    propSlug.focus();
    expect(document.activeElement).toBe(propSlug);
    fireEvent.change(propSlug, { target: { value: 'p' } });
    expect(document.activeElement).toBe(propSlug);
    fireEvent.change(propSlug, { target: { value: 'prop_custom_1' } });
    expect(document.activeElement).toBe(propSlug);

    // 2. Portal Slug input must retain focus across multiple edits too
    fireEvent.click(screen.getByRole('button', { name: /^Add Portal$/i }));
    const portalForm = screen.getByRole('form', { name: /Add Real Estate Portal/i });
    const portalSlug = within(portalForm).getByLabelText(/Portal Slug/i);
    portalSlug.focus();
    expect(document.activeElement).toBe(portalSlug);
    fireEvent.change(portalSlug, { target: { value: 'pm' } });
    expect(document.activeElement).toBe(portalSlug);
    fireEvent.change(portalSlug, { target: { value: 'pm_custom_2' } });
    expect(document.activeElement).toBe(portalSlug);
    fireEvent.keyDown(window, { key: 'Escape' });

    // 3. Switching ledger entry_type from mortgage_payment -> hoa_dues clears hidden mortgage split fields
    fireEvent.click(screen.getByRole('button', { name: /Add HOA or expense for Demo Austin Rental/i }));
    const ledForm = screen.getByRole('form', { name: /Add HOA or Property Expense Entry/i });
    fireEvent.change(within(ledForm).getByLabelText(/Entry Type/i), { target: { value: 'mortgage_payment' } });
    fireEvent.change(within(ledForm).getByLabelText(/Principal Amount/i), { target: { value: '350' } });
    fireEvent.change(within(ledForm).getByLabelText(/Interest Amount/i), { target: { value: '550' } });
    fireEvent.change(within(ledForm).getByLabelText(/Escrow Amount/i), { target: { value: '200' } });
    // Now switch back to hoa_dues and record $180 -> split fields MUST be zeroed out and mortgage_id null
    fireEvent.change(within(ledForm).getByLabelText(/Entry Type/i), { target: { value: 'hoa_dues' } });
    fireEvent.change(within(ledForm).getByLabelText(/Total Amount/i), { target: { value: '180' } });
    fireEvent.click(within(ledForm).getByRole('button', { name: /Record Entry/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_upsert_property_ledger_entry',
        expect.objectContaining({
          payload: expect.objectContaining({
            entry_type: 'hoa_dues',
            mortgage_id: null,
            amount_total: 180,
            principal_amount: 0,
            interest_amount: 0,
            escrow_amount: 0,
            fee_amount: 0,
          }),
        }),
      );
    });
  });

  it('auto-selects sole mortgage on mortgage_payment, ignores Escape inside SyncStatusDrawer, clears period error on refresh, and closes forms when canEdit flips false', async () => {
    const callServerTool = vi.fn(async () => ({ real_estate: SAMPLE_REAL_ESTATE }));
    const onChangePeriod = vi.fn(async () => {
      throw new Error('Period timeout');
    });
    const bridge = makeBridge({ callServerTool });

    const { rerender } = render(
      <div>
        <div data-testid="sync-status-drawer">
          <button type="button">Drawer Close</button>
        </div>
        <RealEstateTab
          realEstate={SAMPLE_REAL_ESTATE}
          currency="USD"
          bridge={bridge}
          canEdit={true}
          onChangePeriod={onChangePeriod}
        />
      </div>,
    );

    // 1. Auto-selects sole mortgage when switching to mortgage_payment
    fireEvent.click(screen.getByRole('button', { name: /Add HOA or expense for Demo Austin Rental/i }));
    const ledForm = screen.getByRole('form', { name: /Add HOA or Property Expense Entry/i });
    fireEvent.change(within(ledForm).getByLabelText(/Entry Type/i), { target: { value: 'mortgage_payment' } });
    expect((within(ledForm).getByLabelText(/Linked Mortgage/i) as HTMLSelectElement).value).toBe('mtg_austin');

    // 2. Escape pressed inside SyncStatusDrawer MUST NOT close RealEstateTab's open form
    const drawerBtn = screen.getByRole('button', { name: /Drawer Close/i });
    fireEvent.keyDown(drawerBtn, { key: 'Escape', bubbles: true });
    expect(screen.getByRole('form', { name: /Add HOA or Property Expense Entry/i })).toBeInTheDocument();

    // 3. Period error clears automatically when a fresh realEstate prop arrives
    fireEvent.click(screen.getByRole('button', { name: /^ALL$/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Period timeout/i);
    });
    rerender(
      <div>
        <div data-testid="sync-status-drawer">
          <button type="button">Drawer Close</button>
        </div>
        <RealEstateTab
          realEstate={{ ...SAMPLE_REAL_ESTATE }}
          currency="USD"
          bridge={bridge}
          canEdit={true}
          onChangePeriod={onChangePeriod}
        />
      </div>,
    );
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // 4. Flipping canEdit -> false closes open forms immediately
    rerender(
      <div>
        <div data-testid="sync-status-drawer">
          <button type="button">Drawer Close</button>
        </div>
        <RealEstateTab
          realEstate={SAMPLE_REAL_ESTATE}
          currency="USD"
          bridge={bridge}
          canEdit={false}
          onChangePeriod={onChangePeriod}
        />
      </div>,
    );
    expect(screen.queryByRole('form', { name: /Add HOA or Property Expense Entry/i })).not.toBeInTheDocument();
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
    expect(legendLabels(container)).toEqual(['Projected Portfolio', 'FI Target']);

    // Switch to Retirement Drawdown mode with already-loaded data and unmodified inputs -> ZERO redundant RPC!
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    expect(onRecalculate).not.toHaveBeenCalled();

    // Drawdown KPIs, drawdown.inputs.life_expectancy (95), Primary vs Rental payoff badges, Historical Stress table
    expect(screen.getByText('91.5%')).toBeInTheDocument();
    expect(screen.getByText('Strong')).toBeInTheDocument();
    expect(screen.getByText(/Portfolio > 0 through age 95/i)).toBeInTheDocument();
    // Fan chart legend runs top band to bottom band, then the bridge chart in stacking order
    expect(legendLabels(container)).toEqual([
      'p90',
      'p75',
      'p50 (Median)',
      'p25',
      'p10',
      'Rental Net',
      'Pensions',
      'Portfolio Withdrawal',
    ]);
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

  it('submits unified Annual Spend + Spend Currency (JPY/CHF/GBP) and formats JPY amounts without decimals', async () => {
    const onRecalculate = vi.fn(async () => {});
    const jpyDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      fx_rates_usd: { USD: 1, EUR: 1.1, GBP: 1.28, CHF: 1.13, JPY: 1 / 150 },
      summary: {
        ...SAMPLE_DRAWDOWN.summary,
        spend_fx_currency: 'JPY',
        spend_fx_usd_rate: 1 / 150,
        spend_fx_usd_stressed: (1 / 150) * 1.1,
      },
    };
    render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={jpyDrawdown}
        currency="JPY"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          annual_spend: 9_000_000,
          annual_spend_currency: 'JPY',
        }}
        bridge={makeBridge()}
        onRecalculate={onRecalculate}
      />,
    );

    expect(screen.getByText(/USD\/JPY 136\.36/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/Annual Spend:/i)).toHaveValue(9_000_000);
    expect(screen.getByLabelText(/Spend Currency:/i)).toHaveValue('JPY');

    fireEvent.change(screen.getByLabelText(/Annual Spend:/i), { target: { value: '85000' } });
    fireEvent.change(screen.getByLabelText(/Spend Currency:/i), { target: { value: 'CHF' } });
    fireEvent.click(screen.getByRole('button', { name: /Run Simulation/i }));

    await waitFor(() => {
      expect(onRecalculate).toHaveBeenCalledWith(
        expect.objectContaining({
          mode: 'drawdown',
          annual_spend: 85000,
          annual_spend_currency: 'CHF',
        }),
      );
    });

    // When spend_fx_currency is USD, subtitle clarifies that EUR/USD is the non-USD flow stress rate
    const usdSpendDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      summary: { ...SAMPLE_DRAWDOWN.summary, spend_fx_currency: 'USD' },
    };
    const { unmount } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={usdSpendDrawdown}
        currency="JPY"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', annual_spend_currency: 'USD' }}
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );
    expect(screen.getByText(/EUR\/USD non-USD flow stress/i)).toBeInTheDocument();
    unmount();
  });

  it('updates live strategy description & explainer links via bridge.openLink, drops stale openLink errors on strategy change, and hides links when canOpenLinks is false', async () => {
    const onRecalculate = vi.fn(async () => {});
    const bridge = makeBridge({ canOpenLinks: true });

    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'guardrails', life_expectancy: 95 }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );

    const strategySelect = screen.getByLabelText(/^Strategy:/i) as HTMLSelectElement;
    const descId = strategySelect.getAttribute('aria-describedby');
    expect(descId).toBeTruthy();
    expect(document.getElementById(descId!)).toHaveTextContent(/withdrawal rate drifts ±20%/i);

    const spendInput = screen.getByLabelText(/^Annual Spend:/i) as HTMLInputElement;
    expect(spendInput).not.toHaveAttribute('aria-describedby');

    const explainer = screen.getByTestId('strategy-explainer');
    expect(explainer).toHaveTextContent(/Guardrails \(Guyton-Klinger\)/i);
    expect(explainer).toHaveTextContent(/Cuts spending by 10%/i);

    const kitcesBtn = screen.getByRole('button', { name: /Guyton-Klinger Guardrails Explained/i });
    fireEvent.click(kitcesBtn);
    await waitFor(() => {
      expect(bridge.openLink).toHaveBeenCalledWith(
        'https://www.kitces.com/blog/guyton-klinger-guardrails-retirement-income-rules-risk-based/',
      );
    });

    // Switch to Fixed Real -> updates immediately with zero RPC and updates aria-describedby target
    fireEvent.change(strategySelect, { target: { value: 'fixed_real' } });
    expect(onRecalculate).not.toHaveBeenCalled();
    expect(document.getElementById(descId!)).toHaveTextContent(/4% Rule/i);
    expect(explainer).toHaveTextContent(/Fixed Real/i);
    expect(screen.getByRole('button', { name: /Trinity Study Overview/i })).toBeInTheDocument();

    // Switch to VPW -> warns that Annual Spend is unused by VPW, attaches aria-describedby + warning note class
    fireEvent.change(strategySelect, { target: { value: 'vpw' } });
    const vpwSpendInput = screen.getByLabelText(/Annual Spend \(unused by VPW\):/i) as HTMLInputElement;
    expect(vpwSpendInput).toHaveClass('fp-input--muted');
    const vpwNoteId = vpwSpendInput.getAttribute('aria-describedby');
    expect(vpwNoteId).toBeTruthy();
    const vpwNoteEl = document.getElementById(vpwNoteId!);
    expect(vpwNoteEl).toHaveTextContent(/Annual Spend is not used by VPW/i);
    expect(vpwNoteEl).toHaveClass('fp-strategy-explainer__note--warn');

    const vpwLinkBtn = screen.getByRole('button', { name: /Variable Percentage Withdrawal \(VPW\)/i });
    fireEvent.click(vpwLinkBtn);
    await waitFor(() => {
      expect(bridge.openLink).toHaveBeenCalledWith(
        'https://www.bogleheads.org/wiki/Variable_percentage_withdrawal',
      );
    });

    // Switch back to Guardrails and verify openLink rejection surfaces inline alert AND clears on strategy switch
    fireEvent.change(strategySelect, { target: { value: 'guardrails' } });
    let rejectSlowLink!: (err: Error) => void;
    const slowLinkPromise = new Promise<void>((_, reject) => {
      rejectSlowLink = reject;
    });
    const failingBridge = makeBridge({
      canOpenLinks: true,
      openLink: vi
        .fn()
        .mockRejectedValueOnce(new Error('Link blocked by host'))
        .mockImplementationOnce(() => slowLinkPromise),
    });
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'guardrails' }}
        bridge={failingBridge}
        onRecalculate={onRecalculate}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Guyton-Klinger Guardrails Explained/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Link blocked by host/i);
    });

    // Trigger a slow openLink, switch strategy before it rejects -> old error clears AND late rejection is dropped
    fireEvent.click(screen.getByRole('button', { name: /Dynamic Withdrawal Methods/i }));
    fireEvent.change(strategySelect, { target: { value: 'fixed_real' } });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    await act(async () => {
      rejectSlowLink(new Error('Stale guardrails failure'));
      await Promise.resolve();
    });
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();

    // canOpenLinks=false hides external link buttons while preserving the inline description
    fireEvent.change(strategySelect, { target: { value: 'guardrails' } });
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'guardrails' }}
        bridge={makeBridge({ canOpenLinks: false })}
        onRecalculate={onRecalculate}
      />,
    );
    expect(screen.getByTestId('strategy-explainer')).toHaveTextContent(/Guardrails \(Guyton-Klinger\)/i);
    expect(screen.queryByRole('button', { name: /Guyton-Klinger Guardrails Explained/i })).not.toBeInTheDocument();

    // Strategy guide helper guards: all links are safe HTTPS, unsafe schemes filtered, unknown strategy falls back
    for (const strat of ['guardrails', 'fixed_real', 'vpw'] as const) {
      expect(WITHDRAWAL_STRATEGY_GUIDES[strat].links.every((l) => isSafeHttpUrl(l.url))).toBe(true);
      expect(getSafeStrategyLinks(strat).length).toBe(WITHDRAWAL_STRATEGY_GUIDES[strat].links.length);
    }
    expect(getWithdrawalStrategyGuide('unknown_strategy' as WithdrawalStrategyId).id).toBe('guardrails');
    const origLinks = WITHDRAWAL_STRATEGY_GUIDES.vpw.links;
    try {
      (WITHDRAWAL_STRATEGY_GUIDES.vpw as { links: typeof origLinks }).links = [
        ...origLinks,
        { label: 'Bad', source: 'Evil', url: 'javascript:alert(1)' },
      ];
      expect(getSafeStrategyLinks('vpw').every((l) => l.url !== 'javascript:alert(1)')).toBe(true);
    } finally {
      (WITHDRAWAL_STRATEGY_GUIDES.vpw as { links: typeof origLinks }).links = origLinks;
    }
  });

  it('renders Safe Withdrawal Rate Guide tiers, guards double-click & rejection rollback, keeps Apply enabled on spend-only edits, supports Applied/unachievable/secondary-currency/VPW & chat context', async () => {
    let resolvePending!: () => void;
    const onRecalculate = vi
      .fn<(...args: [PlanningTabFilters]) => Promise<void>>()
      .mockImplementationOnce(
        () =>
          new Promise<void>((resolve) => {
            resolvePending = resolve;
          }),
      )
      .mockRejectedValueOnce(new Error('Monte Carlo failed'));
    const bridge = makeBridge();

    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'guardrails', life_expectancy: 95 }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );

    const swrCard = screen.getByTestId('drawdown-swr-guide');
    expect(swrCard).toHaveTextContent(/\$72,000\/yr/);
    expect(swrCard).toHaveTextContent(/\$84,000\/yr/);
    expect(swrCard).toHaveTextContent(/\$94,000\/yr/);
    expect(swrCard).toHaveTextContent(/3\.96%/);

    // Editing ONLY Annual Spend must NOT mark SWR guide stale or disable Apply (SWR is spend-invariant)
    fireEvent.change(screen.getByLabelText(/^Annual Spend:/i), { target: { value: '79000' } });
    expect(swrCard).not.toHaveTextContent(/Inputs edited — click Run Simulation to refresh/i);
    const apply90Btn = screen.getByRole('button', {
      name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i,
    });
    expect(apply90Btn).toBeEnabled();

    // Synchronous double-click inside single act -> busyRef ensures only 1 onRecalculate call
    act(() => {
      fireEvent.click(apply90Btn);
      fireEvent.click(apply90Btn);
    });
    expect(onRecalculate).toHaveBeenCalledTimes(1);
    expect(onRecalculate).toHaveBeenCalledWith(
      expect.objectContaining({
        mode: 'drawdown',
        annual_spend: 84000,
        annual_spend_currency: 'USD',
        strategy: 'guardrails',
      }),
    );
    await act(async () => {
      resolvePending();
      await Promise.resolve();
    });
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(84000);

    // Rejection on Apply -> surfaces alert, reverts annualSpend to prior value ('84000'), unlocks retry
    const apply95Btn = screen.getByRole('button', {
      name: /^Apply to Annual Spend — Conservative 95% safe annual spend$/i,
    });
    fireEvent.click(apply95Btn);
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not apply safe withdrawal spend: Monte Carlo failed/i);
    });
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(84000);
    expect(apply95Btn).toBeEnabled();

    // Rerender with matching applied spend (84000) -> button shows "Applied" + fp-btn--primary + WCAG 2.5.3 label
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, annual_spend: 84000, annual_spend_currency: 'USD' },
        }}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          annual_spend: 84000,
        }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    const applied90Btn = screen.getByRole('button', {
      name: /^Applied — Balanced 90% safe annual spend$/i,
    });
    expect(applied90Btn).toHaveClass('fp-btn--primary');
    expect(applied90Btn).toHaveTextContent('Applied');

    // Chat context includes 90% Safe Spend note
    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledWith(
        expect.stringContaining('90% Safe Spend $84,000/yr (3.96% WR)'),
      );
    });

    // Editing a non-spend parameter (Strategy) keeps SWR card heading anchored to simulated strategy & disables Apply
    fireEvent.change(screen.getByLabelText(/^Strategy:/i), { target: { value: 'fixed_real' } });
    expect(swrCard).toHaveTextContent(/Safe Withdrawal Rate Guide \(Guardrails \(Guyton-Klinger\)\)/i);
    expect(swrCard).toHaveTextContent(/Inputs edited — click Run Simulation to refresh/i);
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();

    // Unachievable tiers + secondary display currency (EUR display vs USD spend_currency)
    fireEvent.change(screen.getByLabelText(/^Strategy:/i), { target: { value: 'guardrails' } });
    const mixedDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      safe_withdrawal_guide: {
        mode: 'target_success',
        spend_currency: 'USD',
        tiers: [
          {
            label: 'Conservative',
            target_success_pct: 95,
            achievable: false,
            safe_annual_spend_usd: null,
            safe_annual_spend_in_spend_ccy: null,
            safe_initial_withdrawal_usd: null,
            safe_initial_withdrawal_rate_pct: null,
            achieved_success_pct: null,
          },
          SAMPLE_DRAWDOWN.safe_withdrawal_guide!.tiers[1],
          SAMPLE_DRAWDOWN.safe_withdrawal_guide!.tiers[2],
        ],
      },
    };
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={mixedDrawdown}
        currency="EUR"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          annual_spend: 75000,
        }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    const tier95 = screen.getByTestId('swr-tier-95');
    expect(tier95).toHaveTextContent(/Not achievable with current portfolio & cash flows/i);
    expect(within(tier95).getByRole('button')).toBeDisabled();
    // Secondary EUR equivalent shown alongside USD spend_currency
    expect(screen.getByTestId('swr-tier-90')).toHaveTextContent(/≈ €/);

    // Dynamic VPW guide mode renders Year-1 rate, stressed-FX Portfolio Draw & Total Spend (with EUR secondary) + chat context
    const vpwBridge = makeBridge();
    const vpwDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      inputs: { ...SAMPLE_DRAWDOWN.inputs, strategy: 'vpw' },
      summary: { ...SAMPLE_DRAWDOWN.summary, initial_withdrawal_rate_pct: 5.42 },
      safe_withdrawal_guide: {
        mode: 'dynamic_vpw',
        spend_currency: 'USD',
        vpw_initial_rate_pct: 5.42,
        vpw_year1_withdrawal_usd: 101896,
        vpw_year1_withdrawal_in_spend_ccy: 101896,
        vpw_year1_total_spend_usd: 111496,
        vpw_year1_total_spend_in_spend_ccy: 111496,
        tiers: [],
      },
    };
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={vpwDrawdown}
        currency="EUR"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'vpw' }}
        bridge={vpwBridge}
        onRecalculate={onRecalculate}
      />,
    );
    const vpwCard = screen.getByTestId('drawdown-swr-guide');
    expect(vpwCard).toHaveTextContent(/Year-1 VPW Rate/i);
    expect(vpwCard).toHaveTextContent(/5\.42%/);
    expect(vpwCard).toHaveTextContent(/\$101,896\/yr/);
    expect(vpwCard).toHaveTextContent(/\$111,496\/yr/);
    expect(vpwCard).toHaveTextContent(/≈ €/);

    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(vpwBridge.updateModelContext).toHaveBeenCalledWith(expect.stringContaining('VPW Yr-1 5.42%'));
    });

    // Synchronous double-click on Discuss Plan in Chat exercises busyChatRef lock
    let resolveChat!: () => void;
    const slowChatBridge = makeBridge({
      sendMessage: vi.fn(
        () =>
          new Promise<void>((resolve) => {
            resolveChat = resolve;
          }),
      ),
    });
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={vpwDrawdown}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'vpw' }}
        bridge={slowChatBridge}
        onRecalculate={onRecalculate}
      />,
    );
    const discussBtn = screen.getByRole('button', { name: /Discuss Plan in Chat/i });
    act(() => {
      fireEvent.click(discussBtn);
      fireEvent.click(discussBtn);
    });
    await waitFor(() => {
      expect(slowChatBridge.updateModelContext).toHaveBeenCalledTimes(1);
    });
    await act(async () => {
      resolveChat();
      await Promise.resolve();
    });
    expect(slowChatBridge.sendMessage).toHaveBeenCalledTimes(1);

    // Stale drawdown strategy/currency mismatch disables Apply even when local inputs match filters
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, strategy: 'fixed_real' },
        }}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown', strategy: 'guardrails' }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();

    // Stale drawdown.inputs numeric mismatch (e.g. retirement_age 55 in drawdown vs 62 in filters) disables Apply
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, retirement_age: 55, life_expectancy: 95 },
        }}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          retirement_age: 62,
          life_expectancy: 95,
        }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();

    // Superseded Apply settling after external filters update (e.g. Settings save) must NOT clobber newer spend
    let resolveSuperseded!: (val: boolean) => void;
    const supersededRecalc = vi
      .fn<() => Promise<boolean>>()
      .mockImplementationOnce(
        () =>
          new Promise<boolean>((resolve) => {
            resolveSuperseded = resolve;
          }),
      );
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          annual_spend: 75000,
        }}
        bridge={bridge}
        onRecalculate={supersededRecalc}
      />,
    );
    fireEvent.click(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    );
    // Simulate SettingsDialog updating filters to 110000 EUR while Apply is still in flight
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          annual_spend: 110000,
          annual_spend_currency: 'EUR',
        }}
        bridge={bridge}
        onRecalculate={supersededRecalc}
      />,
    );
    await act(async () => {
      resolveSuperseded(false);
      await Promise.resolve();
    });
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(110000);
    expect(screen.getByLabelText(/^Spend Currency:/i)).toHaveValue('EUR');

    // Manual user edits to #fp-plan-spend and #fp-plan-spend-ccy while Apply is in-flight bump spendSyncSeqRef
    // so a rejected/superseded Apply does NOT clobber the user's manual edits
    let rejectInFlight!: (err: Error) => void;
    const inFlightRecalc = vi.fn(
      () =>
        new Promise<boolean>((_, reject) => {
          rejectInFlight = reject;
        }),
    );
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          annual_spend: 75000,
          annual_spend_currency: 'USD',
        }}
        bridge={bridge}
        onRecalculate={inFlightRecalc}
      />,
    );
    fireEvent.click(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    );
    fireEvent.change(screen.getByLabelText(/^Annual Spend:/i), { target: { value: '98765' } });
    fireEvent.change(screen.getByLabelText(/^Spend Currency:/i), { target: { value: 'GBP' } });
    await act(async () => {
      rejectInFlight(new Error('Stale apply failure'));
      await Promise.resolve();
    });
    expect(screen.getByLabelText(/^Annual Spend:/i)).toHaveValue(98765);
    expect(screen.getByLabelText(/^Spend Currency:/i)).toHaveValue('GBP');

    // Half-cent rounding tolerance (covering IEEE-754 drift in both directions: |2.345 - 2.34| > 0.005
    // and |0.075 - 0.08| > 0.005) must NOT falsely stick SWR Guide in stale state, while a real 0.01
    // mismatch (2.35 vs 2.34) MUST mark stale and disable Apply.
    for (const [filterFx, roundedDdFx] of [
      [2.345, 2.34],
      [0.075, 0.08],
    ] as const) {
      rerender(
        <PlanningTab
          accumulation={SAMPLE_ACCUMULATION}
          drawdown={{
            ...SAMPLE_DRAWDOWN,
            inputs: { ...SAMPLE_DRAWDOWN.inputs, life_expectancy: 95, fx_stress_pct: roundedDdFx },
          }}
          currency="USD"
          filters={{
            ...DEFAULT_PLANNING_FILTERS,
            mode: 'drawdown',
            strategy: 'guardrails',
            life_expectancy: 95,
            fx_stress_pct: filterFx,
          }}
          bridge={bridge}
          onRecalculate={onRecalculate}
        />,
      );
      expect(screen.getByTestId('drawdown-swr-guide')).not.toHaveTextContent(
        /Inputs edited — click Run Simulation to refresh/i,
      );
      expect(
        screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
      ).toBeEnabled();
    }

    // Real FX stress drift strictly above 0.005 + 1e-9 (2.35 vs 2.34) MUST mark SWR Guide stale & disable Apply
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, life_expectancy: 95, fx_stress_pct: 2.34 },
        }}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          fx_stress_pct: 2.35,
        }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();

    // parseOptionalFiniteNumber must reject blank/non-finite strings (guarding Number("") === 0) and clamp -0 -> +0
    expect(parseOptionalFiniteNumber('')).toBeNull();
    expect(parseOptionalFiniteNumber('   ')).toBeNull();
    expect(parseOptionalFiniteNumber('NaN')).toBeNull();
    expect(parseOptionalFiniteNumber('Infinity')).toBeNull();
    expect(parseOptionalFiniteNumber('-Infinity')).toBeNull();
    expect(parseOptionalFiniteNumber('10.0')).toBe(10);
    expect(Object.is(parseOptionalFiniteNumber('-0'), 0)).toBe(true);

    // Blank FX stress must NOT match ddFxStress=0 via Number("") === 0
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, life_expectancy: 95, fx_stress_pct: 0 },
        }}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          fx_stress_pct: 0,
        }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '' } });
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();

    // Submitting 2.345 normalizes fx_stress_pct to 2.35; -0.001 normalizes to +0 (not -0)
    const submitFxMock = vi.fn(async () => {});
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...SAMPLE_DRAWDOWN,
          inputs: { ...SAMPLE_DRAWDOWN.inputs, life_expectancy: 95, fx_stress_pct: 0 },
        }}
        currency="USD"
        filters={{
          ...DEFAULT_PLANNING_FILTERS,
          mode: 'drawdown',
          strategy: 'guardrails',
          life_expectancy: 95,
          fx_stress_pct: 0,
        }}
        bridge={bridge}
        onRecalculate={submitFxMock}
      />,
    );
    const runSimBtn = screen.getByRole('button', { name: /^Run Simulation$/i });
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
    fireEvent.click(runSimBtn);
    await waitFor(() => {
      expect(submitFxMock).toHaveBeenLastCalledWith(expect.objectContaining({ fx_stress_pct: 2.35 }));
      expect(runSimBtn).toBeEnabled();
    });
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(2.35);

    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '-0.001' } });
    fireEvent.click(runSimBtn);
    await waitFor(() => {
      expect(submitFxMock).toHaveBeenCalledTimes(2);
      expect(runSimBtn).toBeEnabled();
    });
    const lastFx = (submitFxMock.mock.calls[1] as unknown as [PlanningTabFilters])[0].fx_stress_pct;
    expect(Object.is(lastFx, 0)).toBe(true);
    // Submitting -0.001 onto filters.fx_stress_pct === 0 normalizes local input back to "0" and clears staleness
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(0);
    expect(screen.getByTestId('drawdown-swr-guide')).not.toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeEnabled();
  });

  it('treats equivalent numeric formats in drawdown inputs as fresh rather than stale', () => {
    const bridge = makeBridge();
    const onRecalculate = vi.fn(async () => {});
    const baseFilters: PlanningTabFilters = {
      ...DEFAULT_PLANNING_FILTERS,
      mode: 'drawdown',
      strategy: 'guardrails',
      retirement_age: 55,
      life_expectancy: 95,
      runs: 2000,
      fx_stress_pct: 10,
    };
    const baseDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      inputs: {
        ...SAMPLE_DRAWDOWN.inputs,
        retirement_age: 55,
        life_expectancy: 95,
        runs: 2000,
        fx_stress_pct: 10,
      },
    };

    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={baseFilters}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );

    const retAgeInput = screen.getByLabelText(/^Retirement Age:/i) as HTMLInputElement;
    const lifeExpInput = screen.getByLabelText(/^Life Expectancy:/i) as HTMLInputElement;
    const runsInput = screen.getByLabelText(/^Monte Carlo Runs:/i) as HTMLInputElement;
    const fxInput = screen.getByLabelText(/FX Stress \(%\):/i) as HTMLInputElement;

    fireEvent.change(retAgeInput, { target: { value: '55.0' } });
    fireEvent.change(lifeExpInput, { target: { value: '95.0' } });
    fireEvent.change(runsInput, { target: { value: '2000.0' } });
    fireEvent.change(fxInput, { target: { value: '10.0' } });

    // Confirm jsdom preserved the decimal strings so numeric-equality comparison is genuinely exercised
    expect(retAgeInput.value).toBe('55.0');
    expect(lifeExpInput.value).toBe('95.0');
    expect(runsInput.value).toBe('2000.0');
    expect(fxInput.value).toBe('10.0');

    expect(screen.getByTestId('drawdown-swr-guide')).not.toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeEnabled();

    // Equivalent signed zero ("-0") against fx_stress_pct === 0 must also remain fresh
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...baseDrawdown,
          inputs: { ...baseDrawdown.inputs, fx_stress_pct: 0 },
        }}
        currency="USD"
        filters={{ ...baseFilters, fx_stress_pct: 0 }}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );
    fireEvent.change(fxInput, { target: { value: '-0' } });
    expect(fxInput.value).toBe('-0');
    expect(screen.getByTestId('drawdown-swr-guide')).not.toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeEnabled();

    // Genuine numeric change (0.01) immediately marks stale and disables Apply
    fireEvent.change(fxInput, { target: { value: '0.01' } });
    expect(screen.getByTestId('drawdown-swr-guide')).toHaveTextContent(
      /Inputs edited — click Run Simulation to refresh/i,
    );
    expect(
      screen.getByRole('button', { name: /^Apply to Annual Spend — Balanced 90% safe annual spend$/i }),
    ).toBeDisabled();
  });

  it('normalizes drawdown inputs post-submit while protecting in-flight edits, external filter updates, superseded runs, and accumulation submits', async () => {
    const bridge = makeBridge();
    const baseFilters: PlanningTabFilters = {
      ...DEFAULT_PLANNING_FILTERS,
      mode: 'drawdown',
      strategy: 'guardrails',
      retirement_age: 55,
      life_expectancy: 95,
      runs: 2000,
      fx_stress_pct: 0,
    };
    const baseDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      inputs: {
        ...SAMPLE_DRAWDOWN.inputs,
        retirement_age: 55,
        life_expectancy: 95,
        runs: 2000,
        fx_stress_pct: 0,
      },
    };

    // 1. Applied drawdown submit normalizes all 4 numeric drawdown inputs in place
    const appliedMock = vi.fn(async () => true);
    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={baseFilters}
        bridge={bridge}
        onRecalculate={appliedMock}
      />,
    );

    fireEvent.change(screen.getByLabelText(/^Retirement Age:/i), { target: { value: '62.4' } });
    fireEvent.change(screen.getByLabelText(/^Life Expectancy:/i), { target: { value: '95.2' } });
    fireEvent.change(screen.getByLabelText(/^Monte Carlo Runs:/i), { target: { value: '2000.4' } });
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
    fireEvent.click(screen.getByRole('button', { name: /^Run Simulation$/i }));
    await waitFor(() => {
      expect(appliedMock).toHaveBeenLastCalledWith(
        expect.objectContaining({
          retirement_age: 62,
          life_expectancy: 95,
          runs: 2000,
          fx_stress_pct: 2.35,
        }),
      );
      expect(screen.getByRole('button', { name: /^Run Simulation$/i })).toBeEnabled();
    });
    expect(screen.getByLabelText(/^Retirement Age:/i)).toHaveValue(62);
    expect(screen.getByLabelText(/^Life Expectancy:/i)).toHaveValue(95);
    expect(screen.getByLabelText(/^Monte Carlo Runs:/i)).toHaveValue(2000);
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(2.35);

    // 2. Manual in-flight edit to ANY of the 4 drawdown inputs bumps drawdownFormSeqRef and prevents post-submit overwrite
    const inFlightCases: Array<{ label: RegExp; editedValue: string; expectedNum: number }> = [
      { label: /^Retirement Age:/i, editedValue: '63', expectedNum: 63 },
      { label: /^Life Expectancy:/i, editedValue: '98', expectedNum: 98 },
      { label: /^Monte Carlo Runs:/i, editedValue: '3500', expectedNum: 3500 },
      { label: /FX Stress \(%\):/i, editedValue: '7.5', expectedNum: 7.5 },
    ];
    for (const testCase of inFlightCases) {
      let resolveInFlight!: (val: boolean) => void;
      const deferredRecalc = vi.fn(
        () =>
          new Promise<boolean>((resolve) => {
            resolveInFlight = resolve;
          }),
      );
      rerender(
        <PlanningTab
          accumulation={SAMPLE_ACCUMULATION}
          drawdown={baseDrawdown}
          currency="USD"
          filters={baseFilters}
          bridge={bridge}
          onRecalculate={deferredRecalc}
        />,
      );
      // Enter an unrounded FX stress value so post-submit normalization would visibly rewrite it if unguarded
      fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
      fireEvent.click(screen.getByRole('button', { name: /^Run Simulation$/i }));
      await waitFor(() => {
        expect(deferredRecalc).toHaveBeenCalledTimes(1);
      });
      // Edit the target drawdown input while Run Simulation is still in flight
      fireEvent.change(screen.getByLabelText(testCase.label), { target: { value: testCase.editedValue } });
      await act(async () => {
        resolveInFlight(true);
        await Promise.resolve();
      });
      expect(screen.getByLabelText(testCase.label)).toHaveValue(testCase.expectedNum);
      if (testCase.label.source !== /FX Stress \(%\):/i.source) {
        expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(2.345);
      }
    }

    // 3. External filters prop update arriving while Run Simulation is in flight must NOT be clobbered on resolve
    let resolveExternalRace!: (val: boolean) => void;
    const externalRaceRecalc = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          resolveExternalRace = resolve;
        }),
    );
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={baseFilters}
        bridge={bridge}
        onRecalculate={externalRaceRecalc}
      />,
    );
    fireEvent.change(screen.getByLabelText(/^Retirement Age:/i), { target: { value: '62.4' } });
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
    fireEvent.click(screen.getByRole('button', { name: /^Run Simulation$/i }));
    await waitFor(() => {
      expect(externalRaceRecalc).toHaveBeenCalledTimes(1);
    });
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={{
          ...baseFilters,
          retirement_age: 60,
          life_expectancy: 92,
          runs: 1500,
          fx_stress_pct: -10,
        }}
        bridge={bridge}
        onRecalculate={externalRaceRecalc}
      />,
    );
    await act(async () => {
      resolveExternalRace(true);
      await Promise.resolve();
    });
    expect(screen.getByLabelText(/^Retirement Age:/i)).toHaveValue(60);
    expect(screen.getByLabelText(/^Life Expectancy:/i)).toHaveValue(92);
    expect(screen.getByLabelText(/^Monte Carlo Runs:/i)).toHaveValue(1500);
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(-10);

    // 4. Superseded run (onRecalculate resolves false) must NOT normalize local drawdown inputs
    const supersededMock = vi.fn(async () => false);
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={baseFilters}
        bridge={bridge}
        onRecalculate={supersededMock}
      />,
    );
    fireEvent.change(screen.getByLabelText(/^Retirement Age:/i), { target: { value: '62.4' } });
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
    fireEvent.click(screen.getByRole('button', { name: /^Run Simulation$/i }));
    await waitFor(() => {
      expect(supersededMock).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('button', { name: /^Run Simulation$/i })).toBeEnabled();
    });
    expect(screen.getByLabelText(/^Retirement Age:/i)).toHaveValue(62.4);
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(2.345);

    // 5. Submitting in accumulation mode must NOT normalize/overwrite unsubmitted drawdown input drafts
    let resolveDrawdownReturn!: (val: boolean) => void;
    const modeSwitchRecalc = vi
      .fn<() => Promise<boolean>>()
      .mockResolvedValueOnce(true)
      .mockImplementationOnce(
        () =>
          new Promise<boolean>((resolve) => {
            resolveDrawdownReturn = resolve;
          }),
      );
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={baseDrawdown}
        currency="USD"
        filters={baseFilters}
        bridge={bridge}
        onRecalculate={modeSwitchRecalc}
      />,
    );
    fireEvent.change(screen.getByLabelText(/^Retirement Age:/i), { target: { value: '62.4' } });
    fireEvent.change(screen.getByLabelText(/FX Stress \(%\):/i), { target: { value: '2.345' } });
    // Switching to Accumulation triggers submitPlan('accumulation') because inputs were modified
    fireEvent.click(screen.getByRole('button', { name: /Working Years Accumulation/i }));
    await waitFor(() => {
      expect(modeSwitchRecalc).toHaveBeenCalledTimes(1);
      expect(modeSwitchRecalc).toHaveBeenLastCalledWith(expect.objectContaining({ mode: 'accumulation' }));
      expect(screen.getByRole('button', { name: /Retirement Drawdown/i })).toBeEnabled();
    });
    // Switching back to Retirement Drawdown preserves the unsubmitted draft (62.4 / 2.345) while drawdown run is pending
    fireEvent.click(screen.getByRole('button', { name: /Retirement Drawdown/i }));
    await waitFor(() => {
      expect(modeSwitchRecalc).toHaveBeenCalledTimes(2);
    });
    expect(screen.getByLabelText(/^Retirement Age:/i)).toHaveValue(62.4);
    expect(screen.getByLabelText(/FX Stress \(%\):/i)).toHaveValue(2.345);
    expect(modeSwitchRecalc).toHaveBeenLastCalledWith(
      expect.objectContaining({
        mode: 'drawdown',
        retirement_age: 62,
        fx_stress_pct: 2.35,
      }),
    );
    await act(async () => {
      resolveDrawdownReturn(false);
      await Promise.resolve();
    });
  });

  it('renders Yearly Drawdown & Tax Schedule with 10 ordered columns, badges, negative rental styling, lifetime totals, currency conversion, and settings link', () => {
    const bridge = makeBridge();
    const onOpenSettings = vi.fn();
    const drawdownWithMilestones: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      inputs: {
        ...SAMPLE_DRAWDOWN.inputs,
        rental_management_fee_pct: 8,
        rental_real_growth_rate_pct: 1.5,
      },
      cashflow_bridge: [
        {
          year: 2037,
          age: 55,
          total_spend_usd: 75000,
          rental_net_usd: -2400,
          pensions_usd: 0,
          rmd_usd: 0,
          portfolio_withdrawal_usd: 82400,
          mortgage_payoff_note: null,
          total_withdraw_usd: 80000,
          taxable_brokerage_usd: 50000,
          cash_usd: 22400,
          private_pensions_usd: 0,
          govt_pension_usd: 0,
          rental_properties_usd: -2400,
          other_investments_usd: 10000,
          estimated_cap_gains_tax_usd: 5000,
          estimated_income_tax_usd: 0,
          excess_reinvested_usd: 0,
          ending_balance_usd: 1800000,
        },
        {
          year: 2055,
          age: 73,
          total_spend_usd: 75000,
          rental_net_usd: 21600,
          pensions_usd: 42000,
          rmd_usd: 58000,
          portfolio_withdrawal_usd: 58000,
          mortgage_payoff_note: 'Demo Austin Rental mortgage paid off (+$12,000/yr)',
          total_withdraw_usd: 121600,
          taxable_brokerage_usd: 0,
          cash_usd: 0,
          private_pensions_usd: 58000,
          govt_pension_usd: 42000,
          rental_properties_usd: 21600,
          other_investments_usd: 0,
          estimated_cap_gains_tax_usd: 0,
          estimated_income_tax_usd: 26752,
          excess_reinvested_usd: 19848,
          ending_balance_usd: 2100000,
        },
      ],
    };

    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={drawdownWithMilestones}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
        onOpenSettings={onOpenSettings}
      />,
    );

    const card = screen.getByTestId('drawdown-yearly-card');
    expect(card).toBeInTheDocument();

    // Active assumptions summary strip + Edit Rental & Tax Assumptions button
    const summaryBadge = within(card).getByTestId('drawdown-assumptions-summary');
    expect(summaryBadge).toHaveTextContent(/Income Tax 22%/i);
    expect(summaryBadge).toHaveTextContent(/Cap Gains 15%/i);
    expect(summaryBadge).toHaveTextContent(/Rental Vac 5%/i);
    expect(summaryBadge).toHaveTextContent(/Maint 8%/i);
    expect(summaryBadge).toHaveTextContent(/CapEx 5%/i);
    expect(summaryBadge).toHaveTextContent(/Mgmt Fallback 8%/i);
    expect(summaryBadge).toHaveTextContent(/Rent Growth \+1\.5%/i);

    fireEvent.click(within(card).getByTestId('drawdown-table-edit-assumptions-btn'));
    expect(onOpenSettings).toHaveBeenCalledWith('planning');

    // Exact 10 column headers in order
    const tableWrap = within(card).getByTestId('drawdown-yearly-table');
    const headers = Array.from(tableWrap.querySelectorAll('thead th')).map((th) => th.textContent?.trim());
    expect(headers).toEqual([
      'Year',
      'Total Withdraw',
      'Taxable Brokerage',
      'Cash',
      'Private Pensions',
      'Govt Pension',
      'Rental Properties',
      'Other Investments',
      'Est. Cap Gains Tax',
      'Est. Income Tax',
    ]);

    // Body rows: Year 2037 has negative rental with fp-neg; Year 2055 has Payoff, RMD, and +Reinv tags
    const bodyRows = Array.from(tableWrap.querySelectorAll('tbody tr'));
    expect(bodyRows).toHaveLength(2);
    expect(bodyRows[0]).toHaveTextContent('2037');
    expect(bodyRows[0]).toHaveTextContent('(55)');
    expect(bodyRows[0]).toHaveTextContent('$80,000');
    expect(bodyRows[0]).toHaveTextContent('-$2,400');
    expect(bodyRows[0].querySelector('td.fp-neg')).toHaveTextContent('-$2,400');

    expect(bodyRows[1]).toHaveTextContent('2055');
    expect(bodyRows[1]).toHaveTextContent('(73)');
    expect(bodyRows[1]).toHaveTextContent('Payoff');
    expect(bodyRows[1]).toHaveTextContent('RMD');
    expect(bodyRows[1]).toHaveTextContent('+Reinv');
    expect(bodyRows[1]).toHaveTextContent('$121,600');
    expect(bodyRows[1]).toHaveTextContent('$58,000');
    expect(bodyRows[1]).toHaveTextContent('$42,000');
    expect(bodyRows[1]).toHaveTextContent('$26,752');

    // Footer row totals (80000 + 121600 = 201600; rentals -2400 + 21600 = 19200)
    const footerRow = tableWrap.querySelector('tfoot tr');
    expect(footerRow).not.toBeNull();
    expect(footerRow).toHaveTextContent('Total (2 yrs)');
    expect(footerRow).toHaveTextContent('$201,600');
    expect(footerRow).toHaveTextContent('$19,200');
    expect(footerRow).toHaveTextContent('$5,000');
    expect(footerRow).toHaveTextContent('$26,752');

    // Switching display currency to EUR converts exact amounts using fx_usd_per_eur (1.14: $80,000 / 1.14 = €70,175)
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...drawdownWithMilestones,
          fx_rates_usd: { USD: 1, EUR: 1.14, GBP: 1.28, CHF: 1.12, JPY: 0.0065 },
        }}
        currency="EUR"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
        onOpenSettings={onOpenSettings}
      />,
    );
    expect(within(screen.getByTestId('drawdown-yearly-card')).getByRole('heading')).toHaveTextContent(
      'Yearly Drawdown & Tax Schedule (EUR)',
    );
    expect(screen.getByTestId('drawdown-yearly-table')).toHaveTextContent('€70,175');

    // GBP conversion via fx_rates_usd ($80,000 / 1.28 = £62,500)
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{
          ...drawdownWithMilestones,
          fx_rates_usd: { USD: 1, EUR: 1.14, GBP: 1.28, CHF: 1.12, JPY: 0.0065 },
        }}
        currency="GBP"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
        onOpenSettings={onOpenSettings}
      />,
    );
    expect(screen.getByTestId('drawdown-yearly-table')).toHaveTextContent('£62,500');

    // Legacy pre-v16 payload, NaN resilience, small-negative display rounding (-$0.25 -> $0 muted, NOT red),
    // empty bridge, and omitted onOpenSettings button
    const legacyMalformed: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      summary: {
        ...SAMPLE_DRAWDOWN.summary,
        lifetime_estimated_income_tax_usd: Number.NaN,
        lifetime_estimated_cap_gains_tax_usd: 1500,
      },
      cashflow_bridge: [
        {
          year: 2040,
          age: 58,
          total_spend_usd: 50000,
          rental_net_usd: -0.25,
          pensions_usd: 10000,
          rmd_usd: 5000,
          portfolio_withdrawal_usd: 40000,
          mortgage_payoff_note: null,
          estimated_cap_gains_tax_usd: Number.NaN,
        },
      ],
    };
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={legacyMalformed}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
      />,
    );
    const legacyCard = screen.getByTestId('drawdown-yearly-card');
    expect(within(legacyCard).queryByTestId('drawdown-table-edit-assumptions-btn')).not.toBeInTheDocument();
    const legacyTable = within(legacyCard).getByTestId('drawdown-yearly-table');
    expect(legacyTable).not.toHaveTextContent('NaN');
    expect(legacyTable).not.toHaveTextContent('Infinity');
    // Pre-v16 fallback subtracts RMD ($5k) from portfolio_withdrawal ($40k) -> $35k Taxable + $5k Private Pensions
    expect(legacyTable).toHaveTextContent('$35,000');
    expect(legacyTable).toHaveTextContent('$5,000');
    // -$0.25 USD rounds to $0 in USD display -> must get fp-muted, NOT fp-neg
    expect(legacyTable.querySelector('tbody td.fp-neg')).toBeNull();
    // Every body td carries its column data-label for stacked narrow cards
    expect(legacyTable.querySelector('tbody td[data-label="Total Withdraw"]')).not.toBeNull();
    expect(legacyTable.querySelector('tbody td[data-label="Est. Income Tax"]')).not.toBeNull();

    // Empty cashflow_bridge shows clean empty message without crashing
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={{ ...SAMPLE_DRAWDOWN, cashflow_bridge: [] }}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
      />,
    );
    expect(screen.getByTestId('drawdown-yearly-card')).toHaveTextContent(/No yearly drawdown schedule generated/i);
  });

  it('includes finite Lifetime Est. Taxes in Discuss Plan in Chat context without NaN', async () => {
    const bridge = makeBridge();
    render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        onRecalculate={vi.fn(async () => true)}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Discuss Plan in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledWith(
        expect.stringContaining('Lifetime Est. Taxes: Income $12,800 / Cap Gains $3,200'),
      );
    });
  });

  it('shows Load Demo Dataset and Open Connections actions in Planning Notes on an empty Live portfolio only', () => {
    const bridge = makeBridge();
    const onLoadDemo = vi.fn();
    const onGoConnections = vi.fn();
    const emptyDrawdown: DrawdownSimulationReport = {
      ...SAMPLE_DRAWDOWN,
      summary: {
        ...SAMPLE_DRAWDOWN.summary,
        starting_portfolio_at_retirement_usd: 0,
        success_probability_pct: 0,
        median_ending_balance_usd: 0,
        p10_ending_balance_usd: 0,
        p90_ending_balance_usd: 0,
        initial_withdrawal_rate_pct: 0,
      },
      warnings: ['Starting investable portfolio is $0; sync broker accounts or load demo data to model drawdown.'],
    };

    const { rerender } = render(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={emptyDrawdown}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        dataMode="live"
        onLoadDemo={onLoadDemo}
        onGoConnections={onGoConnections}
        onRecalculate={vi.fn()}
      />,
    );

    const loadDemoBtn = screen.getByTestId('planning-load-demo-btn');
    const openConnBtn = screen.getByTestId('planning-open-connections-btn');
    expect(loadDemoBtn).toBeEnabled();
    expect(openConnBtn).toBeEnabled();
    // Engine warnings are present, so the empty-warnings fallback note should not render
    expect(screen.queryByText(/Current investable portfolio is \$0 in your Live Ledger/i)).not.toBeInTheDocument();

    fireEvent.click(loadDemoBtn);
    fireEvent.click(openConnBtn);
    expect(onLoadDemo).toHaveBeenCalledTimes(1);
    expect(onGoConnections).toHaveBeenCalledTimes(1);

    // Hidden when already in Demo Mode
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={emptyDrawdown}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        dataMode="demo"
        onLoadDemo={onLoadDemo}
        onGoConnections={onGoConnections}
        onRecalculate={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('planning-load-demo-btn')).not.toBeInTheDocument();
    expect(screen.queryByTestId('planning-open-connections-btn')).not.toBeInTheDocument();

    // Hidden in Live Mode when portfolio balance is positive (drawdown)
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'drawdown' }}
        bridge={bridge}
        dataMode="live"
        onLoadDemo={onLoadDemo}
        onGoConnections={onGoConnections}
        onRecalculate={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('planning-load-demo-btn')).not.toBeInTheDocument();
    expect(screen.queryByTestId('planning-open-connections-btn')).not.toBeInTheDocument();

    // Accumulation mode: empty Live portfolio shows explanatory fallback note + buttons (even with funded drawdown),
    // and modeSwitching disables them with aria-busy
    const emptyAccumulation: AccumulationPlanReport = {
      ...SAMPLE_ACCUMULATION,
      summary: { ...SAMPLE_ACCUMULATION.summary, current_investable_usd: 0 },
      warnings: [],
    };
    rerender(
      <PlanningTab
        accumulation={emptyAccumulation}
        drawdown={SAMPLE_DRAWDOWN}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'accumulation' }}
        bridge={bridge}
        dataMode="live"
        modeSwitching={true}
        onLoadDemo={onLoadDemo}
        onGoConnections={onGoConnections}
        onRecalculate={vi.fn()}
      />,
    );
    expect(
      screen.getByText(/Current investable portfolio is \$0 in your Live Ledger/i),
    ).toBeInTheDocument();
    const switchingLoadBtn = screen.getByTestId('planning-load-demo-btn');
    expect(switchingLoadBtn).toBeDisabled();
    expect(switchingLoadBtn).toHaveAttribute('aria-busy', 'true');
    expect(switchingLoadBtn).toHaveTextContent('Loading Demo Dataset…');
    expect(screen.getByTestId('planning-open-connections-btn')).toBeDisabled();

    // Accumulation mode: hidden when Live portfolio has positive investable balance (even with empty drawdown)
    rerender(
      <PlanningTab
        accumulation={SAMPLE_ACCUMULATION}
        drawdown={emptyDrawdown}
        currency="USD"
        filters={{ ...DEFAULT_PLANNING_FILTERS, mode: 'accumulation' }}
        bridge={bridge}
        dataMode="live"
        onLoadDemo={onLoadDemo}
        onGoConnections={onGoConnections}
        onRecalculate={vi.fn()}
      />,
    );
    expect(screen.queryByTestId('planning-load-demo-btn')).not.toBeInTheDocument();
    expect(screen.queryByTestId('planning-open-connections-btn')).not.toBeInTheDocument();
  });
});
