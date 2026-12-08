import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  TaxLossHarvestingReport,
  TaxPlanSimulation,
  TaxTab,
  TaxTabFilters,
} from '../components/TaxTab';
import { makeBridge } from './fixtures';

const DEFAULT_FILTERS: TaxTabFilters = {
  min_loss_usd: 500,
  min_loss_pct: 5.0,
  tax_residency_pack: 'US_ES',
  roth_conversion_usd: 25000,
  gain_harvest_target_usd: 15000,
};

const SAMPLE_TLH: TaxLossHarvestingReport = {
  as_of_date: '2026-11-27',
  tax_residency_pack: 'US_ES',
  fx_usd_per_eur: 1.14,
  min_loss_usd: 500,
  min_loss_pct: 5.0,
  read_only_notice: 'Strictly read-only TLH checklist. No broker orders are drafted or executed.',
  summary: {
    total_taxable_lots: 12,
    harvestable_lots_count: 3,
    clean_harvestable_count: 1,
    wash_sale_blocked_count: 2,
    total_harvestable_loss_usd: 8200,
    clean_harvestable_loss_usd: 3400,
    estimated_tax_savings_usd: 816,
  },
  opportunities: [
    {
      lot_id: 101,
      account_id: 'demo_ibkr_taxable',
      account_name: 'Demo Taxable Brokerage',
      ticker: 'VNQ',
      acquired_date: '2024-05-10',
      holding_period: 'long_term',
      holding_days: 931,
      quantity: 200,
      cost_basis_usd: 19400,
      market_value_usd: 16000,
      unrealized_gain_usd: -3400,
      unrealized_gain_pct: -17.53,
      wash_sale_risk: false,
      regla_antiaplicacion_risk: false,
      conflicting_transactions: [],
      safe_after_date: null,
      status: 'ready',
      swap_candidates: ['SCHH', 'IYR'],
      estimated_tax_savings_usd: 816,
      note: 'Clean long-term loss lot eligible for immediate swap.',
    },
    {
      lot_id: 102,
      account_id: 'demo_ibkr_taxable',
      account_name: 'Demo Taxable Brokerage',
      ticker: 'BND',
      acquired_date: '2026-06-15',
      holding_period: 'short_term',
      holding_days: 165,
      quantity: 300,
      cost_basis_usd: 24500,
      market_value_usd: 22000,
      unrealized_gain_usd: -2500,
      unrealized_gain_pct: -10.2,
      wash_sale_risk: true,
      regla_antiaplicacion_risk: true,
      conflicting_transactions: [
        {
          tx_id: 501,
          account_id: 'demo_schwab_ira',
          account_name: 'Demo Traditional IRA',
          account_bucket: 'tax_deferred',
          booking_date: '2026-11-17',
          tx_type: 'dividend',
          description: 'DRIP reinvest BND',
          rule: 'US_IRS_1091_30D+ES_ANTI_APLICACION_60D',
          safe_after_date: '2027-01-18',
        },
      ],
      safe_after_date: '2027-01-18',
      status: 'wash_sale_blocked',
      swap_candidates: ['AGG', 'SCHZ'],
      estimated_tax_savings_usd: 600,
      note: 'Blocked by cross-account IRA DRIP within US 30d and Spain 2-month windows.',
    },
    {
      lot_id: 103,
      account_id: 'demo_ibkr_taxable',
      account_name: 'Demo Taxable Brokerage',
      ticker: 'VEA',
      acquired_date: '2025-02-01',
      holding_period: 'long_term',
      holding_days: 664,
      quantity: 150,
      cost_basis_usd: 9300,
      market_value_usd: 7000,
      unrealized_gain_usd: -2300,
      unrealized_gain_pct: -24.73,
      wash_sale_risk: false,
      regla_antiaplicacion_risk: true,
      conflicting_transactions: [
        {
          tx_id: 502,
          account_id: 'demo_ibkr_taxable',
          account_name: 'Demo Taxable Brokerage',
          account_bucket: 'taxable',
          booking_date: '2026-10-13',
          tx_type: 'buy',
          description: 'Buy VEA',
          rule: 'ES_ANTI_APLICACION_60D',
          safe_after_date: '2026-12-14',
        },
      ],
      safe_after_date: '2026-12-14',
      status: 'es_antiaplicacion_blocked',
      swap_candidates: ['IEFA', 'VXUS'],
      estimated_tax_savings_usd: 345,
      note: 'US 30d window is clear, but Spain 2-month anti-application window applies.',
    },
  ],
  warnings: ['1 lot skipped due to missing latest market price.'],
  advisory_disclaimer:
    'Deterministic tax planning estimates only; confirm wash-sale and cross-border filings with a qualified CPA.',
};

