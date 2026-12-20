import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { AccountsTab } from '../components/AccountsTab';
import { AccountsOverviewReport } from '../types';
import { makeBridge } from './fixtures';

const SAMPLE_OVERVIEW: AccountsOverviewReport = {
  as_of_date: '2026-12-05',
  display_currency: 'USD',
  fx_usd_per_eur: 1.14,
  fx_as_of: '2026-12-05',
  fx_warnings: [],
  totals: {
    brokers_usd: 432600,
    brokers_eur: 379473.68,
    broker_holdings_usd: 427800,
    broker_cash_usd: 4800,
    banks_gross_cash_usd: 55860,
    banks_gross_cash_eur: 49000,
    credit_card_debt_usd: 2400,
    standalone_loan_debt_usd: 0,
    net_cash_usd: 53460,
    net_cash_eur: 46894.74,
    accounts_count: 7,
    broker_accounts_count: 3,
    bank_accounts_count: 3,
    debt_accounts_count: 1,
    holdings_count: 3,
    unique_tickers_count: 3,
    zero_balance_accounts_count: 1,
    dedup_excluded_count: 1,
  },
  broker_institutions: [
    {
      institution_id: 'demo_ibkr',
      name: 'Demo Global Broker',
      connector_type: 'ibkr_flex',
      country_group: 'US',
      last_synced_at: '2026-12-05T10:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 2,
      holdings_count: 2,
      cash_usd: 4800,
      holdings_usd: 356000,
      total_usd: 360800,
      total_eur: 316491.23,
      share_of_brokers_pct: 83.4,
      currencies: { USD: 360800, CHF: 5000 },
      accounts: [
        {
          id: 'demo_ibkr_taxable',
          institution_id: 'demo_ibkr',
          institution_name: 'Demo Global Broker',
          country_group: 'US',
          external_id: 'U***4567',
          account_suffix: '...4567',
          name: 'Demo Taxable Brokerage',
          display_name: null,
          effective_name: 'Demo Taxable Brokerage',
          account_type: 'taxable',
          tax_bucket: 'taxable',
          account_group: 'broker',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 4800,
          cash_balance_usd: 4800,
          cash_balance_eur: 4210.53,
          holdings_value_usd: 356000,
          holdings_value_eur: 312280.7,
          holdings_count: 2,
          total_value_usd: 360800,
          total_value_eur: 316491.23,
          portfolio_share_pct: 83.4,
          balance_as_of: '2026-12-05',
          holdings_as_of: '2026-12-05',
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [
            {
              ticker: 'VOO',
              normalized_ticker: 'VOO',
              name: 'Vanguard S&P 500 ETF',
              asset_category: 'S&P 500',
              currency: 'USD',
              quantity: 420,
              market_price_local: 560,
              market_value_local: 235200,
              market_value_usd: 235200,
              market_value_eur: 206315.79,
              cost_basis_local: 172200,
              cost_basis_usd: 172200,
              unrealized_gain_usd: 63000,
              unrealized_gain_pct: 36.59,
              account_weight_pct: 65.19,
              portfolio_weight_pct: 54.37,
              as_of_date: '2026-12-05',
              source: 'demo',
              expense_ratio_bps: 3,
              dividend_yield_pct: 1.3,
            },
            {
              ticker: 'ACME',
              normalized_ticker: 'ACME',
              name: 'Acme Tech Corp',
              asset_category: 'Growth',
              currency: 'USD',
              quantity: 561.8605,
              market_price_local: 215,
              market_value_local: 120800,
              market_value_usd: 120800,
              market_value_eur: 105964.91,
              cost_basis_local: 130000,
              cost_basis_usd: 130000,
              unrealized_gain_usd: -9200,
              unrealized_gain_pct: -7.08,
              account_weight_pct: 33.48,
              portfolio_weight_pct: 27.92,
              as_of_date: '2026-12-05',
              source: 'demo',
              expense_ratio_bps: 0,
              dividend_yield_pct: 0.4,
            },
          ],
        },
        {
          id: 'demo_ibkr_empty',
          institution_id: 'demo_ibkr',
          institution_name: 'Demo Global Broker',
          country_group: 'US',
          external_id: 'U***0000',
          account_suffix: '...0000',
          name: 'Empty Sub Account',
          display_name: null,
          effective_name: 'Empty Sub Account',
          account_type: 'roth_ira',
          tax_bucket: 'tax_free',
          account_group: 'broker',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 0,
          cash_balance_usd: 0,
          cash_balance_eur: 0,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 0,
          total_value_usd: 0,
          total_value_eur: 0,
          portfolio_share_pct: 0,
          balance_as_of: '2026-12-05',
          holdings_as_of: null,
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [],
        },
      ],
    },
    {
      institution_id: 'demo_eu_bank',
      name: 'Demo Euro Bank & Pension',
      connector_type: 'enable_banking',
      country_group: 'ES',
      last_synced_at: '2026-12-05T09:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 1,
      holdings_count: 1,
      cash_usd: 0,
      holdings_usd: 71800,
      total_usd: 71800,
      total_eur: 62982.46,
      share_of_brokers_pct: 16.6,
      currencies: { EUR: 62982.46 },
      accounts: [
        {
          id: 'demo_eu_pension',
          institution_id: 'demo_eu_bank',
          institution_name: 'Demo Euro Bank & Pension',
          country_group: 'ES',
          external_id: 'ES***1122',
          account_suffix: '...1122',
          name: 'Demo EU Pension Fund',
          display_name: null,
          effective_name: 'Demo EU Pension Fund',
          account_type: 'eu_pension',
          tax_bucket: 'eu_pension',
          account_group: 'broker',
          account_type_locked: false,
          institution_locked: false,
          currency: 'EUR',
          cash_balance_local: 0,
          cash_balance_usd: 0,
          cash_balance_eur: 0,
          holdings_value_usd: 71800,
          holdings_value_eur: 62982.46,
          holdings_count: 1,
          total_value_usd: 71800,
          total_value_eur: 62982.46,
          portfolio_share_pct: 16.6,
          balance_as_of: '2026-12-05',
          holdings_as_of: '2026-12-05',
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [
            {
              ticker: 'IEUR',
              normalized_ticker: 'IEUR',
              name: 'Demo Euro Equity Index Fund',
              asset_category: 'European Equity',
              currency: 'EUR',
              quantity: 980,
              market_price_local: 64.27,
              market_value_local: 62982.46,
              market_value_usd: 71800,
              market_value_eur: 62982.46,
              cost_basis_local: 50000,
              cost_basis_usd: 57000,
              unrealized_gain_usd: 14800,
              unrealized_gain_pct: 25.96,
              account_weight_pct: 100,
              portfolio_weight_pct: 16.6,
              as_of_date: '2026-12-05',
              source: 'demo',
              expense_ratio_bps: 15,
              dividend_yield_pct: 2.5,
            },
          ],
        },
      ],
    },
    {
      institution_id: 'demo_empty_broker',
      name: 'Demo Unsynced Broker',
      connector_type: 'schwab_api',
      country_group: 'US',
      last_synced_at: null,
      last_sync_status: 'vpn_mismatch',
      is_fresh_24h: false,
      accounts_count: 0,
      holdings_count: 0,
      cash_usd: 0,
      holdings_usd: 0,
      total_usd: 0,
      total_eur: 0,
      share_of_brokers_pct: 0,
      currencies: {},
      accounts: [],
    },
  ],
  bank_institutions: [
    {
      institution_id: 'demo_us_bank',
      name: 'Demo US Bank & Credit Card',
      connector_type: 'simplefin',
      country_group: 'US',
      last_synced_at: '2026-12-05T10:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 3,
      gross_cash_usd: 28500,
      debt_usd: 2400,
      net_usd: 26100,
      net_eur: 22894.74,
      share_of_cash_pct: 48.8,
      currencies: { USD: 26100 },
      accounts: [
        {
          id: 'demo_us_checking',
          institution_id: 'demo_us_bank',
          institution_name: 'Demo US Bank & Credit Card',
          country_group: 'US',
          external_id: 'USCHK9988',
          account_suffix: '...9988',
          name: 'Demo US Checking',
          display_name: null,
          effective_name: 'Demo US Checking',
          account_type: 'checking',
          tax_bucket: 'cash',
          account_group: 'bank',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 28500,
          cash_balance_usd: 28500,
          cash_balance_eur: 25000,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 0,
          total_value_usd: 28500,
          total_value_eur: 25000,
          portfolio_share_pct: 0,
          balance_as_of: '2026-12-05',
          holdings_as_of: null,
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [],
        },
        {
          id: 'demo_us_card',
          institution_id: 'demo_us_bank',
          institution_name: 'Demo US Bank & Credit Card',
          country_group: 'US',
          external_id: 'USCC4411',
          account_suffix: '...4411',
          name: 'Demo US Travel Card',
          display_name: null,
          effective_name: 'Demo US Travel Card',
          account_type: 'credit_card',
          tax_bucket: 'debt',
          account_group: 'debt',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: -2400,
          cash_balance_usd: -2400,
          cash_balance_eur: -2105.26,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 0,
          total_value_usd: -2400,
          total_value_eur: -2105.26,
          portfolio_share_pct: 0,
          balance_as_of: '2026-12-05',
          holdings_as_of: null,
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [],
        },
        {
          id: 'demo_shadow_note',
          institution_id: 'demo_us_bank',
          institution_name: 'Demo US Bank & Credit Card',
          country_group: 'US',
          external_id: null,
          account_suffix: null,
          name: 'Demo Fixed Note (Shadow)',
          display_name: null,
          effective_name: 'Demo Fixed Note (Shadow)',
          account_type: 'private_note',
          tax_bucket: 'cash',
          account_group: 'bank',
          account_type_locked: false,
          institution_locked: false,
          currency: 'USD',
          cash_balance_local: 30000,
          cash_balance_usd: 30000,
          cash_balance_eur: 26315.79,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 0,
          total_value_usd: 30000,
          total_value_eur: 26315.79,
          portfolio_share_pct: 0,
          balance_as_of: '2026-12-05',
          holdings_as_of: null,
          dedup_group: 'demo_note',
          is_dedup_primary: false,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: 'shadow_duplicate',
          holdings: [],
        },
      ],
    },
    {
      institution_id: 'demo_eu_bank',
      name: 'Demo Euro Bank & Pension',
      connector_type: 'enable_banking',
      country_group: 'ES',
      last_synced_at: '2026-12-05T09:00:00Z',
      last_sync_status: 'ok',
      is_fresh_24h: true,
      accounts_count: 1,
      gross_cash_usd: 27360,
      debt_usd: 0,
      net_usd: 27360,
      net_eur: 24000,
      share_of_cash_pct: 51.2,
      currencies: { EUR: 24000 },
      accounts: [
        {
          id: 'demo_eu_checking',
          institution_id: 'demo_eu_bank',
          institution_name: 'Demo Euro Bank & Pension',
          country_group: 'ES',
          external_id: 'ES991001',
          account_suffix: '...1001',
          name: 'Account Holder Name',
          display_name: 'Everyday Euro Checking',
          effective_name: 'Everyday Euro Checking',
          account_type: 'checking',
          tax_bucket: 'cash',
          account_group: 'bank',
          account_type_locked: true,
          institution_locked: false,
          currency: 'EUR',
          cash_balance_local: 24000,
          cash_balance_usd: 27360,
          cash_balance_eur: 24000,
          holdings_value_usd: 0,
          holdings_value_eur: 0,
          holdings_count: 2,
          total_value_usd: 27360,
          total_value_eur: 24000,
          portfolio_share_pct: 0,
          balance_as_of: '2026-12-05',
          holdings_as_of: null,
          dedup_group: null,
          is_dedup_primary: true,
          include_in_net_worth: true,
          active: true,
          excluded_from_net_worth_reason: null,
          holdings: [],
        },
      ],
    },
  ],
  available_institutions: [
    { id: 'demo_ibkr', name: 'Demo Global Broker', connector_type: 'ibkr_flex', country_group: 'US' },
    { id: 'demo_eu_bank', name: 'Demo Euro Bank & Pension', connector_type: 'enable_banking', country_group: 'ES' },
    { id: 'demo_empty_broker', name: 'Demo Unsynced Broker', connector_type: 'schwab_api', country_group: 'US' },
    { id: 'demo_us_bank', name: 'Demo US Bank & Credit Card', connector_type: 'simplefin', country_group: 'US' },
  ],
  needs_review_documents_count: 2,
};

