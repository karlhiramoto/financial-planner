/**
 * Linking guide for Robinhood (`robinhood_mcp` official MCP).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildRobinhoodMcpGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, slugDisplay, saveAction, reservedSlugWarning, usCountryHint } = base;
  return {
    connectorType,
    title: 'Robinhood Official MCP',
    postureBadge: 'On-Demand MCP · Read-Only Allowlist',
    summary:
      'Connects on demand to Robinhood’s official remote MCP endpoint (equities, options, crypto, tax lots, and optional Robinhood Banking/Credit Card) using OAuth 2.1 PKCE + Dynamic Client Registration and a strict read-only allowlist.',
    steps: [
      [
        'Leave the Remote MCP URL blank to use ',
        { code: 'https://agent.robinhood.com/mcp/trading' },
        ', set Country / VPN Group to ',
        { code: 'US' },
        ', and click ',
        { strong: saveAction },
        '.',
      ],
      [
        'Click ',
        { strong: 'Authorize OAuth' },
        ' on your Robinhood row in the table above to run the built-in OAuth 2.1 PKCE login flow (or manually store ',
        { code: 'oauth_token_json' },
        ' in OS Keyring under slug ',
        { code: slugDisplay },
        ').',
      ],
      [
        'Complete Robinhood sign-in and mobile 2FA, copy the ',
        { code: 'http://localhost:8766/callback?code=...&state=...' },
        ' URL from your browser address bar, and paste it into Step 2 to save refreshable tokens straight into OS Keyring.',
      ],
      [
        'Connect your US VPN (if enabled) and click ',
        { strong: 'Sync US' },
        ' at the top of this tab.',
      ],
    ],
    keyringShortcuts: [
      { slugMode: 'institution', field: 'oauth_token_json', label: 'oauth_token_json', optional: true },
    ],
    countryHint: usCountryHint,
    reservedSlugWarning,
    safetyNote: {
      tone: 'warn',
      segments: [
        { strong: 'Safety requirement:' },
        ' Financial Planner blocks all order/trade tools and reads balances, positions, tax lots, and history only. If Robinhood prompts you to open an MCP / Agentic sub-account during onboarding, leave it unfunded ($0) and toggle ',
        { strong: 'Trade approvals ON' },
        ' in the Robinhood app (MCP account → Agent Settings → Safety Controls).',
      ],
    },
    setupLink: {
      label: 'Open Robinhood Agentic Trading Docs',
      url: 'https://robinhood.com/us/en/support/articles/agentic-trading-overview/#ConnectyourAIagent',
    },
  };
}
