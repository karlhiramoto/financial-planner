import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import {
  SpendingAnalysisReport,
  SpendingTab,
  SpendingTabFilters,
} from '../components/SpendingTab';
import { HostBridge } from '../types';

const DEFAULT_FILTERS: SpendingTabFilters = {
  window: '90D',
  include_pending: false,
};

const SAMPLE_SPENDING: SpendingAnalysisReport = {
  start_date: '2026-08-29',
  end_date: '2026-11-27',
  months_covered: 3.0,
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-11-27',
  include_pending: false,
  summary: {
    total_spend_usd: 15000,
    total_spend_eur: 13158,
    total_income_usd: 24000,
    total_income_eur: 21053,
    net_savings_usd: 9000,
    monthly_burn_usd: 5000,
    monthly_burn_eur: 4386,
    monthly_income_usd: 8000,
    savings_rate_pct: 37.5,
    internal_transfers_excluded_count: 4,
    internal_transfers_excluded_usd: 6400,
    recurring_monthly_usd: 420,
  },
  by_category: [
    {
      category: 'Groceries',
      total_usd: 3600,
      total_eur: 3158,
      monthly_avg_usd: 1200,
      share_pct: 24.0,
      tx_count: 18,
    },
    {
      category: 'Housing',
      total_usd: 6600,
      total_eur: 5789,
      monthly_avg_usd: 2200,
      share_pct: 44.0,
      tx_count: 3,
    },
    {
      category: 'Dining',
      total_usd: 1800,
      total_eur: 1579,
      monthly_avg_usd: 600,
      share_pct: 12.0,
      tx_count: 14,
    },
  ],
  by_currency: [
    {
      currency: 'USD',
      spend_local: 9000,
      spend_usd: 9000,
      share_pct: 60.0,
    },
    {
      currency: 'EUR',
      spend_local: 5263,
      spend_usd: 6000,
      share_pct: 40.0,
    },
  ],
  monthly_trend: [
    {
      month: '2026-09',
      spend_usd: 4900,
      income_usd: 8000,
      net_usd: 3100,
      spend_eur: 4298,
      income_eur: 7018,
    },
    {
      month: '2026-10',
      spend_usd: 5100,
      income_usd: 8000,
      net_usd: 2900,
      spend_eur: 4474,
      income_eur: 7018,
    },
    {
      month: '2026-11',
      spend_usd: 5000,
      income_usd: 8000,
      net_usd: 3000,
      spend_eur: 4386,
      income_eur: 7018,
    },
  ],
  recurring_charges: [
    {
      merchant: 'Fiber Internet Co',
      category: 'Utilities',
      cadence: 'monthly',
      avg_amount_usd: 80,
      annualized_usd: 960,
      occurrences: 4,
      last_date: '2026-11-15',
    },
    {
      merchant: 'Cloud Storage Annual',
      category: 'Subscriptions',
      cadence: 'annual',
      avg_amount_usd: 120,
      annualized_usd: 120,
      occurrences: 3,
      last_date: '2026-10-01',
    },
  ],
  transactions: [
    {
      id: 1,
      account_id: 'demo_es_bank',
      account_name: 'Demo Spain Checking',
      booking_date: '2026-11-24',
      merchant: 'Mercadona',
      description: 'Mercadona Supermarket',
      category: 'Groceries',
      tx_type: 'spend',
      amount_local: -140.5,
      currency: 'EUR',
      amount_usd: -160.17,
      amount_eur: -140.5,
      is_internal_transfer: false,
      is_recurring: false,
    },
    {
      id: 2,
      account_id: 'demo_us_card',
      account_name: 'Demo US Credit Card',
      booking_date: '2026-11-15',
      merchant: 'Fiber Internet Co',
      description: 'Monthly fiber plan',
      category: 'Utilities',
      tx_type: 'spend',
      amount_local: -80.0,
      currency: 'USD',
      amount_usd: -80.0,
      amount_eur: -70.18,
      is_internal_transfer: false,
      is_recurring: true,
    },
    {
      id: 3,
      account_id: 'demo_us_bank',
      account_name: 'Demo US Checking',
      booking_date: '2026-11-10',
      merchant: 'Wise FX Transfer',
      description: 'USD to EUR transfer',
      category: 'Transfer',
      tx_type: 'fx_conversion',
      amount_local: -2280.0,
      currency: 'USD',
      amount_usd: -2280.0,
      amount_eur: -2000.0,
      is_internal_transfer: true,
      is_recurring: false,
    },
  ],
  transactions_total_count: 35,
  category_rules: [
    {
      id: 10,
      pattern: 'mercadona|carrefour',
      category: 'Groceries',
      tx_type: 'spend',
      priority: 10,
    },
  ],
  warnings: ['1 historical FX rate interpolated from nearest date.'],
  advisory_disclaimer:
    'Deterministic spending analytics based on local ledger records; verify deductible expenses with a CPA.',
};

