/**
 * Linking guide for SimpleFIN Bridge (`simplefin`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildSimplefinGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, saveAction, reservedSlugWarning, usCountryHint } = base;
  return {
    connectorType,
    title: 'SimpleFIN Bridge (US Banks & Cards)',
    postureBadge: 'Structurally Read-Only · US Aggregator',
    summary:
      'Connects US checking, savings, and credit cards via SimpleFIN Bridge using a one-time Setup Token exchanged for a read-only Access URL.',
    steps: [
      [
        'Link your US banks/cards in ',
        { strong: 'SimpleFIN Bridge' },
        ' (',
        { code: 'beta-bridge.simplefin.org' },
        ') and generate a one-time Base64 ',
        { strong: 'Setup Token' },
        '.',
      ],
      [
        'Set Country / VPN Group to ',
        { code: 'US' },
        ' and click ',
        { strong: saveAction },
        ' above.',
      ],
      [
        'In ',
        { strong: 'Store API Token in OS Keyring' },
        ', save the token under slug ',
        { code: slugDisplay },
        ' and field ',
        { code: 'setup_token' },
        ' (or save a previously claimed ',
        { code: 'access_url' },
        ' directly).',
      ],
      [
        'Connect your US VPN (if enabled) and click ',
        { strong: 'Sync US' },
        ' above — the first sync automatically claims your read-only ',
        { code: 'access_url' },
        ' in OS Keyring and deletes the consumed ',
        { code: 'setup_token' },
        '.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'setup_token', label: 'setup_token (one-time)' },
      { slugMode: 'institution', field: 'access_url', label: 'access_url', optional: true },
    ],
    countryHint: usCountryHint,
    reservedSlugWarning,
    setupLink: {
      label: 'Open SimpleFIN Bridge',
      url: 'https://beta-bridge.simplefin.org',
    },
  };
}
