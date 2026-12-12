/**
 * Linking guide for legacy Teller (`teller`, discontinued).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildTellerGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'Teller.io (Discontinued — API Shut Down July 2026)',
    postureBadge: 'Discontinued · Migrate to Plaid or SimpleFIN',
    summary:
      'Teller.io permanently withdrew and shut down its developer API product in July 2026. Existing rows remain readable so you can keep historical ledger data or delete them cleanly.',
    steps: [
      [
        'Do not create new ',
        { code: 'teller' },
        ' connections — Teller signups and live API endpoints are no longer active.',
      ],
      [
        'For free US/CA bank & credit card syncing (up to 10 live banks), add a new ',
        { strong: 'Plaid (US/CA Banks & Cards)' },
        ' institution instead.',
      ],
      [
        'For a paid multi-bank bridge ($1.50/mo or $15/yr for up to 25 US/CA banks), add a ',
        { strong: 'SimpleFIN Bridge' },
        ' institution instead.',
      ],
      [
        'Once migrated, disable (to keep historical transactions) or delete this legacy ',
        { code: slugDisplay },
        ' row.',
      ],
    ],
    keyringShortcuts: [],
    reservedSlugWarning,
    safetyNote: {
      tone: 'warn',
      segments: [
        'Legacy Teller.io rows can no longer sync with Teller’s discontinued API. Switch to ',
        { strong: 'Plaid' },
        ' (free Trial up to 10 live connections) or ',
        { strong: 'SimpleFIN Bridge' },
        ' for ongoing US bank & card updates.',
      ],
    },
  };
}