const SAMPLE_TAX_PLAN: TaxPlanSimulation = {
  tax_year: 2026,
  tax_residency_pack: 'US_ES',
  fx_usd_per_eur: 1.14,
  ytd_summary: {
    realized_st_gain_usd: 1200,
    realized_lt_gain_usd: 8400,
    dividends_usd: 14250,
    interest_usd: 3100,
    taxes_withheld_usd: 2650,
    ingested_tax_forms: [
      {
        document_id: 77,
        filename: '2026_Broker_1099-DIV.pdf',
        form_type: '1099-DIV',
        tax_year: 2026,
        source_url: 'https://drive.google.com/file/d/DEMO_1099_DIV/view',
        totals: {
          ordinary_dividends_usd: 14250,
          qualified_dividends_usd: 11800,
          foreign_tax_paid_usd: 420,
        },
      },
      {
        document_id: 78,
        filename: '2026_EU_Broker_Summary.pdf',
        form_type: '1099-B',
        tax_year: 2026,
        source_url: null,
        totals: {
          net_gain_loss_eur: -1200,
        },
      },
    ],
  },
  gain_harvest_candidates: [
    {
      lot_id: 201,
      account_name: 'Demo Taxable Brokerage',
      ticker: 'VOO',
      acquired_date: '2021-03-15',
      holding_period: 'long_term',
      quantity: 100,
      market_value_usd: 56000,
      cost_basis_usd: 41000,
      unrealized_gain_usd: 15000,
      suggested_sell_usd: 56000,
      estimated_gain_realized_usd: 15000,
      estimated_tax_usd: 2250,
    },
  ],
  roth_conversion_plan: {
    requested_conversion_usd: 25000,
    tax_deferred_balance_usd: 185000,
    current_age: 44,
    rmd_start_age: 73,
    years_until_rmd: 29,
    estimated_conversion_tax_usd: 6000,
    projected_annual_schedule: [
      {
        year: 2026,
        age: 44,
        conversion_usd: 25000,
        estimated_tax_usd: 6000,
        remaining_tax_deferred_usd: 160000,
      },
      {
        year: 2027,
        age: 45,
        conversion_usd: 25000,
        estimated_tax_usd: 6000,
        remaining_tax_deferred_usd: 135000,
      },
    ],
  },
  asset_location_audit: [
    {
      ticker: 'VNQ',
      name: 'Vanguard Real Estate ETF',
      category: 'REIT',
      current_bucket: 'taxable',
      recommended_bucket: 'tax_deferred / tax_free',
      value_usd: 16000,
      status: 'suboptimal',
      reason: 'REIT distributions are mostly non-qualified ordinary income; prefer tax-advantaged buckets.',
    },
    {
      ticker: 'VEA',
      name: 'Vanguard Developed Markets ETF',
      category: 'International Equity',
      current_bucket: 'tax_deferred',
      recommended_bucket: 'taxable',
      value_usd: 42000,
      status: 'review',
      reason: 'Foreign withholding taxes inside Traditional IRA/401k cannot claim the US Foreign Tax Credit.',
    },
    {
      ticker: 'VOO',
      name: 'Vanguard S&P 500 ETF',
      category: 'S&P 500',
      current_bucket: 'taxable',
      recommended_bucket: 'taxable',
      value_usd: 250000,
      status: 'optimal',
      reason: 'Low-turnover broad equity ETF is tax-efficient in taxable accounts.',
    },
  ],
  cross_border_watchpoints: [
    {
      code: 'FBAR',
      jurisdiction: 'US',
      severity: 'warn',
      triggered: true,
      title: 'US FBAR (FinCEN 114)',
      detail: 'Aggregate non-US financial accounts exceed the $10,000 reporting threshold.',
      threshold_usd: 10000,
      observed_usd: 92000,
    },
    {
      code: 'PFIC',
      jurisdiction: 'US',
      severity: 'danger',
      triggered: true,
      title: 'IRS Form 8621 (PFIC Review)',
      detail: 'Non-US domiciled pooled ETF/fund detected; review PFIC elections with a US CPA.',
      threshold_usd: null,
      observed_usd: 48000,
    },
    {
      code: 'MODELO_720',
      jurisdiction: 'ES',
      severity: 'warn',
      triggered: true,
      title: 'Spain Modelo 720',
      detail: 'Foreign brokerage assets exceed €50,000 reporting threshold.',
      threshold_usd: 57000,
      observed_usd: 410000,
    },
  ],
  advisory_disclaimer:
    'Deterministic tax planning estimates only; confirm wash-sale and cross-border filings with a qualified CPA.',
};