describe('AccountsTab', () => {
  it('renders loading placeholder when overview is null', () => {
    render(
      <AccountsTab
        overview={null}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );
    expect(screen.getByText(/Loading Accounts & Holdings overview/i)).toBeInTheDocument();
  });

  it('renders empty ledger CTA and fx_warnings notice cleanly', () => {
    const onOpenConnections = vi.fn();
    const emptyOverview: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      fx_warnings: ['Fallback EUR/USD rate used'],
      broker_institutions: [],
      bank_institutions: [],
      needs_review_documents_count: 0,
    };
    render(
      <AccountsTab
        overview={emptyOverview}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={onOpenConnections}
      />,
    );
    expect(screen.getByText(/Fallback EUR\/USD rate used/i)).toBeInTheDocument();
    expect(screen.getByText(/No Accounts Connected Yet/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Open Connections' }));
    expect(onOpenConnections).toHaveBeenCalledTimes(1);
  });

  it('renders Brokers->Accounts->Holdings, Banks->Accounts, non-USD currency pills, first-sync failure badge, negative P&L, and EUR display', () => {
    const onOpenConnections = vi.fn();
    const { rerender } = render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={onOpenConnections}
      />,
    );

    // KPIs
    expect(screen.getByText('$432,600')).toBeInTheDocument();
    expect(screen.getByText('$55,860')).toBeInTheDocument();
    expect(screen.getByText('$2,400')).toBeInTheDocument();

    // Non-USD/EUR/GBP currency pill does NOT double-prefix ("CHF 5,000", not "CHF CHF 5,000")
    expect(screen.getByText('CHF 5,000')).toBeInTheDocument();
    expect(screen.queryByText('CHF CHF 5,000')).not.toBeInTheDocument();

    // First-sync failure badge shown even when last_synced_at is null
    expect(screen.getByText('vpn_mismatch')).toBeInTheDocument();

    // Broker holdings table + negative P&L styling + footer
    expect(screen.getByText('VOO')).toBeInTheDocument();
    expect(screen.getByText('Vanguard S&P 500 ETF')).toBeInTheDocument();
    expect(screen.getByText('ACME')).toBeInTheDocument();
    const acmeRow = screen.getByText('ACME').closest('tr') as HTMLElement;
    expect(acmeRow.querySelector('.fp-neg')).toHaveTextContent('-$9,200 (-7.1%)');

    const taxablePanel = screen.getByText('Demo Taxable Brokerage').closest('.fp-subacct') as HTMLElement;
    expect(taxablePanel).toHaveTextContent(/Holdings \$356,000 \+ Cash \$4,800 = Account Total \$360,800/);

    // Mixed institution appears in both Brokers & Banks sections
    expect(
      within(screen.getByRole('region', { name: 'Brokers' })).getByText('Demo Euro Bank & Pension'),
    ).toBeInTheDocument();
    expect(
      within(screen.getByRole('region', { name: 'Banks and Cash' })).getByText('Demo Euro Bank & Pension'),
    ).toBeInTheDocument();

    // Bank table: nicknamed account shows synced name + suffix + "+ 2 holdings" badge + Shadow Duplicate badge
    expect(screen.getByText('Everyday Euro Checking')).toBeInTheDocument();
    expect(screen.getByText(/Synced: Account Holder Name/i)).toBeInTheDocument();
    expect(screen.getByText('...1001')).toBeInTheDocument();
    expect(screen.getByText('+ 2 holdings')).toBeInTheDocument();
    expect(screen.getByText('€24,000.00')).toBeInTheDocument();
    expect(screen.getByText('Shadow Duplicate')).toBeInTheDocument();

    // Empty broker helper & needs-review banner
    expect(screen.getByText(/No accounts synced yet for Demo Unsynced Broker/i)).toBeInTheDocument();
    expect(screen.getByText(/statement documents need review/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /Review in Connections/i }));
    expect(onOpenConnections).toHaveBeenCalledTimes(1);

    // EUR currency formatting renders EUR KPIs & column headers cleanly
    rerender(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="EUR"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={onOpenConnections}
      />,
    );
    expect(screen.getByText('€379,474')).toBeInTheDocument();
    expect(screen.getByText('€49,000')).toBeInTheDocument();
    expect(screen.getAllByText('Value (EUR)').length).toBeGreaterThan(0);
  });

  it('filters accurately (Debt/Banks headers, ticker search, collapse-during-search, Collapse All merge, zero-match Reset, and focusInstitutionId)', () => {
    const onClearFocus = vi.fn();
    const { rerender } = render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        onClearFocusInstitution={onClearFocus}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );

    const groupBar = screen.getByRole('group', { name: /Account Group Filter/i });

    // Collapse Demo Global Broker while on All, then switch to Debt and click Collapse All ->
    // switching back to All must NOT have erased Demo Global Broker's collapsed state!
    const ibkrHeader = screen.getByRole('button', { name: /Demo Global Broker/i });
    fireEvent.click(ibkrHeader);
    expect(ibkrHeader).toHaveAttribute('aria-expanded', 'false');
    expect(ibkrHeader).not.toHaveAttribute('aria-controls');

    // Debt filter shows accurate "1 debt acct" and debt currency ("USD -$2,400"), NOT "3 accts" or positive cash "$26,100"
    fireEvent.click(within(groupBar).getByRole('button', { name: 'Debt' }));
    const debtSection = screen.getByRole('region', { name: 'Debt Accounts' });
    expect(debtSection).toHaveTextContent('1 debt acct');
    expect(debtSection).toHaveTextContent('USD -$2,400');
    expect(debtSection).not.toHaveTextContent('$26,100');
    expect(debtSection).toHaveTextContent('Demo US Travel Card');
    expect(screen.queryByText('Demo US Checking')).not.toBeInTheDocument();

    // Banks & Cash filter shows gross cash ($28,500) without hidden Debt subtitle
    fireEvent.click(within(groupBar).getByRole('button', { name: 'Banks & Cash' }));
    const banksOnlySection = screen.getByRole('region', { name: 'Banks and Cash' });
    const usBankBtn = within(banksOnlySection).getByRole('button', { name: /Demo US Bank & Credit Card/i });
    expect(usBankBtn).toHaveTextContent('2 bank accts');
    expect(usBankBtn).toHaveTextContent('$28,500');
    expect(usBankBtn).not.toHaveTextContent('Debt $2,400');

    // Collapse All on Banks & Cash merges into collapsedKeys without wiping Demo Global Broker's collapsed state
    fireEvent.click(screen.getByRole('button', { name: 'Collapse All' }));
    fireEvent.click(within(groupBar).getByRole('button', { name: 'All' }));
    expect(screen.getByRole('button', { name: /Demo Global Broker/i })).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(screen.getByRole('button', { name: 'Expand All' }));
    expect(screen.getByRole('button', { name: /Demo Global Broker/i })).toHaveAttribute('aria-expanded', 'true');

    // Hide $0 accounts hides Empty Sub Account while keeping Demo EU Pension Fund ($0 cash, >$0 holdings)
    expect(screen.getByText('Empty Sub Account')).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/Hide \$0 accounts/i));
    expect(screen.queryByText('Empty Sub Account')).not.toBeInTheDocument();
    expect(screen.getByText('Demo EU Pension Fund')).toBeInTheDocument();
    fireEvent.click(screen.getByLabelText(/Hide \$0 accounts/i));

    // Live ticker search matches ACME, auto-expands, AND lets user collapse/expand cards during search cleanly!
    const searchInput = screen.getByLabelText(/Search accounts and holdings/i);
    fireEvent.change(searchInput, { target: { value: 'ACME' } });
    expect(screen.getByText('Acme Tech Corp')).toBeInTheDocument();
    expect(screen.getByText(/Showing 1 of 2 matching holdings/i)).toBeInTheDocument();
    const searchIbkrHeader = screen.getByRole('button', { name: /Demo Global Broker/i });
    expect(searchIbkrHeader).toHaveAttribute('aria-expanded', 'true');
    fireEvent.click(searchIbkrHeader);
    expect(searchIbkrHeader).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Acme Tech Corp')).not.toBeInTheDocument();
    // Clearing search restores pre-search expanded state
    fireEvent.change(searchInput, { target: { value: '' } });
    expect(screen.getByRole('button', { name: /Demo Global Broker/i })).toHaveAttribute('aria-expanded', 'true');

    // Zero-match filter shows Reset Filters button and clears criteria cleanly
    fireEvent.change(searchInput, { target: { value: 'ZZZ_NONEXISTENT' } });
    expect(screen.getByText(/No accounts or holdings match your current filter criteria/i)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Reset Filters' }));
    expect(screen.getByText('Demo US Checking')).toBeInTheDocument();

    // focusInstitutionId / focusNonce focuses and expands target institution
    fireEvent.click(screen.getByRole('button', { name: /Demo US Bank & Credit Card/i }));
    expect(screen.getByRole('button', { name: /Demo US Bank & Credit Card/i })).toHaveAttribute(
      'aria-expanded',
      'false',
    );
    rerender(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        focusInstitutionId="demo_us_bank"
        focusNonce={1}
        onClearFocusInstitution={onClearFocus}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );
    expect((screen.getByLabelText(/Filter by Institution/i) as HTMLSelectElement).value).toBe('demo_us_bank');
    expect(screen.getByRole('button', { name: /Demo US Bank & Credit Card/i })).toHaveAttribute(
      'aria-expanded',
      'true',
    );
    expect(screen.queryByText('Demo Taxable Brokerage')).not.toBeInTheDocument();
  });

  it('supports inline sync-safe account editing with validation, Escape-during-save guard, double-click guard, focus restoration, and canEdit=false gating', async () => {
    let failNext = true;
    let holdSave = false;
    const deferredSave: { resolve?: () => void } = {};
    const onUpdateAccount = vi.fn(async () => {
      if (failNext) {
        failNext = false;
        throw new Error('Database busy');
      }
      if (holdSave) {
        return new Promise<void>((resolve) => {
          deferredSave.resolve = resolve;
        });
      }
    });

    const { rerender } = render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        onUpdateAccount={onUpdateAccount}
        onOpenConnections={vi.fn()}
      />,
    );

    // 1. Open inline edit on Demo Taxable Brokerage -> no-op submit closes without RPC & restores focus
    const brokerEditBtn = screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.click(brokerEditBtn);
    const noopForm = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.click(within(noopForm).getByRole('button', { name: /^Save$/i }));
    expect(onUpdateAccount).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(document.activeElement).toBe(brokerEditBtn);
    });

    // 2. Re-open -> >80-char validation + C1 control char validation
    fireEvent.click(brokerEditBtn);
    const editForm = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    const nickInput = within(editForm).getByLabelText(/Custom Nickname/i) as HTMLInputElement;
    const typeSelect = within(editForm).getByLabelText(/Account Type/i) as HTMLSelectElement;
    const bucketSelect = within(editForm).getByLabelText(/Tax Bucket/i) as HTMLSelectElement;
    const instSelect = within(editForm).getByLabelText(/Move to Institution/i) as HTMLSelectElement;
    const nwCheckbox = within(editForm).getByLabelText(/Include in Net Worth totals/i) as HTMLInputElement;

    fireEvent.change(nickInput, { target: { value: 'A'.repeat(81) } });
    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));
    expect(within(editForm).getByRole('alert')).toHaveTextContent(/80 characters or fewer/i);

    fireEvent.change(nickInput, { target: { value: 'Bad\u0085Control' } });
    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));
    expect(within(editForm).getByRole('alert')).toHaveTextContent(/control characters/i);

    // 3. Changing Account Type to roth_ira auto-syncs Tax Bucket to tax_free; first submit fails -> alert preserved
    fireEvent.change(nickInput, { target: { value: 'Main Roth Portfolio' } });
    fireEvent.change(typeSelect, { target: { value: 'roth_ira' } });
    expect(bucketSelect.value).toBe('tax_free');
    fireEvent.change(instSelect, { target: { value: 'demo_empty_broker' } });
    fireEvent.click(nwCheckbox);
    expect(nwCheckbox.checked).toBe(false);

    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));
    await waitFor(() => {
      expect(within(editForm).getByRole('alert')).toHaveTextContent('Database busy');
    });
    expect(nickInput.value).toBe('Main Roth Portfolio');

    // 4. Synchronous double-click guard + Escape ignored mid-save
    holdSave = true;
    const saveBtn = within(editForm).getByRole('button', { name: /^Save$/i });
    act(() => {
      fireEvent.click(saveBtn);
      fireEvent.click(saveBtn);
    });
    expect(onUpdateAccount).toHaveBeenCalledTimes(2); // 1 failed + 1 in-flight (second click ignored)
    fireEvent.keyDown(editForm, { key: 'Escape' });
    expect(screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i })).toBeInTheDocument();

    await act(async () => {
      deferredSave.resolve?.();
      await Promise.resolve();
    });
    holdSave = false;

    await waitFor(() => {
      expect(onUpdateAccount).toHaveBeenLastCalledWith({
        account_id: 'demo_ibkr_taxable',
        currency: 'USD',
        display_name: 'Main Roth Portfolio',
        account_type: 'roth_ira',
        tax_bucket: 'tax_free',
        institution_id: 'demo_empty_broker',
        include_in_net_worth: false,
      });
      expect(screen.queryByRole('form', { name: /Edit account Demo Taxable Brokerage/i })).not.toBeInTheDocument();
      expect(document.activeElement).toBe(brokerEditBtn);
    });

    // 5. Bank account inline edit renders outside <table> (narrow aux_pane friendly), clearing nickname shows synced name in banner
    const bankEditBtn = screen.getByRole('button', { name: /Edit account Everyday Euro Checking/i });
    fireEvent.click(bankEditBtn);
    const bankForm = screen.getByRole('form', { name: /Edit account Everyday Euro Checking/i });
    expect(bankForm.closest('table')).toBeNull();

    const bankNickInput = within(bankForm).getByLabelText(/Custom Nickname/i);
    fireEvent.change(bankNickInput, { target: { value: '' } });
    fireEvent.click(within(bankForm).getByRole('button', { name: /^Save$/i }));
    await waitFor(() => {
      expect(onUpdateAccount).toHaveBeenLastCalledWith({
        account_id: 'demo_eu_checking',
        currency: 'USD',
        display_name: '',
      });
      expect(screen.getByText("Saved account settings for 'Account Holder Name'.")).toBeInTheDocument();
      expect(document.activeElement).toBe(bankEditBtn);
    });

    // 6. Escape closes when idle and restores focus; Reset Overrides works cleanly
    fireEvent.click(bankEditBtn);
    fireEvent.keyDown(screen.getByRole('form', { name: /Edit account Everyday Euro Checking/i }), { key: 'Escape' });
    expect(screen.queryByRole('form', { name: /Edit account Everyday Euro Checking/i })).not.toBeInTheDocument();
    await waitFor(() => {
      expect(document.activeElement).toBe(bankEditBtn);
    });

    fireEvent.click(bankEditBtn);
    fireEvent.click(
      within(screen.getByRole('form', { name: /Edit account Everyday Euro Checking/i })).getByRole('button', {
        name: /Reset Overrides/i,
      }),
    );
    await waitFor(() => {
      expect(onUpdateAccount).toHaveBeenLastCalledWith({
        account_id: 'demo_eu_checking',
        reset_overrides: true,
        currency: 'USD',
      });
    });

    // 7. canEdit=false disables Edit buttons cleanly
    rerender(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        canEdit={false}
        onUpdateAccount={onUpdateAccount}
        onOpenConnections={vi.fn()}
      />,
    );
    expect(screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Edit account Everyday Euro Checking/i })).toBeDisabled();
  });

  it('capability-gates Discuss Accounts in Chat button, sends context+message, and surfaces chat errors inline', async () => {
    const bridgeDisabled = makeBridge({ canMessage: false, canUpdateContext: false });
    const { rerender } = render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={bridgeDisabled}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );
    expect(screen.queryByRole('button', { name: /Discuss Accounts in Chat/i })).not.toBeInTheDocument();

    const bridgeEnabled = makeBridge({ canMessage: true, canUpdateContext: true });
    rerender(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="EUR"
        bridge={bridgeEnabled}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Discuss Accounts in Chat/i }));
    await waitFor(() => {
      expect(bridgeEnabled.updateModelContext).toHaveBeenCalledTimes(1);
      expect(bridgeEnabled.sendMessage).toHaveBeenCalledTimes(1);
    });
    expect((bridgeEnabled.updateModelContext as ReturnType<typeof vi.fn>).mock.calls[0][0]).toContain(
      'Accounts & Holdings Overview (EUR',
    );

    // Chat rejection surfaces inline role="alert"
    const bridgeFailing = makeBridge({
      sendMessage: vi.fn(async () => {
        throw new Error('Chat host closed');
      }),
    });
    rerender(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="EUR"
        bridge={bridgeFailing}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Discuss Accounts in Chat/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not send Accounts summary to chat: Chat host closed/i);
    });
  });

  it('sends explicit tax_bucket when account_type changes and user restores original bucket, guards in-flight edits/unmount errors, auto-focuses nickname, and falls back focus on move', async () => {
    const deferredReject: { reject?: (e: Error) => void } = {};
    let holdAndReject = false;
    const onUpdateAccount = vi.fn(async () => {
      if (holdAndReject) {
        return new Promise<void>((_resolve, reject) => {
          deferredReject.reject = reject;
        });
      }
    });

    const { rerender } = render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={onUpdateAccount}
        onOpenConnections={vi.fn()}
      />,
    );

    // 1. Blocking #1: taxable/taxable -> change type to checking (auto-syncs bucket to cash) ->
    //    explicitly restore bucket to taxable -> MUST send BOTH account_type: 'checking' AND tax_bucket: 'taxable'
    const brokerEditBtn = screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.click(brokerEditBtn);
    const editForm = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    const nickInput = within(editForm).getByLabelText(/Custom Nickname/i);
    // Should-Fix #8: nickname input auto-focused on mount
    expect(document.activeElement).toBe(nickInput);

    const typeSelect = within(editForm).getByLabelText(/Account Type/i) as HTMLSelectElement;
    const bucketSelect = within(editForm).getByLabelText(/Tax Bucket/i) as HTMLSelectElement;
    fireEvent.change(typeSelect, { target: { value: 'checking' } });
    expect(bucketSelect.value).toBe('cash');
    fireEvent.change(bucketSelect, { target: { value: 'taxable' } });
    fireEvent.click(within(editForm).getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(onUpdateAccount).toHaveBeenCalledWith({
        account_id: 'demo_ibkr_taxable',
        currency: 'USD',
        account_type: 'checking',
        tax_bucket: 'taxable',
      });
    });

    // 2. Blocking #2: in-flight save disables ALL Edit buttons, and if unmounted by filter mid-save,
    //    a rejected save surfaces at tab-level role="alert" instead of being swallowed
    holdAndReject = true;
    fireEvent.click(brokerEditBtn);
    const editForm2 = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.change(within(editForm2).getByLabelText(/Custom Nickname/i), { target: { value: 'Temp Name' } });
    fireEvent.click(within(editForm2).getByRole('button', { name: /^Save$/i }));

    expect(screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i })).toBeDisabled();
    expect(screen.getByRole('button', { name: /Edit account Everyday Euro Checking/i })).toBeDisabled();

    // Switch group pill to Banks & Cash mid-save (unmounting broker edit form)
    const groupBar = screen.getByRole('group', { name: /Account Group Filter/i });
    fireEvent.click(within(groupBar).getByRole('button', { name: 'Banks & Cash' }));
    expect(screen.queryByRole('form', { name: /Edit account Demo Taxable Brokerage/i })).not.toBeInTheDocument();

    await act(async () => {
      deferredReject.reject?.(new Error('Server timeout'));
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(
        "Could not save account settings for 'Demo Taxable Brokerage': Server timeout",
      );
    });
    fireEvent.click(screen.getByRole('button', { name: /Dismiss account save error/i }));
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    holdAndReject = false;

    // 3. Should-Fix #8 focus fallback: if edited account is removed from visible list after save,
    //    focus falls back to search input instead of document.body
    fireEvent.click(within(groupBar).getByRole('button', { name: 'All' }));
    fireEvent.click(screen.getByRole('button', { name: /Edit account Demo Taxable Brokerage/i }));
    const editForm3 = screen.getByRole('form', { name: /Edit account Demo Taxable Brokerage/i });
    fireEvent.change(within(editForm3).getByLabelText(/Custom Nickname/i), { target: { value: 'Moved Acct' } });
    fireEvent.click(within(editForm3).getByRole('button', { name: /^Save$/i }));

    // Simulate overview re-render where demo_ibkr_taxable is no longer in the visible list
    const withoutTaxable: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      broker_institutions: SAMPLE_OVERVIEW.broker_institutions.map((b) =>
        b.institution_id === 'demo_ibkr'
          ? { ...b, accounts: b.accounts.filter((a) => a.id !== 'demo_ibkr_taxable') }
          : b,
      ),
    };
    rerender(
      <AccountsTab
        overview={withoutTaxable}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={onUpdateAccount}
        onOpenConnections={vi.fn()}
      />,
    );
    await waitFor(() => {
      expect(document.activeElement).toBe(screen.getByLabelText(/Search accounts and holdings/i));
    });
  });

  it('handles filtered Banks & Cash subtotals, bank-account holdings in currency pills, single-account broker holdingsFiltered header, and un-scrolled footer placement', () => {
    const richOverview: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      broker_institutions: [
        {
          ...SAMPLE_OVERVIEW.broker_institutions[1],
          holdings_count: 2,
          accounts: [
            {
              ...SAMPLE_OVERVIEW.broker_institutions[1].accounts[0],
              holdings_count: 2,
              holdings: [
                SAMPLE_OVERVIEW.broker_institutions[1].accounts[0].holdings[0],
                {
                  ...SAMPLE_OVERVIEW.broker_institutions[1].accounts[0].holdings[0],
                  ticker: 'AGGH',
                  normalized_ticker: 'AGGH',
                  name: 'Demo Euro Bond Fund',
                  asset_category: 'US Fixed Income',
                },
              ],
            },
          ],
        },
      ],
      bank_institutions: [
        SAMPLE_OVERVIEW.bank_institutions[0],
        {
          ...SAMPLE_OVERVIEW.bank_institutions[1],
          accounts: [
            {
              ...SAMPLE_OVERVIEW.bank_institutions[1].accounts[0],
              holdings_count: 1,
              holdings: [
                {
                  ...SAMPLE_OVERVIEW.broker_institutions[1].accounts[0].holdings[0],
                  currency: 'EUR',
                  market_value_local: 10000,
                  market_value_usd: 11400,
                  market_value_eur: 10000,
                },
              ],
            },
          ],
        },
      ],
    };

    render(
      <AccountsTab
        overview={richOverview}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );

    // Should-Fix #5 & #7: single-account broker searched for IEUR shows "1 of 2 holdings" in header,
    // and both holdingsFiltered note and .fp-subacct-footer live outside .fp-table-wrap
    const searchInput = screen.getByLabelText(/Search accounts and holdings/i);
    fireEvent.change(searchInput, { target: { value: 'IEUR' } });
    const euBrokerHeader = within(screen.getByRole('region', { name: 'Brokers' })).getByRole('button', {
      name: /Demo Euro Bank & Pension/i,
    });
    expect(euBrokerHeader).toHaveTextContent('1 of 2 holdings');
    const filteredNote = screen.getByText(/Showing 1 of 2 matching holdings/i);
    expect(filteredNote.closest('.fp-table-wrap')).toBeNull();
    const footerEl = screen.getByText(/Account Total/i).closest('.fp-subacct-footer') as HTMLElement;
    expect(footerEl.closest('.fp-table-wrap')).toBeNull();

    // Should-Fix #3 & #4: Banks & Cash + search matching 1 of 2 cash accounts shows "1 of 2 bank accts" +
    // "Filtered subtotal" (NOT unfiltered "% of Cash"), and bank-account holding (10,000 EUR) included in EUR pill!
    fireEvent.change(searchInput, { target: { value: '' } });
    const groupBar = screen.getByRole('group', { name: /Account Group Filter/i });
    fireEvent.click(within(groupBar).getByRole('button', { name: 'Banks & Cash' }));

    const euBankHeader = within(screen.getByRole('region', { name: 'Banks and Cash' })).getByRole('button', {
      name: /Demo Euro Bank & Pension/i,
    });
    expect(euBankHeader).toHaveTextContent('EUR €34,000');

    fireEvent.change(searchInput, { target: { value: 'Demo US Checking' } });
    const usBankHeader = within(screen.getByRole('region', { name: 'Banks and Cash' })).getByRole('button', {
      name: /Demo US Bank & Credit Card/i,
    });
    expect(usBankHeader).toHaveTextContent('1 of 2 bank accts');
    expect(usBankHeader).toHaveTextContent('Filtered subtotal');
    expect(usBankHeader).not.toHaveTextContent('48.8% of Cash');
  });

  it('supports inline holding category dropdown, custom category Enter/Escape, lock + Reset to Auto, double-submit guard, Auto-Categorize, and TickerCategoryManager', async () => {
    const deferredSet: { resolve?: () => void } = {};
    let holdSet = false;
    const onSetTickerCategory = vi.fn(async (req) => {
      if (holdSet) {
        await new Promise<void>((resolve) => {
          deferredSet.resolve = resolve;
        });
      }
      return {
        normalized_ticker: req.ticker,
        category: req.category ?? null,
        new_category: req.reset_to_auto ? 'US Equity' : null,
        deleted: Boolean(req.reset_to_auto),
        holdings_updated: 1,
      };
    });
    const onImportTickerCategories = vi.fn(async () => ({
      imported_count: 2,
      holdings_updated: 2,
      skipped_rows: 0,
      warnings: [],
      reclassified_count: 1,
    }));
    const onReclassifyHoldings = vi.fn(async () => ({
      updated_count: 2,
      unchanged_count: 1,
      locked_count: 1,
      changes: [],
    }));

    const overviewWithLocks: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      available_categories: ['S&P 500', 'US Equity', 'Growth', 'Tech', 'European Equity'],
      broker_institutions: SAMPLE_OVERVIEW.broker_institutions.map((inst) =>
        inst.institution_id === 'demo_ibkr'
          ? {
              ...inst,
              accounts: inst.accounts.map((acct) =>
                acct.id === 'demo_ibkr_taxable'
                  ? {
                      ...acct,
                      holdings: acct.holdings.map((h) =>
                        h.ticker === 'ACME' ? { ...h, category_locked: true } : { ...h, category_locked: false },
                      ),
                    }
                  : acct,
              ),
            }
          : inst,
      ),
    };

    const sampleMappings = [
      {
        normalized_ticker: 'ACME',
        category: 'Growth',
        source: 'user',
        updated_at: '2026-12-06T10:00:00Z',
      },
      {
        normalized_ticker: 'VOO',
        category: 'S&P 500',
        source: 'sheets_setup',
        updated_at: '2026-12-05T10:00:00Z',
      },
    ];

    const { rerender } = render(
      <AccountsTab
        overview={overviewWithLocks}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        tickerCategories={sampleMappings}
        onUpdateAccount={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onImportTickerCategories={onImportTickerCategories}
        onReclassifyHoldings={onReclassifyHoldings}
        onOpenConnections={vi.fn()}
      />,
    );

    // 1. Inline category dropdown selection with double-submit guard per ticker
    const vooSelect = screen.getByLabelText('Category for VOO') as HTMLSelectElement;
    expect(vooSelect.value).toBe('S&P 500');
    holdSet = true;
    act(() => {
      fireEvent.change(vooSelect, { target: { value: 'US Equity' } });
      fireEvent.change(vooSelect, { target: { value: 'Tech' } });
    });
    expect(onSetTickerCategory).toHaveBeenCalledTimes(1);
    expect(onSetTickerCategory).toHaveBeenCalledWith({ ticker: 'VOO', category: 'US Equity' });
    await act(async () => {
      deferredSet.resolve?.();
      await Promise.resolve();
    });
    holdSet = false;
    await waitFor(() => {
      expect(screen.getByText(/Set VOO → US Equity across 1 holding \(sync-locked\)/i)).toBeInTheDocument();
    });

    // 2. + Custom category... -> Escape restores focus to select; invalid reserved label shows inline alert; Enter submits
    fireEvent.change(vooSelect, { target: { value: '__custom__' } });
    const customInput = screen.getByLabelText('Custom category for VOO') as HTMLInputElement;
    fireEvent.keyDown(customInput, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByLabelText('Custom category for VOO')).not.toBeInTheDocument();
      expect(document.activeElement).toBe(screen.getByLabelText('Category for VOO'));
    });

    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: '__custom__' } });
    const customInput2 = screen.getByLabelText('Custom category for VOO') as HTMLInputElement;
    fireEvent.change(customInput2, { target: { value: 'Uncategorized' } });
    fireEvent.keyDown(customInput2, { key: 'Enter' });
    expect(screen.getByRole('alert')).toHaveTextContent(/reserved label/i);

    fireEvent.change(customInput2, { target: { value: 'Core Index' } });
    fireEvent.keyDown(customInput2, { key: 'Enter' });
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenLastCalledWith({ ticker: 'VOO', category: 'Core Index' });
      expect(screen.queryByLabelText('Custom category for VOO')).not.toBeInTheDocument();
    });

    // 3. Locked holding ACME displays lock indicator (role="img") + Reset to Auto button
    const lockIndicator = screen.getByRole('img', { name: 'Category sync-locked for ACME' });
    expect(lockIndicator).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Reset ACME category to auto' }));
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenLastCalledWith({ ticker: 'ACME', reset_to_auto: true });
      expect(screen.getByText(/Reset ACME to automatic classification → US Equity/i)).toBeInTheDocument();
    });

    // 4. Top-bar Auto-Categorize button
    fireEvent.click(screen.getByRole('button', { name: /^Auto-Categorize$/i }));
    await waitFor(() => {
      expect(onReclassifyHoldings).toHaveBeenCalledTimes(1);
      expect(screen.getByText(/2 updated, 1 unchanged, 1 sync-locked/i)).toBeInTheDocument();
    });

    // 5. Manage Categories opens TickerCategoryManager (Quick Add, Paste TSV, Search, Reset)
    fireEvent.click(screen.getByRole('button', { name: /Manage Categories/i }));
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    expect(within(mgr).getByText('Manual')).toBeInTheDocument();
    expect(within(mgr).getByText('Sheet Setup')).toBeInTheDocument();

    // Quick add form
    fireEvent.change(within(mgr).getByLabelText('Ticker'), { target: { value: 'QQQ' } });
    fireEvent.change(within(mgr).getByLabelText('Category'), { target: { value: 'Tech' } });
    fireEvent.click(within(mgr).getByRole('button', { name: /Save Override/i }));
    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenLastCalledWith({ ticker: 'QQQ', category: 'Tech' });
    });

    // Search filter narrows saved overrides table
    fireEvent.change(within(mgr).getByLabelText('Search saved ticker overrides'), { target: { value: 'ACME' } });
    const savedTable = within(mgr).getByRole('table', { name: 'Saved ticker category overrides' });
    expect(within(savedTable).getByText('ACME')).toBeInTheDocument();
    expect(within(savedTable).queryByText('VOO')).not.toBeInTheDocument();

    // Paste from Spreadsheet import
    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    fireEvent.change(within(mgr).getByLabelText('Paste ticker category mappings'), {
      target: { value: 'VOO,S&P 500\nQQQ,Tech' },
    });
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));
    await waitFor(() => {
      expect(onImportTickerCategories).toHaveBeenCalledWith({
        raw_text: 'VOO,S&P 500\nQQQ,Tech',
        apply_auto_reclassify: false,
      });
    });

    // 6. canEdit=false renders read-only category badges and disables Auto-Categorize
    rerender(
      <AccountsTab
        overview={overviewWithLocks}
        currency="USD"
        bridge={makeBridge()}
        canEdit={false}
        tickerCategories={sampleMappings}
        onUpdateAccount={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onImportTickerCategories={onImportTickerCategories}
        onReclassifyHoldings={onReclassifyHoldings}
        onOpenConnections={vi.fn()}
      />,
    );
    expect(screen.queryByLabelText('Category for VOO')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: /^Auto-Categorize$/i })).toBeDisabled();
  });

  it('clears stale statusMessage on category/reclassify server errors, restores Manage Categories focus on Close, and gates concurrent TickerCategoryManager mutations', async () => {
    let failSet = false;
    const deferredImport: { resolve?: (v: { imported_count: number; holdings_updated: number; skipped_rows: number; warnings: string[]; reclassified_count: number }) => void } = {};
    const onSetTickerCategory = vi.fn(async (req) => {
      if (failSet) {
        failSet = false;
        throw new Error('Ledger locked');
      }
      return {
        normalized_ticker: req.ticker,
        category: req.category ?? null,
        new_category: req.reset_to_auto ? 'S&P 500' : null,
        deleted: Boolean(req.reset_to_auto),
        holdings_updated: 1,
      };
    });
    const onImportTickerCategories = vi.fn(
      () =>
        new Promise<{
          imported_count: number;
          holdings_updated: number;
          skipped_rows: number;
          warnings: string[];
          reclassified_count: number;
        }>((resolve) => {
          deferredImport.resolve = resolve;
        }),
    );
    const onReclassifyHoldings = vi.fn(async () => {
      throw new Error('Classifier error');
    });

    const sampleMappings = [
      { normalized_ticker: 'VOO', category: 'S&P 500', source: 'user', updated_at: '2026-12-06T10:00:00Z' },
    ];

    render(
      <AccountsTab
        overview={SAMPLE_OVERVIEW}
        currency="USD"
        bridge={makeBridge()}
        canEdit={true}
        tickerCategories={sampleMappings}
        onUpdateAccount={vi.fn(async () => {})}
        onSetTickerCategory={onSetTickerCategory}
        onImportTickerCategories={onImportTickerCategories}
        onReclassifyHoldings={onReclassifyHoldings}
        onOpenConnections={vi.fn()}
      />,
    );

    // 1. Successful inline edit sets statusMessage -> subsequent failed Auto-Categorize clears stale statusMessage and surfaces error alert
    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: 'US Equity' } });
    await waitFor(() => {
      expect(screen.getByText(/Set VOO → US Equity/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: /^Auto-Categorize$/i }));
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not auto-categorize holdings: Classifier error/i);
      expect(screen.queryByText(/Set VOO → US Equity/i)).not.toBeInTheDocument();
    });

    // 2. Failed inline category change surfaces error alert
    failSet = true;
    fireEvent.change(screen.getByLabelText('Category for VOO'), { target: { value: 'Growth' } });
    await waitFor(() => {
      expect(screen.getByRole('alert')).toHaveTextContent(/Could not update category for 'VOO': Ledger locked/i);
    });

    // 3. Manage Categories aria-controls, shared concurrency lock during in-flight import, and focus restoration on Close
    const manageBtn = screen.getByRole('button', { name: /Manage Categories/i });
    fireEvent.click(manageBtn);
    const mgr = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    expect(manageBtn).toHaveAttribute('aria-controls', mgr.id);

    fireEvent.click(within(mgr).getByRole('button', { name: /Paste from Spreadsheet/i }));
    fireEvent.change(within(mgr).getByLabelText('Paste ticker category mappings'), {
      target: { value: 'QQQ,Tech' },
    });
    fireEvent.click(within(mgr).getByRole('button', { name: /Import Mappings/i }));

    // While import is in-flight, manager controls, manager Close, toolbar Manage Categories / Auto-Categorize, AND inline holding dropdown are ALL disabled
    expect(within(mgr).getByRole('button', { name: /Save Override/i })).toBeDisabled();
    expect(within(mgr).getByRole('button', { name: /Auto-Categorize Unlocked Holdings/i })).toBeDisabled();
    expect(within(mgr).getByRole('button', { name: 'Reset VOO override to auto' })).toBeDisabled();
    expect(within(mgr).getByRole('button', { name: 'Close ticker category manager' })).toBeDisabled();
    expect(manageBtn).toBeDisabled();
    expect(screen.getByRole('button', { name: /^Auto-Categorize$/i })).toBeDisabled();
    expect(screen.getByLabelText('Category for VOO')).toBeDisabled();

    await act(async () => {
      deferredImport.resolve?.({
        imported_count: 1,
        holdings_updated: 1,
        skipped_rows: 0,
        warnings: [],
        reclassified_count: 0,
      });
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(within(mgr).getByText(/Imported 1 ticker mapping/i)).toBeInTheDocument();
      expect(within(mgr).getByRole('button', { name: /Save Override/i })).not.toBeDisabled();
      expect(within(mgr).getByRole('button', { name: 'Close ticker category manager' })).not.toBeDisabled();
      expect(manageBtn).not.toBeDisabled();
      expect(screen.getByRole('button', { name: /^Auto-Categorize$/i })).not.toBeDisabled();
      expect(screen.getByLabelText('Category for VOO')).not.toBeDisabled();
    });

    fireEvent.click(within(mgr).getByRole('button', { name: 'Close ticker category manager' }));
    await waitFor(() => {
      expect(screen.queryByRole('region', { name: 'Ticker Category Overrides' })).not.toBeInTheDocument();
      expect(document.activeElement).toBe(manageBtn);
    });

    // 4. Ticker max length matches server 64-char contract and submitting + Custom category... restores focus to Category select
    fireEvent.click(manageBtn);
    const mgr2 = screen.getByRole('region', { name: 'Ticker Category Overrides' });
    const ticker65 = 'T'.repeat(65);
    const ticker64 = 'T'.repeat(64);
    const tickerInput = within(mgr2).getByLabelText('Ticker');
    const catSelect = within(mgr2).getByLabelText('Category') as HTMLSelectElement;

    fireEvent.change(tickerInput, { target: { value: ticker65 } });
    fireEvent.click(within(mgr2).getByRole('button', { name: /Save Override/i }));
    expect(within(mgr2).getByRole('alert')).toHaveTextContent(/Ticker symbol is invalid/i);

    fireEvent.change(tickerInput, { target: { value: ticker64 } });
    fireEvent.change(catSelect, { target: { value: '__custom__' } });
    const customInput = within(mgr2).getByLabelText('Custom Category');
    fireEvent.change(customInput, { target: { value: 'Custom Thematic' } });
    fireEvent.click(within(mgr2).getByRole('button', { name: /Save Override/i }));

    await waitFor(() => {
      expect(onSetTickerCategory).toHaveBeenLastCalledWith({ ticker: ticker64, category: 'Custom Thematic' });
      expect(within(mgr2).queryByLabelText('Custom Category')).not.toBeInTheDocument();
      expect(document.activeElement).toBe(catSelect);
    });
  });

  it('renders separate Brokers and Retirement sections, filter pills, KPIs, and applies focusGroup', () => {
    const splitOverview: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      totals: {
        ...SAMPLE_OVERVIEW.totals,
        brokers_usd: 360800,
        brokers_eur: 316491.23,
        broker_holdings_usd: 356000,
        broker_cash_usd: 4800,
        broker_accounts_count: 1,
        broker_unique_tickers_count: 2,
        retirement_usd: 71800,
        retirement_eur: 62982.46,
        retirement_holdings_usd: 71800,
        retirement_cash_usd: 0,
        retirement_accounts_count: 1,
        retirement_unique_tickers_count: 1,
        investable_usd: 432600,
        investable_eur: 379473.68,
      },
      broker_institutions: [SAMPLE_OVERVIEW.broker_institutions[0]],
      retirement_institutions: [
        {
          institution_id: 'demo_eu_bank',
          name: 'Demo Euro Bank & Pension',
          connector_type: 'enable_banking',
          country_group: 'ES',
          last_synced_at: '2026-04-06T08:00:00Z',
          last_sync_status: 'ok',
          is_fresh_24h: true,
          accounts_count: 1,
          holdings_count: 1,
          cash_usd: 0,
          holdings_usd: 71800,
          total_usd: 71800,
          total_eur: 62982.46,
          share_of_retirement_pct: 100,
          currencies: { EUR: 62982.46 },
          accounts: [
            {
              ...SAMPLE_OVERVIEW.broker_institutions[1].accounts[0],
              account_group: 'retirement',
            },
          ],
        },
      ],
    };

    render(
      <AccountsTab
        overview={splitOverview}
        currency="USD"
        bridge={makeBridge()}
        focusInstitutionId="demo_eu_bank"
        focusGroup="retirement"
        focusNonce={1}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );

    const retirementRegion = screen.getByRole('region', { name: 'Retirement' });
    expect(within(retirementRegion).getByText('Demo Euro Bank & Pension')).toBeInTheDocument();
    expect(within(retirementRegion).getByText('Demo EU Pension Fund')).toBeInTheDocument();
    expect(within(retirementRegion).getByText(/100\.0% of Retirement/i)).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Brokers' })).not.toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Banks and Cash' })).not.toBeInTheDocument();

    const groupBar = screen.getByRole('group', { name: /Account Group Filter/i });
    fireEvent.click(within(groupBar).getByRole('button', { name: 'All' }));
    expect(screen.getByRole('region', { name: 'Retirement' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Banks and Cash' })).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText('Filter by Institution'), { target: { value: '' } });
    expect(screen.getByRole('region', { name: 'Brokers' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Retirement' })).toBeInTheDocument();
    expect(screen.getByRole('region', { name: 'Banks and Cash' })).toBeInTheDocument();
  });

  it('drops a click-through group on the next institution change but keeps one the user picked', () => {
    const renderFocused = () =>
      render(
        <AccountsTab
          overview={SAMPLE_OVERVIEW}
          currency="USD"
          bridge={makeBridge()}
          focusInstitutionId="demo_ibkr"
          focusGroup="brokers"
          focusNonce={1}
          onUpdateAccount={vi.fn(async () => {})}
          onOpenConnections={vi.fn()}
        />,
      );
    const pill = (name: string) =>
      within(screen.getByRole('group', { name: /Account Group Filter/i })).getByRole('button', { name });
    const pickBank = () =>
      fireEvent.change(screen.getByLabelText('Filter by Institution'), { target: { value: 'demo_us_bank' } });

    const { unmount } = renderFocused();
    expect(pill('Brokers')).toHaveAttribute('aria-pressed', 'true');
    pickBank();
    expect(pill('All')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('region', { name: 'Banks and Cash' })).toBeInTheDocument();
    unmount();

    renderFocused();
    fireEvent.click(pill('Brokers'));
    pickBank();
    expect(pill('Brokers')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText(/No accounts or holdings match/i)).toBeInTheDocument();
  });

  it('suppresses negative zero for tiny negative JPY native amounts (-0.4 -> ¥0)', () => {
    const jpyOverview: AccountsOverviewReport = {
      ...SAMPLE_OVERVIEW,
      bank_institutions: [
        {
          ...SAMPLE_OVERVIEW.bank_institutions[0],
          currencies: { JPY: -0.4 },
          accounts: [
            {
              ...SAMPLE_OVERVIEW.bank_institutions[0].accounts[0],
              id: 'demo_jpy_zero',
              effective_name: 'Demo JPY Checking',
              currency: 'JPY',
              cash_balance_local: -0.4,
              cash_balance_usd: -0.002,
              cash_balance_eur: -0.002,
              total_value_usd: -0.002,
              total_value_eur: -0.002,
            },
          ],
        },
      ],
    };
    const { container } = render(
      <AccountsTab
        overview={jpyOverview}
        currency="USD"
        bridge={makeBridge()}
        onUpdateAccount={vi.fn(async () => {})}
        onOpenConnections={vi.fn()}
      />,
    );
    expect(container.textContent).not.toContain('-¥0');
    expect(container.textContent).toContain('¥0');
  });
});
