/**
 * Linking guide for any other or unknown connector type.
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildCustomGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, country, saveAction, reservedSlugWarning } = base;
  return {
    connectorType,
    title: connectorType || 'Custom Institution',
    postureBadge: 'Strictly Read-Only',
    summary: 'Save this institution in your local ledger, then store any required read-only credentials in OS Keyring.',
    steps: [
      ['Click ', { strong: saveAction }, ' above to save this institution configuration locally.'],
      [
        'If this connector requires API credentials, store them under slug ',
        { code: slugDisplay },
        ' in ',
        { strong: 'Store API Token in OS Keyring' },
        '.',
      ],
      ['Click ', { strong: `Sync ${country}` }, ' at the top of this tab to pull fresh read-only data.'],
    ],
    keyringShortcuts: [],
    reservedSlugWarning,
  };
}