function makeBridge(overrides: Partial<HostBridge> = {}): HostBridge {
  return {
    canMessage: true,
    canUpdateContext: true,
    canOpenLinks: true,
    callServerTool: vi.fn(async () => ({ ok: true })),
    sendMessage: vi.fn(async () => {}),
    updateModelContext: vi.fn(async () => {}),
    openLink: vi.fn(async () => {}),
    ...overrides,
  };
}

describe('SpendingTab', () => {
  it('renders loading state when spending payload is null', () => {
    render(
      <SpendingTab
        spending={null}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText(/Loading Banking & Multi-Currency Spending/i)).toBeInTheDocument();
  });

  it('renders KPIs, category & recurring sections, currency split, warnings, and disclaimer', () => {
    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // 5 KPI cards
    expect(screen.getByText('Monthly Burn Rate')).toBeInTheDocument();
    expect(screen.getByText('$5,000')).toBeInTheDocument();
    expect(screen.getByText(/€4,386\/mo • Total \$15,000/i)).toBeInTheDocument();
    expect(screen.getByText('$8,000')).toBeInTheDocument();
    expect(screen.getByText('37.5%')).toBeInTheDocument();
    expect(screen.getByText('$420')).toBeInTheDocument();
    expect(screen.getByText(/\$6,400 excluded from burn/i)).toBeInTheDocument();

    // Category & Recurring sections
    expect(screen.getAllByText('Groceries').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('Housing').length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText('Fiber Internet Co').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Cloud Storage Annual')).toBeInTheDocument();
    expect(screen.getByText('Monthly')).toBeInTheDocument();
    expect(screen.getByText('Annual')).toBeInTheDocument();
    expect(screen.getByText('mercadona|carrefour')).toBeInTheDocument();

    // Spend by Currency split
    expect(screen.getByText('USD')).toBeInTheDocument();
    expect(screen.getByText('EUR')).toBeInTheDocument();
    expect(screen.getByText(/60\.0%/)).toBeInTheDocument();
    expect(screen.getByText(/40\.0%/)).toBeInTheDocument();

    // Warnings & Advisory Disclaimer
    expect(screen.getByText(/1 historical FX rate interpolated/i)).toBeInTheDocument();
    expect(
      screen.getByText(/verify deductible expenses with a CPA/i),
    ).toBeInTheDocument();
  });

  it('renders dash when savings_rate_pct is null', () => {
    const noIncome: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      summary: {
        ...SAMPLE_SPENDING.summary,
        savings_rate_pct: null,
      },
    };
    render(
      <SpendingTab
        spending={noIncome}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('No living income recorded')).toBeInTheDocument();
  });

  it('filters transactions via live search box and toggles Internal / FX Transfer rows', () => {
    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // Internal transfer hidden by default
    expect(screen.queryByText('Wise FX Transfer')).not.toBeInTheDocument();
    expect(screen.queryByText('Internal / FX Transfer')).not.toBeInTheDocument();

    // Toggle Show Internal Transfers ON
    fireEvent.click(screen.getByLabelText(/Show Internal Transfers/i));
    expect(screen.getByText('Wise FX Transfer')).toBeInTheDocument();
    expect(screen.getByText('Internal / FX Transfer')).toBeInTheDocument();

    // Search filters client-side by merchant / category
    const searchInput = screen.getByLabelText(/Search transactions/i);
    fireEvent.change(searchInput, { target: { value: 'mercadona' } });
    expect(screen.getByText('Mercadona')).toBeInTheDocument();
    expect(screen.queryByText('Wise FX Transfer')).not.toBeInTheDocument();
  });

  it('prefills merchant via Create Rule leaving tx_type blank on spend rows and submits app_update_category_rule + onRefresh', async () => {
    const bridge = makeBridge();
    const onRefresh = vi.fn(async () => {});

    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // Click per-row Create Rule on Mercadona (tx_type='spend' -> leaves ruleTxType blank '')
    fireEvent.click(screen.getByRole('button', { name: /Create Rule for Mercadona/i }));

    const patternInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i) as HTMLInputElement;
    const categoryInput = screen.getByLabelText(/^Category$/i) as HTMLInputElement;
    const txTypeSelect = screen.getByLabelText(/Rule Transaction Type/i) as HTMLSelectElement;
    expect(patternInput.value).toBe('Mercadona');
    expect(categoryInput.value).toBe('Groceries');
    expect(txTypeSelect.value).toBe('');

    fireEvent.change(categoryInput, { target: { value: 'Supermarket' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Rule/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'Mercadona',
        category: 'Supermarket',
        tx_type: null,
      });
      expect(onRefresh).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('status')).toHaveTextContent(/Saved rule 'Mercadona'/i);
    });
    expect(patternInput.value).toBe('');

    // Clicking Create Rule on an fx_conversion row DOES pre-fill tx_type='fx_conversion'
    fireEvent.click(screen.getByLabelText(/Show Internal Transfers/i));
    fireEvent.click(screen.getByRole('button', { name: /Create Rule for Wise FX Transfer/i }));
    expect(txTypeSelect.value).toBe('fx_conversion');
  });

  it('separates onRefresh failure from rule save success after clearing inputs', async () => {
    const bridge = makeBridge();
    const onRefresh = vi.fn(async () => {
      throw new Error('Refresh timeout');
    });

    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    const patternInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i) as HTMLInputElement;
    const categoryInput = screen.getByLabelText(/^Category$/i) as HTMLInputElement;
    fireEvent.change(patternInput, { target: { value: 'Cafe' } });
    fireEvent.change(categoryInput, { target: { value: 'Dining' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Rule/i }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'Cafe',
        category: 'Dining',
        tx_type: null,
      });
      expect(screen.getByRole('alert')).toHaveTextContent(
        /Saved rule 'Cafe' → 'Dining', but could not refresh spending data: Refresh timeout/i,
      );
    });
    // Inputs were cleared because the rule itself succeeded
    expect(patternInput.value).toBe('');
    expect(categoryInput.value).toBe('');
  });

  it('surfaces role="alert" and preserves inputs when app_update_category_rule rejects', async () => {
    const bridge = makeBridge({
      callServerTool: vi.fn(async () => {
        throw new Error('Invalid regex pattern');
      }),
    });
    const onRefresh = vi.fn(async () => {});

    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    const patternInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i) as HTMLInputElement;
    const categoryInput = screen.getByLabelText(/^Category$/i) as HTMLInputElement;
    fireEvent.change(patternInput, { target: { value: '[unclosed' } });
    fireEvent.change(categoryInput, { target: { value: 'Dining' } });
    fireEvent.click(screen.getByRole('button', { name: /Save Rule/i }));

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Invalid regex pattern/i);
    });
    expect(onRefresh).not.toHaveBeenCalled();
    expect(patternInput.value).toBe('[unclosed');
    expect(categoryInput.value).toBe('Dining');
  });

  it('triggers onChangeFilters when clicking window pills and Include pending checkbox', async () => {
    const onChangeFilters = vi.fn(async () => {});

    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={onChangeFilters}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByRole('button', { name: '90D' })).toHaveAttribute('aria-pressed', 'true');
    fireEvent.click(screen.getByRole('button', { name: '6M' }));

    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({ window: '6M', include_pending: false });
    });

    fireEvent.click(screen.getByLabelText(/Include pending/i));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({ window: '90D', include_pending: true });
    });
  });

  it('hides Discuss Spending in Chat when canMessage is false and surfaces role="alert" when sendMessage rejects', async () => {
    const hiddenBridge = makeBridge({ canMessage: false });
    const { rerender } = render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={hiddenBridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.queryByRole('button', { name: /Discuss Spending in Chat/i })).not.toBeInTheDocument();

    const failingBridge = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat sidebar closed');
      }),
    });
    rerender(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={failingBridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Spending in Chat/i }));
    await waitFor(() => {
      expect(failingBridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(failingBridge.sendMessage).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('alert')).toHaveTextContent(/Chat sidebar closed/i);
    });
  });

  it('uses historical EUR totals for Monthly Income, Net Savings, and Category Monthly Avg when historical FX differs from spot FX', () => {
    // Spot FX = 1.25 (would divide USD 24,000 -> €19,200 / €9,600 mo, USD 9,000 net -> €7,200)
    // Historical EUR totals: income €22,000, spend €14,000 over 2.0 months ->
    // Monthly Income = €11,000, Net Savings = €8,000 (exact €22,000 - €14,000), Groceries avg = €2,000
    const eurDivergentSpending: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      months_covered: 2.0,
      display_currency: 'EUR',
      fx_usd_per_eur: 1.25,
      summary: {
        ...SAMPLE_SPENDING.summary,
        total_spend_usd: 15000,
        total_spend_eur: 14000,
        total_income_usd: 24000,
        total_income_eur: 22000,
        net_savings_usd: 9000,
        monthly_burn_usd: 7500,
        monthly_burn_eur: 7000,
        monthly_income_usd: 12000,
      },
      by_category: [
        {
          category: 'Groceries',
          total_usd: 4500,
          total_eur: 4000,
          monthly_avg_usd: 2250,
          share_pct: 30.0,
          tx_count: 10,
        },
      ],
    };
    render(
      <SpendingTab
        spending={eurDivergentSpending}
        currency="EUR"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge()}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('€7,000')).toBeInTheDocument();
    expect(screen.getByText(/\$7,500\/mo • Total €14,000/i)).toBeInTheDocument();
    expect(screen.getByText('€11,000')).toBeInTheDocument();
    expect(screen.getByText(/Total €22,000 • Net €8,000/i)).toBeInTheDocument();
    expect(screen.getByText('€2,000')).toBeInTheDocument();
    expect(screen.getAllByText('-€140.50').length).toBeGreaterThanOrEqual(1);
  });
});
