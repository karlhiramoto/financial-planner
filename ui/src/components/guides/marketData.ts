/**
 * Linking guide for the built-in market prices, FX and benchmarks feed (`market_data`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildMarketDataGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'Daily Market Prices, FX & Benchmarks',
    postureBadge: 'GLOBAL · No API Key',
    summary:
      'Built-in global price, EUR/USD FX, and benchmark feed with a 24-hour local cache and offline fallback.',
    steps: [
      [
        'No credentials are required. Click ',
        { strong: 'Sync GLOBAL' },
        ' at the top of this tab to refresh daily prices, FX rates, and benchmarks.',
      ],
    ],
    keyringShortcuts: [],
    reservedSlugWarning,
  };
}
