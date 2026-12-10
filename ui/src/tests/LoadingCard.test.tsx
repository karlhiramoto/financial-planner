import { render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { LoadingCard } from '../components/LoadingCard';
import { AnalystTab } from '../components/AnalystTab';
import { OverviewTab } from '../components/OverviewTab';
import { makeBridge } from './fixtures';

describe('LoadingCard', () => {
  it('renders the same markup the tabs used to inline', () => {
    const { container } = render(<LoadingCard message="Loading Net Worth overview..." />);
    expect(container.innerHTML).toBe(
      '<div class="fp-card"><p class="fp-muted">Loading Net Worth overview...</p></div>',
    );
  });

  it('renders ampersands as text, matching the old &amp; entity markup', () => {
    const { container } = render(<LoadingCard message="Loading Accounts & Holdings overview..." />);
    expect(container.querySelector('p.fp-muted')?.textContent).toBe(
      'Loading Accounts & Holdings overview...',
    );
  });

  it('is what a tab renders before its first payload arrives', () => {
    const overview = render(
      <OverviewTab netWorth={null} currency="USD" bridge={makeBridge()} onLoadDemo={vi.fn()} />,
    );
    expect(overview.container.innerHTML).toBe(
      '<div class="fp-card"><p class="fp-muted">Loading Net Worth overview...</p></div>',
    );
    overview.unmount();

    const analyst = render(
      <AnalystTab
        performance={null}
        currency="USD"
        timeframe="1Y"
        selectedBenchmarks={[]}
        bridge={makeBridge()}
        onChangeFilters={vi.fn()}
      />,
    );
    expect(analyst.container.textContent).toBe(
      'Loading Portfolio Analyst & benchmark comparisons...',
    );
  });
});