describe('TaxTab', () => {
  it('renders loading placeholder when both tlh and taxPlan are null', () => {
    render(
      <TaxTab
        tlh={null}
        taxPlan={null}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText(/Loading Tax Planning & Tax-Loss Harvesting/i)).toBeInTheDocument();
  });

  it('renders TLH KPIs, Ready vs US 30d + ES 60d Blocked badges, safe clearance dates, swap-pair ETFs, and IRA risk', () => {
    const bridge = makeBridge();
    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    // KPIs & Read-Only banner (summary loss magnitude is positive per backend contract)
    expect(screen.getByText(/Read-Only Checklist/i)).toBeInTheDocument();
    expect(screen.getByText('Clean Harvestable Loss')).toBeInTheDocument();
    expect(screen.getByText('$3,400')).toBeInTheDocument();
    expect(screen.getByText('-$3,400')).toBeInTheDocument();
    expect(screen.getAllByText('$816').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('$185,000')).toBeInTheDocument();
    expect(screen.getByText(/29 yrs to RMD \(age 44 → 73\)/i)).toBeInTheDocument();

    // Status badges: Ready vs US 30d Blocked + ES 60d Blocked
    expect(screen.getByText('Ready')).toBeInTheDocument();
    expect(screen.getByText('US 30d Blocked')).toBeInTheDocument();
    expect(screen.getAllByText('ES 60d Blocked').length).toBe(2);

    // Safe clearance dates
    expect(screen.getAllByText('2027-01-18').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('2026-12-14').length).toBeGreaterThanOrEqual(1);

    // Swap-pair ETF chips
    expect(screen.getByText('SCHH')).toBeInTheDocument();
    expect(screen.getByText('IYR')).toBeInTheDocument();
    expect(screen.getByText('AGG')).toBeInTheDocument();
    expect(screen.getByText('IEFA')).toBeInTheDocument();

    // IRA / Roth permanent disallowance warning rendered for US §1091 tax_deferred conflict
    expect(screen.getByText(/IRA \/ Roth Permanent Disallowance Risk/i)).toBeInTheDocument();

    // Toggle collapse/expand on BND conflict details
    const toggleBtn = screen.getByRole('button', { name: /Hide details for BND lot/i });
    expect(toggleBtn).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(toggleBtn);
    expect(screen.queryByText(/IRA \/ Roth Permanent Disallowance Risk/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Show details for BND lot/i }));
    expect(screen.getByText(/IRA \/ Roth Permanent Disallowance Risk/i)).toBeInTheDocument();
  });

  it('does NOT render US IRS Rev. Rul. 2008-5 badge on Spain-only IRA conflict', () => {
    const spainOnlyIraTlh: TaxLossHarvestingReport = {
      ...SAMPLE_TLH,
      tax_residency_pack: 'ES',
      opportunities: [
        {
          ...SAMPLE_TLH.opportunities[2],
          lot_id: 204,
          wash_sale_risk: false,
          regla_antiaplicacion_risk: true,
          status: 'es_antiaplicacion_blocked',
          conflicting_transactions: [
            {
              tx_id: 601,
              account_id: 'demo_schwab_ira',
              account_name: 'Demo Traditional IRA',
              account_bucket: 'tax_deferred',
              booking_date: '2026-10-13',
              tx_type: 'buy',
              description: 'Buy VEA',
              rule: 'ES_ANTI_APLICACION_60D',
              safe_after_date: '2026-12-14',
            },
          ],
        },
      ],
    };

    render(
      <TaxTab
        tlh={spainOnlyIraTlh}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={{ ...DEFAULT_FILTERS, tax_residency_pack: 'ES' }}
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('ES 60d Blocked')).toBeInTheDocument();
    expect(screen.getByText('ES_ANTI_APLICACION_60D')).toBeInTheDocument();
    expect(
      screen.queryByText(/IRA \/ Roth Permanent Disallowance Risk \(Rev\. Rul\. 2008-5\)/i),
    ).not.toBeInTheDocument();
  });

  it('triggers onRecalculate with updated Roth conversion, resets invalid negative input text on submit, and surfaces role="alert" on failure', async () => {
    const onRecalculate = vi
      .fn<(next: TaxTabFilters) => Promise<void>>()
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error('Tax simulation backend error'));
    const bridge = makeBridge();

    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onRecalculate={onRecalculate}
      />,
    );

    // USD labels explicitly indicate (USD)
    const minLossInput = screen.getByLabelText(/Min Loss \(\$\) \(USD\)/i) as HTMLInputElement;
    const rothInput = screen.getByLabelText(/Annual Roth Conversion \(USD\)/i) as HTMLInputElement;
    const gainInput = screen.getByLabelText(/Gain Harvest Target \(USD\)/i) as HTMLInputElement;
    expect(minLossInput).toBeInTheDocument();
    expect(gainInput).toBeInTheDocument();

    fireEvent.change(rothInput, { target: { value: '40000' } });
    fireEvent.click(screen.getByRole('button', { name: /^Recalculate$/i }));

    await waitFor(() => {
      expect(onRecalculate).toHaveBeenCalledTimes(1);
      expect(onRecalculate).toHaveBeenCalledWith({
        ...DEFAULT_FILTERS,
        roth_conversion_usd: 40000,
      });
    });

    // Invalid negative input falls back to filters.roth_conversion_usd and resets input text
    fireEvent.change(rothInput, { target: { value: '-5000' } });
    fireEvent.click(screen.getByRole('button', { name: /^Recalculate$/i }));
    await waitFor(() => {
      expect(onRecalculate).toHaveBeenCalledTimes(2);
      expect(onRecalculate).toHaveBeenLastCalledWith(DEFAULT_FILTERS);
    });
    expect(rothInput.value).toBe(String(DEFAULT_FILTERS.roth_conversion_usd));

    // Third submission rejects -> renders inline role="alert"
    fireEvent.click(screen.getByRole('button', { name: /^Recalculate$/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Tax simulation backend error/i);
    });
  });

  it('hides Discuss Tax Plan in Chat when bridge.canMessage is false and hides PDF openLink when canOpenLinks is false', () => {
    const bridge = makeBridge({ canMessage: false, canOpenLinks: false });

    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.queryByRole('button', { name: /Discuss Tax Plan in Chat/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Open PDF/i })).not.toBeInTheDocument();
  });

  it('calls updateModelContext + sendMessage and surfaces role="alert" when sendMessage rejects', async () => {
    const bridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat host disconnected');
      }),
    });

    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Tax Plan in Chat/i }));

    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('alert')).toHaveTextContent(/Chat host disconnected/i);
    });
  });

  it('renders Asset Location suboptimal & review badges, negative EUR form totals, Cross-Border Watchpoints, ingested 1099 openLink, and CPA disclaimer', async () => {
    const bridge = makeBridge();

    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    // Asset Location Audit: distinct Suboptimal and Review counts + row badges
    expect(screen.getByText('1 Suboptimal')).toBeInTheDocument();
    expect(screen.getByText('1 Review')).toBeInTheDocument();
    expect(screen.getByText('Suboptimal')).toBeInTheDocument();
    expect(screen.getByText('Review')).toBeInTheDocument();
    expect(screen.getByText('Optimal')).toBeInTheDocument();
    expect(screen.queryByText('All Optimal')).not.toBeInTheDocument();
    expect(screen.getByText(/Vanguard Real Estate ETF/i)).toBeInTheDocument();
    expect(screen.getByText('Tax-Deferred (IRA / 401k) / Tax-Free (Roth)')).toBeInTheDocument();

    // Negative *_eur ingested form total preserves minus sign (-€1,200)
    expect(screen.getByText(/Net Gain Loss \(EUR\): -€1,200/i)).toBeInTheDocument();

    // Cross-Border Watchpoints: FBAR, PFIC, MODELO_720
    expect(screen.getByText('FBAR')).toBeInTheDocument();
    expect(screen.getByText('PFIC')).toBeInTheDocument();
    expect(screen.getByText('MODELO_720')).toBeInTheDocument();
    expect(screen.getByText(/US FBAR \(FinCEN 114\)/i)).toBeInTheDocument();
    expect(screen.getByText(/IRS Form 8621 \(PFIC Review\)/i)).toBeInTheDocument();
    expect(screen.getByText(/Spain Modelo 720/i)).toBeInTheDocument();

    // Ingested 1099-DIV openLink button
    expect(screen.getByText('2026_Broker_1099-DIV.pdf')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Open PDF/i }));
    await waitFor(() => {
      expect(bridge.openLink).toHaveBeenCalledWith(
        'https://drive.google.com/file/d/DEMO_1099_DIV/view',
      );
    });

    // Explicit CPA / Advisory Disclaimer
    expect(screen.getByText(/CPA & Advisory Disclaimer/i)).toBeInTheDocument();
    expect(
      screen.getByText(/confirm wash-sale and cross-border filings with a qualified CPA/i),
    ).toBeInTheDocument();
  });

  it('does NOT display All Optimal when Asset Location Audit has only review items', () => {
    const reviewOnlyTaxPlan: TaxPlanSimulation = {
      ...SAMPLE_TAX_PLAN,
      asset_location_audit: SAMPLE_TAX_PLAN.asset_location_audit.filter(
        (item) => item.status !== 'suboptimal',
      ),
    };

    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={reviewOnlyTaxPlan}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('1 Review')).toBeInTheDocument();
    expect(screen.getByText('Review')).toBeInTheDocument();
    expect(screen.queryByText('All Optimal')).not.toBeInTheDocument();
  });

  it('formats monetary figures in EUR when currency is EUR', () => {
    render(
      <TaxTab
        tlh={SAMPLE_TLH}
        taxPlan={SAMPLE_TAX_PLAN}
        currency="EUR"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onRecalculate={vi.fn(async () => {})}
      />,
    );

    // $3,400 / 1.14 = €2,982 (summary magnitude) and -€2,982 (opportunity unrealized gain)
    expect(screen.getByText('€2,982')).toBeInTheDocument();
    expect(screen.getByText('-€2,982')).toBeInTheDocument();
    // $185,000 / 1.14 = €162,281
    expect(screen.getByText('€162,281')).toBeInTheDocument();
  });

  it.each([
    ['negative', -2],
    ['zero', 0],
    ['infinite', Number.POSITIVE_INFINITY],
    ['NaN', Number.NaN],
  ])(
    'falls back to taxPlan FX when tlh FX is %s, and to 1.1 when both are invalid',
    (_label, badFx) => {
      const { unmount } = render(
        <TaxTab
          tlh={{ ...SAMPLE_TLH, fx_usd_per_eur: badFx }}
          taxPlan={{ ...SAMPLE_TAX_PLAN, fx_usd_per_eur: 1.25 }}
          currency="EUR"
          filters={DEFAULT_FILTERS}
          bridge={makeBridge()}
          onRecalculate={vi.fn(async () => {})}
        />,
      );

      // Falls through invalid tlh FX to taxPlan FX (1.25): $3,400 / 1.25 = €2,720; $185,000 / 1.25 = €148,000
      expect(screen.getByText('€2,720')).toBeInTheDocument();
      expect(screen.getByText('€148,000')).toBeInTheDocument();
      unmount();

      render(
        <TaxTab
          tlh={{ ...SAMPLE_TLH, fx_usd_per_eur: badFx }}
          taxPlan={{ ...SAMPLE_TAX_PLAN, fx_usd_per_eur: Number.POSITIVE_INFINITY }}
          currency="EUR"
          filters={DEFAULT_FILTERS}
          bridge={makeBridge()}
          onRecalculate={vi.fn(async () => {})}
        />,
      );

      // Both invalid -> falls back to 1.1: $3,400 / 1.1 = €3,091
      expect(screen.getByText('€3,091')).toBeInTheDocument();
    },
  );
});
