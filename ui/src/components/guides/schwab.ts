/**
 * Linking guides for Charles Schwab (`schwab_api` Trader API and `schwab_mcp` official MCP).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildSchwabApiGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, saveAction, reservedSlugWarning, usCountryHint } = base;
  return {
    connectorType,
    title: 'Schwab Individual Developer API',
    postureBadge: 'GET-Only Trader API · OAuth 2.0',
    summary:
      'Reads accounts, positions, and transactions from Charles Schwab via strictly HTTP GET requests (zero order or transfer endpoints).',
    steps: [
      [
        'Create a personal Trader API app in the ',
        { strong: 'Schwab Developer Portal' },
        ' (',
        { code: 'developer.schwab.com' },
        ') and complete OAuth 2.0 PKCE to obtain your token JSON (',
        { code: 'access_token' },
        ', ',
        { code: 'refresh_token' },
        ', ',
        { code: 'expires_at' },
        ').',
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
        ', save ',
        { code: 'oauth_token_json' },
        ' under slug ',
        { code: slugDisplay },
        ' — and optionally save ',
        { code: 'client_id' },
        ' and ',
        { code: 'client_secret' },
        ' so expired access tokens refresh automatically.',
      ],
      [
        'Connect your US VPN (if enabled) and click ',
        { strong: 'Sync US' },
        ' at the top of this tab.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'oauth_token_json', label: 'oauth_token_json' },
      { slugMode: 'institution', field: 'client_id', label: 'client_id', optional: true },
      { slugMode: 'institution', field: 'client_secret', label: 'client_secret', optional: true },
    ],
    countryHint: usCountryHint,
    reservedSlugWarning,
    setupLink: {
      label: 'Open Schwab Developer Portal',
      url: 'https://developer.schwab.com',
    },
  };
}

export function buildSchwabMcpGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, saveAction, reservedSlugWarning, usCountryHint } = base;
  return {
    connectorType,
    title: 'Schwab Official MCP',
    postureBadge: 'Pilot · Read-Only Allowlist',
    summary:
      'Pluggable on-demand client for Charles Schwab’s official remote MCP pilot, enforcing a strict read-only tool allowlist.',
    steps: [
      [
        'Paste your Schwab MCP pilot HTTPS endpoint into ',
        { strong: 'Optional Remote MCP URL' },
        ' above (required for ',
        { code: 'schwab_mcp' },
        '), set Country / VPN Group to ',
        { code: 'US' },
        ', and click ',
        { strong: saveAction },
        '.',
      ],
      [
        'In ',
        { strong: 'Store API Token in OS Keyring' },
        ', save your OAuth token JSON (containing ',
        { code: 'access_token' },
        ') under slug ',
        { code: slugDisplay },
        ' and field ',
        { code: 'oauth_token_json' },
        '.',
      ],
      [
        'Connect your US VPN (if enabled) and click ',
        { strong: 'Sync US' },
        ' at the top of this tab.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'oauth_token_json', label: 'oauth_token_json' },
    ],
    countryHint: usCountryHint,
    reservedSlugWarning,
    safetyNote: {
      tone: 'info',
      segments: [
        'No Schwab MCP pilot access yet? Select ',
        { strong: 'Schwab Dev API (GET-Only)' },
        ' above — it works today with any personal ',
        { code: 'developer.schwab.com' },
        ' app.',
      ],
    },
  };
}
