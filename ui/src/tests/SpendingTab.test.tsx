import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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

  it('renders Uncategorized Spending Triage queue and supports Save Rule, Only These, Custom category, and Suggest Rules in Chat', async () => {
    const bridge = makeBridge();
    const onRefresh = vi.fn(async () => {});
    const onChangeFilters = vi.fn(async () => {});

    const uncatSpending: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      by_category: [
        ...SAMPLE_SPENDING.by_category,
        {
          category: 'Uncategorized',
          total_usd: 342,
          total_eur: 300,
          monthly_avg_usd: 114,
          share_pct: 2.3,
          tx_count: 3,
        },
      ],
      uncategorized_summary: {
        total_usd: 342,
        total_eur: 300,
        share_pct: 2.3,
        tx_count: 3,
        group_count: 2,
        total_spend_tx_count: 38,
        categorized_tx_count: 35,
        categorized_pct: 97.7,
      },
      uncategorized_groups: [
        {
          group_key: 'demo artisan workshop',
          display_name: 'Demo Artisan Workshop',
          sample_merchant: 'COMPRA TARJ. 4921 Demo Artisan Workshop #412',
          sample_description: 'COMPRA TARJ. 4921 Demo Artisan Workshop #412 MADRID',
          suggested_pattern: 'Demo Artisan Workshop',
          tx_count: 2,
          tx_ids: [101, 102],
          tx_ids_truncated: false,
          total_usd: 228,
          total_eur: 200,
          share_of_uncategorized_pct: 66.7,
          latest_date: '2026-11-25',
          currencies: ['EUR'],
          accounts: ['Demo Spain Checking'],
        },
        {
          group_key: 'demo bizum friend split',
          display_name: 'Demo Bizum Friend Split',
          sample_merchant: 'Demo Bizum Friend Split',
          sample_description: 'BIZUM ENVIADO A DEMO FRIEND',
          suggested_pattern: 'Demo Bizum Friend Split',
          tx_count: 1,
          tx_ids: [103],
          tx_ids_truncated: false,
          total_usd: 114,
          total_eur: 100,
          share_of_uncategorized_pct: 33.3,
          latest_date: '2026-11-22',
          currencies: ['EUR'],
          accounts: ['Demo Spain Checking'],
        },
      ],
      available_categories: ['Groceries', 'Dining', 'Home Improvement', 'Gifts & Donations', 'Transfer'],
    };

    render(
      <SpendingTab
        spending={uncatSpending}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={onChangeFilters}
        onRefresh={onRefresh}
      />,
    );

    expect(screen.getByRole('region', { name: /Uncategorized Spending Triage/i })).toBeInTheDocument();
    expect(screen.getByText(/97\.7% of living spend categorized/i)).toBeInTheDocument();

    // 1. Save Rule for Demo Artisan Workshop
    fireEvent.change(screen.getByLabelText('Triage category for Demo Artisan Workshop'), {
      target: { value: 'Home Improvement' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save Rule for Demo Artisan Workshop' }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'Demo Artisan Workshop',
        category: 'Home Improvement',
        tx_type: null,
      });
      expect(onRefresh).toHaveBeenCalledTimes(1);
    });

    // 2. Only These with custom category for Demo Bizum Friend Split
    fireEvent.change(screen.getByLabelText('Triage category for Demo Bizum Friend Split'), {
      target: { value: '__custom__' },
    });
    fireEvent.change(screen.getByLabelText('Triage custom category for Demo Bizum Friend Split'), {
      target: { value: 'Family Split' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Categorize only these for Demo Bizum Friend Split' }));

    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [103],
        category: 'Family Split',
        tx_type: null,
        lock: true,
      });
      expect(onRefresh).toHaveBeenCalledTimes(2);
    });

    // 3. Suggest Rules in Chat handoff
    fireEvent.click(screen.getByRole('button', { name: /Suggest Rules in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridge.sendMessage).toHaveBeenCalledTimes(1);
    });
    // These groups carry only `accounts`, so both the cards and the chat context fall back to account names
    expect(screen.getAllByText('From: Demo Spain Checking')).toHaveLength(2);
    expect(bridge.updateModelContext).toHaveBeenCalledWith(
      expect.stringContaining('from="Demo Spain Checking"'),
    );

    // 4. Filter Uncategorized triggers server-side category filter
    fireEvent.click(screen.getByRole('button', { name: /Filter Uncategorized/i }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({
        window: '90D',
        include_pending: false,
        category: 'Uncategorized',
      });
    });
  });

  it('hides Suggest Rules in Chat when canMessage is false', () => {
    const uncatSpending: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 100,
        total_eur: 88,
        share_pct: 1.0,
        tx_count: 1,
        group_count: 1,
        total_spend_tx_count: 10,
        categorized_tx_count: 9,
        categorized_pct: 90.0,
      },
    };
    render(
      <SpendingTab
        spending={uncatSpending}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ canMessage: false })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );
    expect(screen.queryByRole('button', { name: /Suggest Rules in Chat/i })).not.toBeInTheDocument();
  });

  it('supports inline row categorization, custom row category, Manual unlock, Transfer toggle, and bulk categorization', async () => {
    const bridge = makeBridge();
    const onRefresh = vi.fn(async () => {});
    const withLocked: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      transactions: [
        { ...SAMPLE_SPENDING.transactions[0], category_locked: true },
        { ...SAMPLE_SPENDING.transactions[1], category: 'Uncategorized', category_locked: false },
      ],
    };

    render(
      <SpendingTab
        spending={withLocked}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // Inline row select immediately calls app_categorize_transactions
    fireEvent.change(screen.getByLabelText('Category for Fiber Internet Co'), {
      target: { value: 'Utilities' },
    });
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [2],
        category: 'Utilities',
        tx_type: null,
        lock: true,
      });
    });

    // Inline row + Custom... flow (Escape cancels, Enter / Save commits)
    fireEvent.change(screen.getByLabelText('Category for Fiber Internet Co'), {
      target: { value: '__custom__' },
    });
    const customInput = screen.getByLabelText('Custom category for Fiber Internet Co');
    fireEvent.keyDown(customInput, { key: 'Escape' });
    expect(screen.queryByLabelText('Custom category for Fiber Internet Co')).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Category for Fiber Internet Co'), {
      target: { value: '__custom__' },
    });
    fireEvent.change(screen.getByLabelText('Custom category for Fiber Internet Co'), {
      target: { value: 'Home Fiber' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Save custom category for Fiber Internet Co' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [2],
        category: 'Home Fiber',
        tx_type: null,
        lock: true,
      });
    });

    // Unlock Manual override on Mercadona (already tx_type='spend' -> sends tx_type: null to preserve refunds)
    fireEvent.click(screen.getByRole('button', { name: 'Unlock automatic rules for Mercadona' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [1],
        category: 'Uncategorized',
        tx_type: null,
        lock: false,
      });
    });

    // Mark row as Transfer
    fireEvent.click(screen.getByRole('button', { name: 'Mark Fiber Internet Co as transfer' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [2],
        category: 'Transfer',
        tx_type: 'transfer',
        lock: true,
      });
    });

    // Bulk multi-select prunes hidden rows when client search filters one out
    fireEvent.click(screen.getByLabelText('Select Mercadona'));
    fireEvent.click(screen.getByLabelText('Select Fiber Internet Co'));
    fireEvent.change(screen.getByLabelText('Search transactions'), { target: { value: 'Mercadona' } });
    expect(screen.getByText(/1 transaction selected/i)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Search transactions'), { target: { value: '' } });

    fireEvent.click(screen.getByLabelText('Select Fiber Internet Co'));
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Shopping' } });
    fireEvent.click(screen.getByRole('button', { name: /Apply to 2/i }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [1, 2],
        category: 'Shopping',
        tx_type: null,
        lock: true,
      });
    });
  });

  it('shows internal transfer rows when Transfer category filter is active and unlocks on Restore', async () => {
    const bridge = makeBridge();
    const onRefresh = vi.fn(async () => {});
    const transferReport: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      active_category_filter: 'Transfer',
      transactions: [
        SAMPLE_SPENDING.transactions[2], // is_internal_transfer: true
        {
          id: 4,
          account_id: 'demo_us_bank',
          account_name: 'Demo US Checking',
          booking_date: '2026-11-12',
          merchant: 'Unmatched Brokerage Wire',
          description: 'Wire out',
          category: 'Transfer',
          category_locked: true,
          tx_type: 'transfer',
          amount_local: -500.0,
          currency: 'USD',
          amount_usd: -500.0,
          amount_eur: -438.6,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    render(
      <SpendingTab
        spending={transferReport}
        currency="USD"
        filters={{ window: '90D', include_pending: false, category: 'Transfer' }}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // Paired internal transfer is visible without manually toggling Show Internal Transfers
    expect(screen.getByText('Wise FX Transfer')).toBeInTheDocument();
    expect(screen.getByText('Unmatched Brokerage Wire')).toBeInTheDocument();

    // Restore on manual Transfer row reverts to Uncategorized + spend + lock:false
    fireEvent.click(screen.getByRole('button', { name: 'Restore Unmatched Brokerage Wire to living spend' }));
    await waitFor(() => {
      expect(bridge.callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [4],
        category: 'Uncategorized',
        tx_type: 'spend',
        lock: false,
      });
      expect(onRefresh).toHaveBeenCalledTimes(1);
    });
  });

  it('ignores stale app_preview_category_rule responses when pattern changes mid-flight', async () => {
    const deferred: { resolve: ((val: Record<string, unknown>) => void) | null } = { resolve: null };
    const callServerTool = vi.fn(
      () =>
        new Promise<Record<string, unknown>>((resolve) => {
          deferred.resolve = resolve;
        }),
    );
    render(
      <SpendingTab
        spending={SAMPLE_SPENDING}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    const patternInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i);
    const testBtn = screen.getByRole('button', { name: 'Test Rule Pattern' });
    fireEvent.change(patternInput, { target: { value: 'OldPattern' } });
    fireEvent.click(testBtn);
    expect(testBtn).toBeDisabled();
    // User edits pattern before preview resolves -> Test button immediately recovers (never stuck)
    fireEvent.change(patternInput, { target: { value: 'NewPattern' } });
    expect(testBtn).toBeEnabled();
    expect(deferred.resolve).not.toBeNull();
    deferred.resolve?.({
      valid: true,
      error: null,
      pattern: 'OldPattern',
      match_count: 9,
      uncategorized_match_count: 9,
      already_categorized_match_count: 0,
      locked_match_count: 0,
      sample_matches: [],
    });

    await new Promise((r) => setTimeout(r, 20));
    expect(screen.queryByText(/Matches 9/i)).not.toBeInTheDocument();
    expect(testBtn).toBeEnabled();
  });

  it('supports rule Test preview, Edit existing rule with rule_id, and inline-confirmed Delete rule', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_preview_category_rule') {
        return {
          valid: true,
          error: null,
          pattern: 'mercadona|carrefour',
          match_count: 3,
          uncategorized_match_count: 2,
          already_categorized_match_count: 1,
          locked_match_count: 0,
          sample_matches: [
            {
              id: 1,
              booking_date: '2026-11-24',
              account_name: 'Demo Spain Checking',
              merchant: 'Mercadona',
              description: 'Mercadona Supermarket',
              category: 'Uncategorized',
              tx_type: 'spend',
              amount_local: -140.5,
              currency: 'EUR',
            },
          ],
        };
      }
      return { ok: true };
    });
    const bridge = makeBridge({ callServerTool });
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

    // 1. Edit existing rule -> Test preview -> Update Rule with rule_id
    fireEvent.click(screen.getByRole('button', { name: 'Edit rule mercadona|carrefour' }));
    expect(screen.getByText(/Editing Rule #10/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Test Rule Pattern' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_preview_category_rule', {
        pattern: 'mercadona|carrefour',
        window: '90D',
        include_pending: false,
      });
      expect(screen.getByText(/2 Uncategorized, 1 already categorized/i)).toBeInTheDocument();
    });

    fireEvent.change(screen.getByLabelText(/^Category$/i), { target: { value: 'Supermarkets' } });
    fireEvent.click(screen.getByRole('button', { name: /Update Rule/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'mercadona|carrefour',
        category: 'Supermarkets',
        tx_type: 'spend',
        rule_id: 10,
      });
      expect(onRefresh).toHaveBeenCalledTimes(1);
    });

    // 2. Two-step inline-confirmed Delete Rule
    fireEvent.click(screen.getByRole('button', { name: 'Delete rule mercadona|carrefour' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm delete rule mercadona|carrefour' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_delete_category_rule', {
        rule_id: 10,
        recategorize: true,
      });
      expect(onRefresh).toHaveBeenCalledTimes(2);
    });
  });

  it('triggers server-side category filter via Uncategorized Only button, dropdown, and Top Categories clicks', async () => {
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

    fireEvent.click(screen.getByRole('button', { name: /Uncategorized Only/i }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({
        window: '90D',
        include_pending: false,
        category: 'Uncategorized',
      });
    });

    fireEvent.change(screen.getByLabelText('Filter by Category'), { target: { value: 'Dining' } });
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({
        window: '90D',
        include_pending: false,
        category: 'Dining',
      });
    });

    fireEvent.click(screen.getByRole('button', { name: 'Housing' }));
    await waitFor(() => {
      expect(onChangeFilters).toHaveBeenCalledWith({
        window: '90D',
        include_pending: false,
        category: 'Housing',
      });
    });
  });

  it('syncs Transfer category <-> tx_type across inline, triage, and bulk controls and restores manual transfers on category change', async () => {
    const callServerTool = vi.fn(async () => ({ ok: true, skipped_pending_tx_type_count: 1 }));
    const onRefresh = vi.fn(async () => {});
    const spendingWithManualTransfer: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 132,
        total_eur: 120,
        share_pct: 5.0,
        tx_count: 2,
        group_count: 1,
        total_spend_tx_count: 20,
        categorized_tx_count: 18,
        categorized_pct: 95.0,
      },
      uncategorized_groups: [
        {
          group_key: 'demo artisan workshop',
          display_name: 'Demo Artisan Workshop',
          sample_merchant: 'COMPRA TARJ. 4921 Demo Artisan Workshop #412',
          sample_description: 'Demo Artisan Workshop',
          suggested_pattern: 'Demo Artisan Workshop',
          tx_count: 2,
          total_usd: 132,
          total_eur: 120,
          share_of_uncategorized_pct: 100,
          latest_date: '2026-11-24',
          currencies: ['EUR'],
          accounts: ['Demo Spain Checking'],
          tx_ids: [88, 89],
          tx_ids_truncated: false,
        },
      ],
      transactions: [
        ...SAMPLE_SPENDING.transactions,
        {
          id: 88,
          account_id: 'eu_checking',
          account_name: 'Demo Spain Checking',
          booking_date: '2026-11-24',
          merchant: 'Demo Artisan Workshop',
          description: 'Workshop purchase',
          category: 'Uncategorized',
          category_locked: false,
          tx_type: 'spend',
          amount_local: -65,
          currency: 'EUR',
          amount_usd: -71.5,
          amount_eur: -65,
          is_internal_transfer: false,
          is_recurring: false,
        },
        {
          id: 99,
          account_id: 'eu_checking',
          account_name: 'Demo Spain Checking',
          booking_date: '2026-11-23',
          merchant: 'Unmatched Wire',
          description: 'External Wire',
          category: 'Transfer',
          category_locked: true,
          tx_type: 'transfer',
          amount_local: -200,
          currency: 'EUR',
          amount_usd: -220,
          amount_eur: -200,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    render(
      <SpendingTab
        spending={spendingWithManualTransfer}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // 1. Selecting 'Transfer' in inline dropdown on spend row sets tx_type: 'transfer'
    fireEvent.change(screen.getByLabelText('Category for Demo Artisan Workshop'), {
      target: { value: 'Transfer' },
    });
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [88],
        category: 'Transfer',
        tx_type: 'transfer',
        lock: true,
      });
      expect(screen.getByText(/1 pending row kept pending until posted/i)).toBeInTheDocument();
    });

    // 2. Changing manual transfer row inline category to 'Groceries' restores tx_type: 'spend'
    fireEvent.change(screen.getByLabelText('Category for Unmatched Wire'), {
      target: { value: 'Groceries' },
    });
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [99],
        category: 'Groceries',
        tx_type: 'spend',
        lock: true,
      });
    });

    // 3. Selecting 'Transfer' in Triage auto-selects tx_type='transfer'
    fireEvent.change(screen.getByLabelText('Triage category for Demo Artisan Workshop'), {
      target: { value: 'Transfer' },
    });
    expect(
      (screen.getByLabelText('Triage type for Demo Artisan Workshop') as HTMLSelectElement).value,
    ).toBe('transfer');

    // 3b. Typing a custom transfer category after picking Transfer (Exclude) preserves txType='transfer'
    fireEvent.change(screen.getByLabelText('Triage category for Demo Artisan Workshop'), {
      target: { value: '__custom__' },
    });
    fireEvent.change(screen.getByLabelText('Triage type for Demo Artisan Workshop'), {
      target: { value: 'transfer' },
    });
    fireEvent.change(screen.getByLabelText('Triage custom category for Demo Artisan Workshop'), {
      target: { value: 'Brokerage Funding' },
    });
    expect(
      (screen.getByLabelText('Triage type for Demo Artisan Workshop') as HTMLSelectElement).value,
    ).toBe('transfer');

    // 4. Selecting 'Transfer' in Bulk bar auto-selects tx_type='transfer', and typing custom transfer keeps it
    fireEvent.click(screen.getByLabelText('Select Mercadona'));
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Transfer' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('transfer');
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: '__custom__' } });
    fireEvent.change(screen.getByLabelText('Bulk Transaction Type'), { target: { value: 'transfer' } });
    fireEvent.change(screen.getByLabelText('Bulk Custom Category'), { target: { value: 'Brokerage Funding' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('transfer');
  });

  it('shows Regex prefill when suggested_pattern is empty, discloses truncated Only First label, generates self-matching client patterns, and clears rulePreview on window change', async () => {
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_preview_category_rule') {
        return {
          valid: true,
          error: null,
          pattern: 'CARREFOUR.{0,24}?MADRID',
          match_count: 2,
          uncategorized_match_count: 2,
          already_categorized_match_count: 0,
          locked_match_count: 0,
          sample_matches: [],
        };
      }
      return { ok: true };
    });

    const specialSpending: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 1450,
        total_eur: 1318,
        share_pct: 9.7,
        tx_count: 145,
        group_count: 1,
        total_spend_tx_count: 200,
        categorized_tx_count: 55,
        categorized_pct: 90.3,
      },
      uncategorized_groups: [
        {
          group_key: 'la 24h',
          display_name: 'LA 24H',
          sample_merchant: 'LA 24H',
          sample_description: 'COMPRA TARJ. 1234 LA 24H',
          suggested_pattern: '',
          tx_count: 145,
          total_usd: 1450,
          total_eur: 1318,
          share_of_uncategorized_pct: 100,
          latest_date: '2026-11-20',
          currencies: ['EUR'],
          accounts: ['Demo Spain Checking'],
          tx_ids: [101, 102],
          tx_ids_truncated: true,
        },
      ],
      transactions: [
        ...SAMPLE_SPENDING.transactions,
        {
          id: 55,
          account_id: 'eu_checking',
          account_name: 'Demo Spain Checking',
          booking_date: '2026-11-22',
          merchant: 'EL CORTE INGLES #042 MADRID CENTRO',
          description: 'EL CORTE INGLES #042 MADRID CENTRO',
          category: 'Uncategorized',
          category_locked: false,
          tx_type: 'spend',
          amount_local: -44,
          currency: 'EUR',
          amount_usd: -48.4,
          amount_eur: -44,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    const { rerender } = render(
      <SpendingTab
        spending={specialSpending}
        currency="USD"
        filters={{ window: '30D', include_pending: false, category: 'Transfer' }}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // 1. Show Internal Transfers checkbox is checked & disabled while filtering Transfer
    const internalToggle = screen.getByLabelText(/Show Internal Transfers/i) as HTMLInputElement;
    expect(internalToggle.checked).toBe(true);
    expect(internalToggle).toBeDisabled();

    // 2. Empty suggested_pattern STILL exposes Regex button and truncated button discloses exact cap
    expect(screen.getByRole('button', { name: 'Edit regex for LA 24H' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Categorize only these for LA 24H' })).toHaveTextContent(
      'Only First 2 of 145',
    );

    // 3. Create Rule on multi-word mid-string store number generates a self-matching pattern within server quantifier budget
    fireEvent.click(screen.getByRole('button', { name: 'Create Rule for EL CORTE INGLES #042 MADRID CENTRO' }));
    const patternInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i) as HTMLInputElement;
    expect(patternInput.value).toBe('EL CORTE INGLES.{0,16}?MADRID CENTRO');
    expect(new RegExp(patternInput.value, 'i').test('EL CORTE INGLES #042 MADRID CENTRO')).toBe(true);
    expect(patternInput.value.length).toBeLessThanOrEqual(180);

    // 4. Test preview appears, then clears immediately when window prop changes
    fireEvent.click(screen.getByRole('button', { name: 'Test Rule Pattern' }));
    await waitFor(() => {
      expect(screen.getByText(/Pattern preview \(30D/i)).toBeInTheDocument();
    });

    rerender(
      <SpendingTab
        spending={specialSpending}
        currency="USD"
        filters={{ window: 'ALL', include_pending: false }}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );
    expect(screen.queryByText(/Pattern preview/i)).not.toBeInTheDocument();
  });

  it('syncs Transfer/FX Conversion in Rule Editor, preserves positive credit-card refunds on unlock, clears Bulk custom Transfer on switch/Escape, and keeps/clears triageFeedback cleanly', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'ok' }));
    const onRefresh = vi.fn(async () => {});
    const onChangeFilters = vi.fn(async () => {});

    const refundAndUncatSpending: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 50,
        total_eur: 45,
        share_pct: 2.0,
        tx_count: 1,
        group_count: 1,
        total_spend_tx_count: 10,
        categorized_tx_count: 9,
        categorized_pct: 98.0,
      },
      uncategorized_groups: [
        {
          group_key: 'last shop',
          display_name: 'Last Shop',
          sample_merchant: 'Last Shop',
          sample_description: 'Last Shop',
          suggested_pattern: 'Last Shop',
          tx_count: 1,
          total_usd: 50,
          total_eur: 45,
          share_of_uncategorized_pct: 100,
          latest_date: '2026-11-25',
          currencies: ['USD'],
          accounts: ['Demo US Credit Card'],
          tx_ids: [77],
          tx_ids_truncated: false,
        },
      ],
      transactions: [
        ...SAMPLE_SPENDING.transactions,
        {
          id: 77,
          account_id: 'demo_us_card',
          account_name: 'Demo US Credit Card',
          booking_date: '2026-11-25',
          merchant: 'Store Refund',
          description: 'Positive credit-card refund',
          category: 'Shopping',
          category_locked: true,
          tx_type: 'spend',
          amount_local: 85.0,
          currency: 'USD',
          amount_usd: 85.0,
          amount_eur: 74.56,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    const { rerender } = render(
      <SpendingTab
        spending={refundAndUncatSpending}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={onChangeFilters}
        onRefresh={onRefresh}
      />,
    );

    // 1. Rule Editor: typing 'Transfer' auto-selects tx_type='transfer' and saves with tx_type: 'transfer'
    fireEvent.change(screen.getByLabelText(/Regex \/ Merchant Pattern/i), { target: { value: 'Wire Out' } });
    fireEvent.change(screen.getByLabelText(/^Category$/i), { target: { value: 'Transfer' } });
    expect((screen.getByLabelText(/Rule Transaction Type/i) as HTMLSelectElement).value).toBe('transfer');
    fireEvent.click(screen.getByRole('button', { name: /^Save Rule$/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'Wire Out',
        category: 'Transfer',
        tx_type: 'transfer',
      });
    });

    // 2. Unlocking positive credit-card refund sends tx_type: null (does NOT corrupt into 'income')
    fireEvent.click(screen.getByRole('button', { name: 'Unlock automatic rules for Store Refund' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [77],
        category: 'Uncategorized',
        tx_type: null,
        lock: false,
      });
    });

    // 3. Bulk bar switching from + Custom ('Transfer') to 'Groceries' clears bulkTxType back to '',
    //    and switching from 'Transfer' -> '+ Custom category...' also clears bulkTxType so custom spending isn't marked transfer
    fireEvent.click(screen.getByLabelText('Select Mercadona'));
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: '__custom__' } });
    fireEvent.change(screen.getByLabelText('Bulk Custom Category'), { target: { value: 'Transfer' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('transfer');
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Groceries' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('');

    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Transfer' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('transfer');
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: '__custom__' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('');
    fireEvent.change(screen.getByLabelText('Bulk Custom Category'), { target: { value: 'Kids Activities' } });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('');
    fireEvent.keyDown(screen.getByLabelText('Bulk Custom Category'), { key: 'Escape' });
    expect((screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement).value).toBe('');

    // 4. Filter Uncategorized clears stale searchQuery
    fireEvent.change(screen.getByLabelText(/Search transactions/i), { target: { value: 'Mercadona' } });
    fireEvent.click(screen.getByRole('button', { name: /Filter Uncategorized/i }));
    expect((screen.getByLabelText(/Search transactions/i) as HTMLInputElement).value).toBe('');

    // 5. Triage last-group feedback stays visible when tx_count drops to 0, and clears on rule delete
    fireEvent.change(screen.getByLabelText('Triage category for Last Shop'), { target: { value: 'Shopping' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save Rule for Last Shop' }));
    await waitFor(() => {
      expect(screen.getByText(/Saved rule 'Last Shop' → 'Shopping'/i)).toBeInTheDocument();
    });

    const zeroUncatSpending: SpendingAnalysisReport = {
      ...refundAndUncatSpending,
      uncategorized_summary: { ...refundAndUncatSpending.uncategorized_summary!, tx_count: 0, group_count: 0 },
      uncategorized_groups: [],
      transactions: [],
      transactions_total_count: 2,
      transactions_filtered_count: 0,
    };
    rerender(
      <SpendingTab
        spending={zeroUncatSpending}
        currency="USD"
        filters={{ window: '90D', include_pending: false, category: 'Uncategorized' }}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={onChangeFilters}
        onRefresh={onRefresh}
      />,
    );
    expect(screen.getByText(/Saved rule 'Last Shop' → 'Shopping'/i)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show All Transactions' })).toBeInTheDocument();

    // Deleting a rule clears triageFeedback so it never resurrects if uncategorized items reappear
    fireEvent.click(screen.getByRole('button', { name: 'Delete rule mercadona|carrefour' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm delete rule mercadona|carrefour' }));
    await waitFor(() => {
      expect(screen.queryByText(/Saved rule 'Last Shop'/i)).not.toBeInTheDocument();
    });
  });

  it('handles 4-segment .{0,16}? suggestion, visible Bulk FX Conversion option, direct Transfer<->FX switches, internal-transfer note, async delete focus, and duplicate ARIA disambiguation', async () => {
    const deferredRefresh: { resolve: (() => void) | null } = { resolve: null };
    let holdNextRefresh = false;
    const onRefresh = vi.fn(async () => {
      if (holdNextRefresh) {
        holdNextRefresh = false;
        await new Promise<void>((resolve) => {
          deferredRefresh.resolve = resolve;
        });
      }
    });
    const callServerTool = vi.fn(async (name: string) => {
      if (name === 'app_categorize_transactions') {
        return {
          status: 'updated',
          updated_count: 1,
          skipped_pending_tx_type_count: 0,
          skipped_internal_transfer_tx_type_count: 1,
        };
      }
      if (name === 'app_delete_category_rule') {
        return { status: 'deleted', rule_id: 1 };
      }
      return { status: 'ok' };
    });

    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      // Deliberately omit 'FX Conversion' from server available_categories to test defensive Bulk/Triage option rendering
      available_categories: ['Groceries', 'Dining', 'Transfer'],
      uncategorized_summary: {
        total_usd: 90,
        total_eur: 78.95,
        share_pct: 5.0,
        tx_count: 1,
        group_count: 1,
        total_spend_tx_count: 5,
        categorized_tx_count: 4,
        categorized_pct: 95.0,
      },
      uncategorized_groups: [
        {
          group_key: 'wise fx',
          display_name: 'Wise FX',
          sample_merchant: 'Wise FX',
          sample_description: 'Wise FX',
          suggested_pattern: 'Wise FX',
          tx_count: 1,
          total_usd: 90,
          total_eur: 78.95,
          share_of_uncategorized_pct: 100.0,
          latest_date: '2026-04-20',
          currencies: ['EUR'],
          accounts: ['Demo EU Checking'],
          tx_ids: [201],
          tx_ids_truncated: false,
        },
      ],
      transactions: [
        {
          id: 201,
          booking_date: '2026-04-20',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'ACME #11 COFFEE #22 MADRID #33 SHOP',
          description: 'Four dynamic segments',
          category: 'Uncategorized',
          category_locked: false,
          tx_type: 'spend',
          currency: 'EUR',
          amount_local: -45.0,
          amount_usd: -51.3,
          amount_eur: -45.0,
          is_internal_transfer: false,
          is_recurring: false,
        },
        {
          id: 202,
          booking_date: '2026-04-19',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'Duplicate Cafe',
          description: 'Morning coffee',
          category: 'Dining',
          category_locked: false,
          tx_type: 'spend',
          currency: 'EUR',
          amount_local: -5.5,
          amount_usd: -6.27,
          amount_eur: -5.5,
          is_internal_transfer: false,
          is_recurring: false,
        },
        {
          id: 203,
          booking_date: '2026-04-21',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'Duplicate Cafe',
          description: 'Afternoon coffee',
          category: 'Dining',
          category_locked: false,
          tx_type: 'spend',
          currency: 'EUR',
          amount_local: -12.0,
          amount_usd: -13.68,
          amount_eur: -12.0,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    render(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // 1. 4-segment Create Rule emits .{0,16}? (never .{0,24}?)
    fireEvent.click(screen.getByRole('button', { name: /Create Rule for ACME #11 COFFEE #22 MADRID #33 SHOP/i }));
    const patInput = screen.getByLabelText(/Regex \/ Merchant Pattern/i) as HTMLInputElement;
    expect(patInput.value).toContain('.{0,16}?');
    expect(patInput.value).not.toContain('.{0,24}?');

    // 2. Direct Transfer <-> FX Conversion switches work in Rule Editor and Triage
    const ruleCatInput = screen.getByLabelText(/^Category$/i) as HTMLInputElement;
    const ruleTypeSel = screen.getByLabelText(/Rule Transaction Type/i) as HTMLSelectElement;
    fireEvent.change(ruleCatInput, { target: { value: 'Transfer' } });
    expect(ruleTypeSel.value).toBe('transfer');
    fireEvent.change(ruleCatInput, { target: { value: 'FX Conversion' } });
    expect(ruleTypeSel.value).toBe('fx_conversion');
    fireEvent.change(ruleTypeSel, { target: { value: 'transfer' } });
    expect(ruleCatInput.value).toBe('Transfer');

    const triageCatSel = screen.getByLabelText('Triage category for Wise FX') as HTMLSelectElement;
    const triageTypeSel = screen.getByLabelText('Triage type for Wise FX') as HTMLSelectElement;
    fireEvent.change(triageTypeSel, { target: { value: 'fx_conversion' } });
    expect(triageCatSel.value).toBe('FX Conversion');
    fireEvent.change(triageCatSel, { target: { value: 'Transfer' } });
    expect(triageTypeSel.value).toBe('transfer');

    // 3. Duplicate merchant names get disambiguated ARIA labels with (date, localAmount)
    const dup1 = screen.getByLabelText(/Select Duplicate Cafe \(2026-04-19,/i);
    const dup2 = screen.getByLabelText(/Select Duplicate Cafe \(2026-04-21,/i);
    expect(dup1).toBeInTheDocument();
    expect(dup2).toBeInTheDocument();

    // 4. Bulk FX Conversion renders visible option even when omitted from available_categories,
    //    and surfaces skipped_internal_transfer_tx_type_count on Apply
    fireEvent.click(dup1);
    const bulkCatSel = screen.getByLabelText('Bulk Category') as HTMLSelectElement;
    const bulkTypeSel = screen.getByLabelText('Bulk Transaction Type') as HTMLSelectElement;
    fireEvent.change(bulkTypeSel, { target: { value: 'fx_conversion' } });
    expect(bulkCatSel.value).toBe('FX Conversion');
    expect(Array.from(bulkCatSel.options).some((o) => o.value === 'FX Conversion')).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /Apply to 1/i }));
    await waitFor(() => {
      expect(screen.getByText(/1 paired internal transfer kept as transfer/i)).toBeInTheDocument();
    });

    // 5. Async rule deletion restores focus to rulePatternRef ONLY after async onRefresh finishes & re-enables input
    holdNextRefresh = true;
    fireEvent.click(screen.getByRole('button', { name: 'Delete rule mercadona|carrefour' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm delete rule mercadona|carrefour' }));
    await waitFor(() => {
      expect(patInput).toBeDisabled();
    });
    deferredRefresh.resolve?.();
    await waitFor(() => {
      expect(patInput).not.toBeDisabled();
      expect(document.activeElement).toBe(patInput);
    });
  });

  it('keeps protected brokerage transfer legs read-only and excluded from Select All, and cancels rule delete on Escape', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'updated', updated_count: 1 }));
    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      transactions: [
        {
          id: 301,
          booking_date: '2026-04-22',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'Broker Funding Transfer',
          description: 'Checking leg',
          category: 'Transfer',
          category_locked: false,
          can_categorize: true,
          tx_type: 'transfer',
          currency: 'EUR',
          amount_local: -1000.0,
          amount_usd: -1140.0,
          amount_eur: -1000.0,
          is_internal_transfer: true,
          is_recurring: false,
        },
        {
          id: 302,
          booking_date: '2026-04-22',
          account_id: 'brk_taxable',
          account_name: 'Demo Taxable Brokerage',
          merchant: 'Broker Funding Transfer',
          description: 'Brokerage leg',
          category: 'Transfer',
          category_locked: true,
          can_categorize: false,
          tx_type: 'deposit',
          currency: 'EUR',
          amount_local: 1000.0,
          amount_usd: 1140.0,
          amount_eur: 1000.0,
          is_internal_transfer: true,
          is_recurring: false,
        },
      ],
    };

    render(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={{ window: '90D', include_pending: false, category: 'Transfer' }}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // Checking leg retains editable checkbox, category <select>, and Create Rule with exact disambiguated ARIA labels
    expect(screen.getByLabelText('Select Broker Funding Transfer (2026-04-22, -€1,000.00)')).toBeInTheDocument();
    expect(screen.getByLabelText('Category for Broker Funding Transfer (2026-04-22, -€1,000.00)')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Create Rule for Broker Funding Transfer (2026-04-22, -€1,000.00)' })).toBeInTheDocument();

    // Brokerage leg has no checkbox, no category <select>, no Manual unlock, no Create Rule, and shows read-only label
    const brokerageRow = screen.getByText('Demo Taxable Brokerage').closest('tr');
    expect(brokerageRow).not.toBeNull();
    expect(within(brokerageRow!).getByText('Brokerage (read-only)')).toBeInTheDocument();
    expect(within(brokerageRow!).queryAllByRole('checkbox')).toHaveLength(0);
    expect(within(brokerageRow!).queryAllByRole('combobox')).toHaveLength(0);
    expect(within(brokerageRow!).queryAllByRole('button')).toHaveLength(0);
    expect(screen.queryByLabelText('Select Broker Funding Transfer (2026-04-22, €1,000.00)')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Category for Broker Funding Transfer (2026-04-22, €1,000.00)')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Create Rule for Broker Funding Transfer (2026-04-22, €1,000.00)' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Unlock automatic rules for Broker Funding Transfer/i })).not.toBeInTheDocument();

    // Select All selects ONLY the checking leg (id 301), never the brokerage leg (id 302)
    fireEvent.click(screen.getByLabelText('Select all visible transactions'));
    expect(screen.getByText('1 transaction selected')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Transfer' } });
    fireEvent.click(screen.getByRole('button', { name: /Apply to 1/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_categorize_transactions',
        expect.objectContaining({ transaction_ids: [301] }),
      );
    });

    // Pressing Escape on inline rule-delete confirmation cancels and restores focus to Delete button
    fireEvent.click(screen.getByRole('button', { name: 'Delete rule mercadona|carrefour' }));
    const confirmBtn = screen.getByRole('button', { name: 'Confirm delete rule mercadona|carrefour' });
    fireEvent.keyDown(confirmBtn, { key: 'Escape' });
    expect(screen.queryByRole('button', { name: 'Confirm delete rule mercadona|carrefour' })).not.toBeInTheDocument();
    await waitFor(() => {
      expect(document.activeElement).toBe(
        screen.getByRole('button', { name: 'Delete rule mercadona|carrefour' }),
      );
    });
  });

  it('clears stale Triage customCategory on category switch, preserves chat actionError across refreshes with Dismiss, and aligns Create Rule prefill', async () => {
    const sendMessage = vi.fn(async () => {
      throw new Error('Chat offline');
    });
    const onChangeFilters = vi.fn(async () => {
      throw new Error('Filter boom');
    });
    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 90,
        total_eur: 78.95,
        share_pct: 5.0,
        tx_count: 1,
        group_count: 1,
        total_spend_tx_count: 5,
        categorized_tx_count: 4,
        categorized_pct: 95.0,
      },
      uncategorized_groups: [
        {
          group_key: 'acme shop',
          display_name: 'Acme Shop',
          sample_merchant: 'Acme Shop',
          sample_description: 'Acme Shop',
          suggested_pattern: 'Acme Shop',
          tx_count: 1,
          total_usd: 90,
          total_eur: 78.95,
          share_of_uncategorized_pct: 100.0,
          latest_date: '2026-04-20',
          currencies: ['EUR'],
          accounts: ['Demo EU Checking'],
          tx_ids: [401],
          tx_ids_truncated: false,
        },
      ],
      transactions: [
        {
          id: 401,
          booking_date: '2026-04-20',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'Lowercase Uncat Merchant',
          description: '',
          category: 'uncategorized',
          category_locked: false,
          tx_type: 'spend',
          currency: 'EUR',
          amount_local: -30.0,
          amount_usd: -34.2,
          amount_eur: -30.0,
          is_internal_transfer: false,
          is_recurring: false,
        },
        {
          id: 402,
          booking_date: '2026-04-21',
          account_id: 'chk_eu',
          account_name: 'Demo EU Checking',
          merchant: 'Auto Paired Transfer Leg',
          description: '',
          category: 'Transfer',
          category_locked: false,
          tx_type: 'spend',
          currency: 'EUR',
          amount_local: -200.0,
          amount_usd: -228.0,
          amount_eur: -200.0,
          is_internal_transfer: false,
          is_recurring: false,
        },
      ],
    };

    const { rerender } = render(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ sendMessage })}
        onChangeFilters={onChangeFilters}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // 1. Triage: + Custom ('Transfer') -> 'Groceries' -> '+ Custom' clears stale customCategory and keeps txType ''
    const triageCat = screen.getByLabelText('Triage category for Acme Shop') as HTMLSelectElement;
    const triageType = screen.getByLabelText('Triage type for Acme Shop') as HTMLSelectElement;
    fireEvent.change(triageCat, { target: { value: '__custom__' } });
    fireEvent.change(screen.getByLabelText('Triage custom category for Acme Shop'), {
      target: { value: 'Transfer' },
    });
    expect(triageType.value).toBe('transfer');
    fireEvent.change(triageCat, { target: { value: 'Groceries' } });
    expect(triageType.value).toBe('');
    fireEvent.change(triageCat, { target: { value: '__custom__' } });
    expect((screen.getByLabelText('Triage custom category for Acme Shop') as HTMLInputElement).value).toBe('');
    expect(triageType.value).toBe('');

    // Also: 'Transfer' -> '+ Custom' clears stale customCategory and resets txType ''
    fireEvent.change(triageCat, { target: { value: 'Transfer' } });
    expect(triageType.value).toBe('transfer');
    fireEvent.change(triageCat, { target: { value: '__custom__' } });
    expect(triageType.value).toBe('');

    // 2. handlePrefillRule handles lowercase 'uncategorized' as blank and infers 'transfer' on Transfer/spend rows
    fireEvent.click(screen.getByRole('button', { name: 'Create Rule for Lowercase Uncat Merchant' }));
    expect((screen.getByLabelText(/^Category$/i) as HTMLInputElement).value).toBe('');
    expect((screen.getByLabelText(/Rule Transaction Type/i) as HTMLSelectElement).value).toBe('');

    fireEvent.click(screen.getByRole('button', { name: 'Create Rule for Auto Paired Transfer Leg' }));
    expect((screen.getByLabelText(/^Category$/i) as HTMLInputElement).value).toBe('Transfer');
    expect((screen.getByLabelText(/Rule Transaction Type/i) as HTMLSelectElement).value).toBe('transfer');

    // 3. Filter actionError auto-clears on fresh spending prop, while chat actionError persists until Dismiss
    fireEvent.click(screen.getByRole('button', { name: '12M' }));
    await waitFor(() => {
      expect(screen.getByText(/Could not update spending filters: Filter boom/i)).toBeInTheDocument();
    });
    rerender(
      <SpendingTab
        spending={{ ...fixture }}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ sendMessage })}
        onChangeFilters={onChangeFilters}
        onRefresh={vi.fn(async () => {})}
      />,
    );
    await waitFor(() => {
      expect(screen.queryByText(/Could not update spending filters/i)).not.toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /Discuss Spending in Chat/i }));
    await waitFor(() => {
      expect(screen.getByText(/Could not send spending summary to chat: Chat offline/i)).toBeInTheDocument();
    });
    rerender(
      <SpendingTab
        spending={{ ...fixture }}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ sendMessage })}
        onChangeFilters={onChangeFilters}
        onRefresh={vi.fn(async () => {})}
      />,
    );
    expect(screen.getByText(/Could not send spending summary to chat: Chat offline/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Dismiss spending error' }));
    expect(screen.queryByText(/Could not send spending summary to chat/i)).not.toBeInTheDocument();
  });

  it('shows Property selector for property_expense/rent category rules and bulk categorization and forwards property_id', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'saved', updated_count: 1 }));
    const onRefresh = vi.fn(async () => {});
    const spendingWithProps: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      available_properties: [
        { id: 'prop_oak', name: '123 Oak St Rental', property_role: 'managed_rental' },
        { id: 'prop_cedar', name: '202 Cedar Ave', property_role: 'managed_rental' },
      ],
      category_rules: [
        {
          id: 99,
          pattern: 'OAKRIDGE HOA',
          category: 'HOA',
          tx_type: 'property_expense',
          property_id: 'prop_oak',
          priority: 100,
        },
      ],
    };

    render(
      <SpendingTab
        spending={spendingWithProps}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // 1. Rule Property dropdown hidden until tx_type is property_expense or rent
    expect(screen.queryByLabelText('Rule Property')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/Regex \/ Merchant Pattern/i), { target: { value: 'CEDAR HOA' } });
    fireEvent.change(screen.getByLabelText(/^Category$/i), { target: { value: 'HOA' } });
    fireEvent.change(screen.getByLabelText(/Rule Transaction Type/i), { target: { value: 'property_expense' } });
    const rulePropSelect = screen.getByLabelText('Rule Property') as HTMLSelectElement;
    fireEvent.change(rulePropSelect, { target: { value: 'prop_cedar' } });
    fireEvent.click(screen.getByRole('button', { name: /^Save Rule$/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'CEDAR HOA',
        category: 'HOA',
        tx_type: 'property_expense',
        property_id: 'prop_cedar',
      });
    });

    // 2. Bulk Property dropdown appears when bulk tx_type is 'rent'
    fireEvent.click(screen.getByLabelText(/Select Mercadona/i));
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Rental Income' } });
    fireEvent.change(screen.getByLabelText('Bulk Transaction Type'), { target: { value: 'rent' } });
    fireEvent.change(screen.getByLabelText('Bulk Property'), { target: { value: 'prop_oak' } });
    fireEvent.click(screen.getByRole('button', { name: /Apply to 1/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_categorize_transactions',
        expect.objectContaining({
          category: 'Rental Income',
          tx_type: 'rent',
          property_id: 'prop_oak',
          lock: true,
        }),
      );
    });

    // 3. Editing an existing property_expense rule and switching tx_type back to ordinary spend omits property_id
    fireEvent.click(screen.getByRole('button', { name: /Edit rule OAKRIDGE HOA/i }));
    expect((screen.getByLabelText('Rule Property') as HTMLSelectElement).value).toBe('prop_oak');
    fireEvent.change(screen.getByLabelText(/Rule Transaction Type/i), { target: { value: '' } });
    expect(screen.queryByLabelText('Rule Property')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Update Rule/i }));

    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        rule_id: 99,
        pattern: 'OAKRIDGE HOA',
        category: 'HOA',
        tx_type: null,
      });
    });
  });

  it('shows inline Property selector in Triage for Property Expense, passes property_id on Save Rule / Only These / Regex prefill, and displays excluded rental cash flows', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'ok' }));
    const onRefresh = vi.fn(async () => {});
    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      summary: {
        ...SAMPLE_SPENDING.summary,
        rental_cashflow_excluded_count: 3,
        rental_expenses_excluded_usd: 5200,
        rental_expenses_excluded_eur: 4561.4,
        rental_income_excluded_usd: 2400,
        rental_income_excluded_eur: 2105.26,
      },
      available_properties: [
        { id: 'prop_oak', name: '123 Oak St Rental', property_role: 'managed_rental' },
        { id: 'prop_home', name: 'Main Residence', property_role: 'primary_residence' },
      ],
      uncategorized_summary: {
        total_usd: 3600,
        total_eur: 3157.89,
        share_pct: 50.0,
        tx_count: 2,
        group_count: 2,
        total_spend_tx_count: 4,
        categorized_tx_count: 2,
        categorized_pct: 50.0,
      },
      uncategorized_groups: [
        {
          group_key: 'demo mortgage ach',
          display_name: 'Demo Mortgage ACH',
          sample_merchant: 'Demo Mortgage ACH',
          sample_description: 'Demo Mortgage ACH',
          suggested_pattern: 'Demo Mortgage ACH',
          tx_count: 1,
          total_usd: 1800,
          total_eur: 1578.95,
          share_of_uncategorized_pct: 50.0,
          latest_date: '2026-04-20',
          currencies: ['USD'],
          accounts: ['Demo US Checking'],
          tx_ids: [501],
          tx_ids_truncated: false,
        },
        {
          group_key: 'demo hoa pmt',
          display_name: 'Demo HOA PMT',
          sample_merchant: 'Demo HOA PMT',
          sample_description: 'Demo HOA PMT',
          suggested_pattern: 'Demo HOA PMT',
          tx_count: 1,
          total_usd: 300,
          total_eur: 263.16,
          share_of_uncategorized_pct: 8.3,
          latest_date: '2026-04-21',
          currencies: ['USD'],
          accounts: ['Demo US Checking'],
          tx_ids: [502],
          tx_ids_truncated: false,
        },
      ],
    };

    const { rerender } = render(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // 1. Excluded rental cash flows subtitle appears on the Internal & FX Transfers Excluded KPI card (USD & EUR)
    expect(screen.getByText(/\+3 rental cash flows \(\$5,200 out, \$2,400 in\) • Real Estate tab/i)).toBeInTheDocument();
    rerender(
      <SpendingTab
        spending={fixture}
        currency="EUR"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );
    expect(screen.getByText(/\+3 rental cash flows \(€4,561 out, €2,105 in\) • Real Estate tab/i)).toBeInTheDocument();
    rerender(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={onRefresh}
      />,
    );

    // 2. Selecting Property Expense reveals inline Triage Property dropdown with Rental/Primary labels
    expect(screen.queryByLabelText('Triage property for Demo Mortgage ACH')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Triage category for Demo Mortgage ACH'), {
      target: { value: 'Housing' },
    });
    fireEvent.change(screen.getByLabelText('Triage type for Demo Mortgage ACH'), {
      target: { value: 'property_expense' },
    });
    const triageProp = screen.getByLabelText('Triage property for Demo Mortgage ACH') as HTMLSelectElement;
    expect(triageProp).toBeInTheDocument();
    expect(screen.getByRole('option', { name: '123 Oak St Rental (Rental)' })).toBeInTheDocument();
    expect(screen.getByRole('option', { name: 'Main Residence (Primary)' })).toBeInTheDocument();
    fireEvent.change(triageProp, { target: { value: 'prop_oak' } });

    // 3. Clicking Regex carries selected property_id down into the Rule Editor
    fireEvent.click(screen.getByRole('button', { name: 'Edit regex for Demo Mortgage ACH' }));
    expect((screen.getByLabelText('Rule Property') as HTMLSelectElement).value).toBe('prop_oak');

    // 4. Clicking Save Rule in Triage passes property_id to app_update_category_rule
    fireEvent.click(screen.getByRole('button', { name: 'Save Rule for Demo Mortgage ACH' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        pattern: 'Demo Mortgage ACH',
        category: 'Housing',
        tx_type: 'property_expense',
        property_id: 'prop_oak',
      });
    });

    // 5. Switching txType away from property_expense hides & clears propertyId, and Only These forwards property_id when set
    fireEvent.change(screen.getByLabelText('Triage category for Demo HOA PMT'), {
      target: { value: 'Housing' },
    });
    fireEvent.change(screen.getByLabelText('Triage type for Demo HOA PMT'), {
      target: { value: 'property_expense' },
    });
    fireEvent.change(screen.getByLabelText('Triage property for Demo HOA PMT'), {
      target: { value: 'prop_oak' },
    });
    fireEvent.change(screen.getByLabelText('Triage type for Demo HOA PMT'), {
      target: { value: '' },
    });
    expect(screen.queryByLabelText('Triage property for Demo HOA PMT')).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Triage type for Demo HOA PMT'), {
      target: { value: 'property_expense' },
    });
    expect((screen.getByLabelText('Triage property for Demo HOA PMT') as HTMLSelectElement).value).toBe('');
    fireEvent.change(screen.getByLabelText('Triage property for Demo HOA PMT'), {
      target: { value: 'prop_oak' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Categorize only these for Demo HOA PMT' }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_categorize_transactions', {
        transaction_ids: [502],
        category: 'Housing',
        tx_type: 'property_expense',
        property_id: 'prop_oak',
        lock: true,
      });
    });
  });

  it('marks rental transactions excluded from burn and reports the exclusion in the chat context', async () => {
    const bridge = makeBridge();
    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      summary: {
        ...SAMPLE_SPENDING.summary,
        rental_cashflow_excluded_count: 2,
        rental_expenses_excluded_usd: 1800,
        rental_income_excluded_usd: 2400,
      },
      transactions: SAMPLE_SPENDING.transactions.map((tx, i) => ({ ...tx, is_rental_excluded: i === 0 })),
    };
    const renderTab = (spending: SpendingAnalysisReport) => (
      <SpendingTab
        spending={spending}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />
    );
    const { rerender } = render(renderTab(fixture));

    expect(screen.getAllByText('Rental (Excluded)')).toHaveLength(1);
    fireEvent.click(screen.getByRole('button', { name: /Discuss Spending in Chat/i }));
    await waitFor(() => expect(bridge.sendMessage).toHaveBeenCalledTimes(1));
    expect(bridge.updateModelContext).toHaveBeenLastCalledWith(
      expect.stringContaining('Rental Cash Flows Excluded: 2 ($1,800 out, $2,400 in)'),
    );

    rerender(renderTab(SAMPLE_SPENDING));
    expect(screen.queryByText('Rental (Excluded)')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Discuss Spending in Chat/i }));
    await waitFor(() => expect(bridge.sendMessage).toHaveBeenCalledTimes(2));
    expect(bridge.updateModelContext).toHaveBeenLastCalledWith(
      expect.not.stringContaining('Rental Cash Flows Excluded'),
    );
  });

  it('displays connection and account sources in Uncategorized Spending Triage, truncating >2 on the card but not in chat context', async () => {
    const bridge = makeBridge();
    const fixture: SpendingAnalysisReport = {
      ...SAMPLE_SPENDING,
      uncategorized_summary: {
        total_usd: 500,
        total_eur: 438.6,
        share_pct: 25.0,
        tx_count: 4,
        group_count: 2,
        total_spend_tx_count: 8,
        categorized_tx_count: 4,
        categorized_pct: 50.0,
      },
      uncategorized_groups: [
        {
          group_key: 'single source',
          display_name: 'Single Source Vendor',
          sample_merchant: 'Single Source Vendor',
          sample_description: 'Single Source Vendor',
          suggested_pattern: 'Single Source Vendor',
          tx_count: 1,
          tx_ids: [601],
          tx_ids_truncated: false,
          total_usd: 200,
          total_eur: 175.44,
          share_of_uncategorized_pct: 40.0,
          latest_date: '2026-04-20',
          currencies: ['USD'],
          accounts: ['OFX Checking (...1111)'],
          connections: ['Demo Alpha Bank'],
          sources: ['Demo Alpha Bank · OFX Checking (...1111)'],
        },
        {
          group_key: 'multi source',
          display_name: 'Multi Source Vendor',
          sample_merchant: 'Multi Source Vendor',
          sample_description: 'Multi Source Vendor',
          suggested_pattern: 'Multi Source Vendor',
          tx_count: 3,
          tx_ids: [602, 603, 604],
          tx_ids_truncated: false,
          total_usd: 300,
          total_eur: 263.16,
          share_of_uncategorized_pct: 60.0,
          latest_date: '2026-04-21',
          currencies: ['USD', 'EUR'],
          accounts: ['Checking A', 'Checking B', 'Checking C'],
          connections: ['Bank A', 'Bank B', 'Bank C'],
          sources: ['Bank A · Checking A', 'Bank B · Checking B', 'Bank C · Checking C'],
        },
      ],
    };

    render(
      <SpendingTab
        spending={fixture}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={bridge}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    expect(screen.getByText('From: Demo Alpha Bank · OFX Checking (...1111)')).toBeInTheDocument();
    const multiEl = screen.getByText('From: Bank A · Checking A, Bank B · Checking B (+1 more)');
    expect(multiEl).toBeInTheDocument();
    expect(multiEl).toHaveAttribute('title', 'Bank A · Checking A, Bank B · Checking B, Bank C · Checking C');

    fireEvent.click(screen.getByRole('button', { name: /Suggest Rules in Chat/i }));
    await waitFor(() => {
      expect(bridge.updateModelContext).toHaveBeenCalledWith(
        expect.stringContaining('from="Bank A · Checking A, Bank B · Checking B, Bank C · Checking C"'),
      );
    });
  });

  it('keeps a sold rental linked when its rule is edited and offers sold rentals in every property picker', async () => {
    const callServerTool = vi.fn(async () => ({ status: 'saved', updated_count: 1 }));
    render(
      <SpendingTab
        spending={{
          ...SAMPLE_SPENDING,
          available_properties: [],
          sold_properties: [
            { id: 'prop_oak', name: 'Demo Oak Rental', property_role: 'managed_rental' },
            { id: 'prop_home', name: 'Demo Old Home', property_role: 'primary_residence' },
          ],
          uncategorized_summary: {
            total_usd: 150,
            total_eur: 136.36,
            share_pct: 10,
            tx_count: 1,
            group_count: 1,
            total_spend_tx_count: 10,
            categorized_tx_count: 9,
            categorized_pct: 90,
          },
          uncategorized_groups: [
            {
              group_key: 'oak_triage',
              display_name: 'Oak Utility',
              sample_merchant: 'Oak Utility',
              sample_description: 'Oak Utility Bill',
              suggested_pattern: 'OAK UTILITY',
              tx_count: 1,
              tx_ids: [101],
              total_usd: 150,
              total_eur: 136.36,
              share_of_uncategorized_pct: 100,
              latest_date: '2026-04-05',
              currencies: ['USD'],
              accounts: ['Checking'],
              connections: ['Demo Bank'],
              sources: ['Demo Bank · Checking'],
            },
          ],
          transactions: [
            ...SAMPLE_SPENDING.transactions,
            {
              id: 777,
              account_id: 'chk_1',
              booking_date: '2026-04-06',
              account_name: 'Checking',
              merchant: 'OAKRIDGE HOA',
              description: 'Final HOA bill',
              category: 'HOA',
              tx_type: 'property_expense',
              property_id: 'prop_oak',
              is_rental_excluded: true,
              amount_local: -150,
              currency: 'USD',
              amount_usd: -150,
              amount_eur: -136.36,
              is_internal_transfer: false,
              is_recurring: false,
              category_locked: false,
              can_categorize: true,
            },
          ],
          category_rules: [
            {
              id: 99,
              pattern: 'OAKRIDGE HOA',
              category: 'HOA',
              tx_type: 'property_expense',
              property_id: 'prop_oak',
              priority: 100,
            },
          ],
        }}
        currency="USD"
        filters={DEFAULT_FILTERS}
        bridge={makeBridge({ callServerTool })}
        onChangeFilters={vi.fn(async () => {})}
        onRefresh={vi.fn(async () => {})}
      />,
    );

    // Triage picker keeps Primary vs Rental clear on sold properties
    fireEvent.change(screen.getByLabelText('Triage type for Oak Utility'), {
      target: { value: 'property_expense' },
    });
    const triageProperty = screen.getByLabelText('Triage property for Oak Utility') as HTMLSelectElement;
    expect(within(triageProperty).getByText('Demo Oak Rental (Rental, sold)')).toBeInTheDocument();
    expect(within(triageProperty).getByText('Demo Old Home (Primary, sold)')).toBeInTheDocument();

    // Both the rule chip and the linked transaction row badge show the sold property name, not the raw ID
    expect(screen.getAllByText('Demo Oak Rental (sold)')).toHaveLength(2);

    fireEvent.click(screen.getByRole('button', { name: /Edit rule OAKRIDGE HOA/i }));
    const ruleProperty = screen.getByLabelText('Rule Property') as HTMLSelectElement;
    expect(ruleProperty.value).toBe('prop_oak');
    expect(within(ruleProperty).getByText('Property: Demo Oak Rental (sold)')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(/^Category$/i), { target: { value: 'HOA Dues' } });
    fireEvent.click(screen.getByRole('button', { name: /Update Rule/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith('app_update_category_rule', {
        rule_id: 99,
        pattern: 'OAKRIDGE HOA',
        category: 'HOA Dues',
        tx_type: 'property_expense',
        property_id: 'prop_oak',
      });
    });

    fireEvent.click(screen.getByLabelText(/Select Mercadona/i));
    fireEvent.change(screen.getByLabelText('Bulk Category'), { target: { value: 'Housing' } });
    fireEvent.change(screen.getByLabelText('Bulk Transaction Type'), { target: { value: 'property_expense' } });
    fireEvent.change(screen.getByLabelText('Bulk Property'), { target: { value: 'prop_oak' } });
    fireEvent.click(screen.getByRole('button', { name: /Apply to 1/i }));
    await waitFor(() => {
      expect(callServerTool).toHaveBeenCalledWith(
        'app_categorize_transactions',
        expect.objectContaining({ tx_type: 'property_expense', property_id: 'prop_oak' }),
      );
    });
  });
});
