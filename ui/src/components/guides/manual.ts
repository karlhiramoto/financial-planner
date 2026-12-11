/**
 * Linking guide for manual entry (`manual`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildManualGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, saveAction, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'Manual Institution',
    postureBadge: 'Local Only · No Sync Required',
    summary:
      'Tracks accounts locally in SQLite without remote API polling or OS Keyring credentials.',
    steps: [
      ['Click ', { strong: saveAction }, ' above to update this institution’s metadata in your local ledger.'],
      [
        'Update balances or positions via statement ingestion (',
        { code: 'ingest_documents' },
        ') or local ledger imports whenever needed.',
      ],
    ],
    keyringShortcuts: [],
    reservedSlugWarning,
  };
}
