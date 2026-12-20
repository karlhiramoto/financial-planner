import type { ReactElement } from 'react';
import { render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { AccountsTab } from '../components/AccountsTab';
import { AllocationTab } from '../components/AllocationTab';
import { AnalystTab } from '../components/AnalystTab';
import { ConnectionsTab } from '../components/ConnectionsTab';
import { LoadingCard } from '../components/LoadingCard';
import { OverviewTab } from '../components/OverviewTab';
import { PlanningTab } from '../components/PlanningTab';
import { RealEstateTab } from '../components/RealEstateTab';
import { SpendingTab } from '../components/SpendingTab';
import { TaxTab } from '../components/TaxTab';
import { makeBridge } from './fixtures';

const TAX_FILTERS = {
  min_loss_usd: 100,
  min_loss_pct: 5,
  tax_residency_pack: 'us_fed',
  roth_conversion_usd: 0,
  gain_harvest_target_usd: 0,
};

const SPENDING_FILTERS = {
  window: '90D' as const,
  include_pending: false,
};

const PLANNING_FILTERS = {
  mode: 'accumulation' as const,
  monthly_surplus_usd: 1000,
  horizon_years: 10,
  extra_mortgage_usd: 0,
  retirement_age: 60,
  life_expectancy: 90,
  annual_spend: 60000,
  annual_spend_currency: 'USD' as const,
  strategy: 'fixed_real' as const,
  runs: 100,
  fx_stress_pct: 0,
};

describe('LoadingCard', () => {
  it('renders the same markup the tabs used to inline', () => {
    const { container } = render(<LoadingCard message="Loading Net Worth overview..." />);
    expect(container.innerHTML).toBe(
      '<div class="fp-card"><p class="fp-muted">Loading Net Worth overview...</p></div>',
    );
  });

  it('renders ampersands as text and serializes them as &amp;, matching the old markup', () => {
    const { container } = render(<LoadingCard message="Loading Accounts & Holdings overview..." />);
    expect(container.querySelector('p.fp-muted')?.textContent).toBe(
      'Loading Accounts & Holdings overview...',
    );
    expect(container.innerHTML).toBe(
      '<div class="fp-card"><p class="fp-muted">Loading Accounts &amp; Holdings overview...</p></div>',
    );
  });

  it.each<readonly [string, () => ReactElement, string]>([
    [
      'OverviewTab',
      () => (
        <OverviewTab netWorth={null} currency="USD" bridge={makeBridge()} onLoadDemo={vi.fn()} />
      ),
      'Loading Net Worth overview...',
    ],
    [
      'AccountsTab',
      () => (
        <AccountsTab
          overview={null}
          currency="USD"
          bridge={makeBridge()}
          onUpdateAccount={vi.fn(async () => {})}
          onOpenConnections={vi.fn()}
        />
      ),
      'Loading Accounts &amp; Holdings overview...',
    ],
    [
      'AllocationTab',
      () => (
        <AllocationTab
          rebalancing={null}
          currency="USD"
          bridge={makeBridge()}
          onRecalculate={vi.fn(async () => {})}
        />
      ),
      'Loading Allocation &amp; Rebalancing analysis...',
    ],
    [
      'AnalystTab',
      () => (
        <AnalystTab
          performance={null}
          currency="USD"
          timeframe="1Y"
          selectedBenchmarks={[]}
          bridge={makeBridge()}
          onChangeFilters={vi.fn(async () => {})}
        />
      ),
      'Loading Portfolio Analyst &amp; benchmark comparisons...',
    ],
    [
      'TaxTab',
      () => (
        <TaxTab
          tlh={null}
          taxPlan={null}
          currency="USD"
          filters={TAX_FILTERS}
          bridge={makeBridge()}
          onRecalculate={vi.fn(async () => {})}
        />
      ),
      'Loading Tax Planning &amp; Tax-Loss Harvesting analysis...',
    ],
    [
      'SpendingTab',
      () => (
        <SpendingTab
          spending={null}
          currency="USD"
          filters={SPENDING_FILTERS}
          bridge={makeBridge()}
          onChangeFilters={vi.fn(async () => {})}
          onRefresh={vi.fn(async () => {})}
        />
      ),
      'Loading Banking &amp; Multi-Currency Spending analysis...',
    ],
    [
      'RealEstateTab',
      () => <RealEstateTab realEstate={null} currency="USD" bridge={makeBridge()} />,
      'Loading Real Estate &amp; Mortgage analytics...',
    ],
    [
      'PlanningTab',
      () => (
        <PlanningTab
          accumulation={null}
          drawdown={null}
          currency="USD"
          filters={PLANNING_FILTERS}
          bridge={makeBridge()}
          onRecalculate={vi.fn(async () => {})}
        />
      ),
      'Loading Accumulation &amp; Retirement Drawdown Planning models...',
    ],
    [
      'ConnectionsTab',
      () => (
        <ConnectionsTab
          connections={null}
          bridge={makeBridge()}
          canSync={false}
          syncPending={false}
          syncingCountry={null}
          onSyncCountry={vi.fn(async () => {})}
          onRefresh={vi.fn(async () => {})}
          onLoadDemo={vi.fn(async () => {})}
          onSwitchToLive={vi.fn(async () => {})}
        />
      ),
      'Loading connections &amp; sync status...',
    ],
  ])('renders exact placeholder markup in %s when its required payload(s) are null', (_name, renderTab, expectedHtmlText) => {
    const { container } = render(renderTab());
    expect(container.innerHTML).toBe(
      `<div class="fp-card"><p class="fp-muted">${expectedHtmlText}</p></div>`,
    );
  });
});
