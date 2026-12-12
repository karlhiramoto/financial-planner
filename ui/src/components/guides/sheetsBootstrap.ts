/**
 * Linking guide for the one-time Google Sheets bootstrap (`sheets_bootstrap`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildSheetsBootstrapGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'One-Time Google Sheets Bootstrap',
    postureBadge: 'Read-Only Migration · No API Key',
    summary:
      'Imports historical net worth, holdings, and target weights once from read-only Google Sheets JSON exports into your local SQLite ledger.',
    steps: [
      [
        'Export spreadsheet tabs via ',
        { code: 'gsheets readonly' },
        ' into your private ',
        { code: 'imports/bootstrap/' },
        ' directory.',
      ],
      [
        'Run ',
        { code: 'import_sheets_bootstrap' },
        ' from chat to migrate historical rows into SQLite (no remote credentials required afterward).',
      ],
    ],
    keyringShortcuts: [],
    reservedSlugWarning,
  };
}
