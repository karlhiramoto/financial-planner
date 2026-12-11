/**
 * Linking guides for Interactive Brokers (`ibkr_flex` Flex Web Service and `ibkr_mcp` official MCP).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildIbkrFlexGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, country, saveAction, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'IBKR Flex Web Service',
    postureBadge: 'Read-Only XML · Zero Order Endpoints',
    summary:
      'Pulls accounts, cash balances, holdings, tax lots, and trades via IBKR Flex Web Service XML with zero order-placement endpoints.',
    steps: [
      [
        'In ',
        { strong: 'IBKR Client Portal' },
        ' (Performance & Reports → Flex Queries), create an ',
        { strong: 'Activity Flex Query' },
        ' in ',
        { code: 'XML' },
        ' format including Account Information, Cash Report, Open Positions (Summary + Lot detail), Trades, and Cash Transactions, then paste its ',
        { strong: 'Query ID' },
        ' above.',
      ],
      [
        'Under Settings → Flex Web Service Configuration, enable Flex Web Service and generate a read-only ',
        { strong: 'Flex Token' },
        ' (valid up to 1 year).',
      ],
      [
        'Click ',
        { strong: saveAction },
        ' above, then store the Flex Token in ',
        { strong: 'Store API Token in OS Keyring' },
        ' under slug ',
        { code: slugDisplay },
        ' and field ',
        { code: 'token' },
        '.',
      ],
      [
        'Connect your matching VPN (if enabled) and click ',
        { strong: `Sync ${country}` },
        ' at the top of this tab.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'token', label: 'token (Flex Token)' },
    ],
    reservedSlugWarning,
    setupLink: {
      label: 'Open IBKR Client Portal',
      url: 'https://portal.interactivebrokers.com',
    },
  };
}

export function buildIbkrMcpGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, country, saveAction, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'IBKR Official MCP',
    postureBadge: 'On-Demand MCP · Read-Only Allowlist',
    summary:
      'Connects on demand to IBKR’s official remote MCP server using a strict read-only tool allowlist and closes the session immediately after sync.',
    steps: [
      [
        'Leave the Remote MCP URL blank to use ',
        { code: 'https://api.ibkr.com/v1/api/mcp-public' },
        ' (or enter a custom HTTPS endpoint above) and click ',
        { strong: saveAction },
        '.',
      ],
      [
        'Complete OAuth 2.1 authorization for IBKR MCP to obtain your token JSON containing ',
        { code: 'access_token' },
        ' (do not opt into IBKR Autonomous Trading).',
      ],
      [
        'In ',
        { strong: 'Store API Token in OS Keyring' },
        ', save the token JSON under slug ',
        { code: slugDisplay },
        ' and field ',
        { code: 'oauth_token_json' },
        '.',
      ],
      [
        'Connect your matching VPN (if enabled) and click ',
        { strong: `Sync ${country}` },
        ' at the top of this tab.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'oauth_token_json', label: 'oauth_token_json' },
    ],
    reservedSlugWarning,
    safetyNote: {
      tone: 'info',
      segments: [
        'Every order/trade tool is blocked by the read-only client. Prefer ',
        { strong: 'IBKR Flex Web Service' },
        ' if you want lot-level tax history without periodic OAuth renewals.',
      ],
    },
    setupLink: {
      label: 'Open IBKR Client Portal',
      url: 'https://portal.interactivebrokers.com',
    },
  };
}
