import { isSafeHttpUrl } from '../types';

export type GuideSegment = string | { code: string } | { strong: string };

export interface ConnectorTypeOption {
  value: string;
  label: string;
}

export const CONNECTOR_TYPE_OPTIONS: ReadonlyArray<ConnectorTypeOption> = [
  { value: 'ibkr_flex', label: 'IBKR Flex Web Service (Read-Only)' },
  { value: 'ibkr_mcp', label: 'IBKR Official MCP (Read-Only Client)' },
  { value: 'schwab_api', label: 'Schwab Dev API (GET-Only)' },
  { value: 'schwab_mcp', label: 'Schwab Official MCP (Read-Only Client)' },
  { value: 'robinhood_mcp', label: 'Robinhood Official MCP (Read-Only Client)' },
  { value: 'enable_banking', label: 'Enable Banking (EU PSD2/XS2A AIS)' },
  { value: 'simplefin', label: 'SimpleFIN Bridge (US Banks & Cards)' },
  { value: 'plaid', label: 'Plaid (US/CA Banks & Cards)' },
  { value: 'browser_fallback', label: 'Browser Statement Download Portal' },
];

export const RESERVED_SHARED_SLUGS = new Set(['enable_banking', 'plaid', 'gdrive_oauth']);

export interface KeyringShortcut {
  slugMode: 'institution' | 'shared_enable_banking' | 'shared_plaid' | 'shared_gdrive_oauth';
  field: string;
  label: string;
  optional?: boolean;
  status?: 'set' | 'stored';
}

export interface SetupExternalLink {
  label: string;
  url: string;
}

export interface LinkingGuideContext {
  slug: string;
  countryGroup: string;
  countryGroupCodes?: string[];
  isEditing: boolean;
  sharedEnableBanking?: {
    has_private_key: boolean;
    has_app_id: boolean;
    ready: boolean;
  };
  sharedPlaid?: {
    has_client_id: boolean;
    has_secret: boolean;
    has_sandbox_secret?: boolean;
    client_id_valid?: boolean;
    secret_valid?: boolean;
    sandbox_secret_valid?: boolean;
    production_ready?: boolean;
    sandbox_ready?: boolean;
    ready: boolean;
  };
  gdriveStandaloneOauthConfigured?: boolean;
  importsDir?: string;
}

export interface InstitutionLinkingGuide {
  connectorType: string;
  title: string;
  postureBadge: string;
  summary: string;
  steps: GuideSegment[][];
  keyringShortcuts: KeyringShortcut[];
  countryHint?: GuideSegment[];
  reservedSlugWarning?: GuideSegment[];
  safetyNote?: {
    tone: 'info' | 'warn';
    segments: GuideSegment[];
  };
  setupLink?: SetupExternalLink;
}

/** Matches server-side `app_add_institution` slug normalization (`strip().lower().replace(" ", "_")`). */
export function normalizeInstitutionSlugPreview(raw: string): string {
  return raw.trim().toLowerCase().replace(/ /g, '_');
}

export function resolveKeyringShortcutSlug(
  shortcut: KeyringShortcut,
  rawInstitutionSlug: string,
  isEditing = false,
): string {
  if (shortcut.slugMode === 'shared_enable_banking') return 'enable_banking';
  if (shortcut.slugMode === 'shared_plaid') return 'plaid';
  if (shortcut.slugMode === 'shared_gdrive_oauth') return 'gdrive_oauth';
  const normalized = normalizeInstitutionSlugPreview(rawInstitutionSlug);
  if (!isEditing && normalized && RESERVED_SHARED_SLUGS.has(normalized)) {
    return '';
  }
  return normalized;
}

function buildManualImportPath(importsDir: string | undefined, slugDisplay: string): string {
  const trimmed = (importsDir || '').trim().replace(/[\\/]+$/, '');
  if (!trimmed) {
    return `\${PLUGIN_DATA}/imports/manual/${slugDisplay}/`;
  }
  const sep = trimmed.includes('\\') && !trimmed.includes('/') ? '\\' : '/';
  return `${trimmed}${sep}manual${sep}${slugDisplay}${sep}`;
}

function buildEuSyncActionSegments(country: string, countryGroupCodes?: string[]): GuideSegment[] {
  if (country !== 'US' && country !== 'GLOBAL') {
    return [{ strong: `Sync ${country}` }];
  }
  const euCodes = (countryGroupCodes || [])
    .map((c) => c.trim().toUpperCase())
    .filter((c) => Boolean(c) && c !== 'US' && c !== 'GLOBAL');
  const uniqueEuCodes = Array.from(new Set(euCodes));
  if (uniqueEuCodes.length === 0) {
    return [{ strong: 'Sync ES' }, ' or ', { strong: 'Sync EU' }];
  }
  const prioritized = [
    ...['ES', 'EU'].filter((code) => uniqueEuCodes.includes(code)),
    ...uniqueEuCodes.filter((code) => code !== 'ES' && code !== 'EU'),
  ].slice(0, 3);
  if (prioritized.length === 1) {
    return [{ strong: `Sync ${prioritized[0]}` }];
  }
  if (prioritized.length === 2) {
    return [{ strong: `Sync ${prioritized[0]}` }, ' or ', { strong: `Sync ${prioritized[1]}` }];
  }
  return [
    { strong: `Sync ${prioritized[0]}` },
    ', ',
    { strong: `Sync ${prioritized[1]}` },
    ', or ',
    { strong: `Sync ${prioritized[2]}` },
  ];
}

export function getInstitutionLinkingGuide(
  connectorType: string,
  ctx: LinkingGuideContext,
): InstitutionLinkingGuide {
  const normalizedSlug = normalizeInstitutionSlugPreview(ctx.slug);
  const isReservedNewSlug = !ctx.isEditing && Boolean(normalizedSlug) && RESERVED_SHARED_SLUGS.has(normalizedSlug);
  const slugDisplay = !isReservedNewSlug && normalizedSlug ? normalizedSlug : '<your-slug>';
  const country = (ctx.countryGroup || 'GLOBAL').trim().toUpperCase() || 'GLOBAL';
  const saveAction = ctx.isEditing ? 'Save Changes' : 'Save';

  const reservedSlugWarning: GuideSegment[] | undefined = isReservedNewSlug
    ? [
        'Slug ',
        { code: normalizedSlug },
        ' is reserved for shared OS Keyring credentials — use a per-institution slug (e.g. ',
        {
          code:
            normalizedSlug === 'enable_banking'
              ? 'openbank_es'
              : normalizedSlug === 'plaid'
                ? 'chase_us'
                : 'my_statements',
        },
        ') instead.',
      ]
    : undefined;

  const usCountryHint: GuideSegment[] | undefined =
    country !== 'US' && country !== 'GLOBAL'
      ? [
          'Country / VPN Group is currently ',
          { code: country },
          ' — US brokers and banks typically belong in ',
          { code: 'US' },
          '.',
        ]
      : undefined;

  switch (connectorType) {
    case 'ibkr_flex':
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

    case 'ibkr_mcp':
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

    case 'schwab_api':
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

    case 'schwab_mcp':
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

    case 'robinhood_mcp':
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

    case 'enable_banking': {
      const eb = ctx.sharedEnableBanking;
      const appIdStatus: 'set' | 'stored' | undefined = eb?.ready
        ? 'set'
        : eb?.has_app_id && !eb?.has_private_key
          ? 'stored'
          : undefined;
      const keyStatus: 'set' | undefined = eb?.has_private_key ? 'set' : undefined;
      let sharedSetupStep: GuideSegment[];

      if (eb?.ready) {
        sharedSetupStep = [
          'Shared Enable Banking app credentials (',
          { code: 'enable_banking:app_id' },
          ' and ',
          { code: 'private_key_pem' },
          ') are already stored in OS Keyring — skip shared key setup and reuse them for this bank.',
        ];
      } else if (eb?.has_private_key && eb?.has_app_id && !eb.ready) {
        sharedSetupStep = [
          'Your shared ',
          { code: 'enable_banking:private_key_pem' },
          ' is stored, but ',
          { code: 'enable_banking:app_id' },
          ' looks invalid (check for stray spaces or parentheses). Re-save a valid ',
          { code: 'app_id' },
          ' under slug ',
          { code: 'enable_banking' },
          ' in OS Keyring.',
        ];
      } else if (eb?.has_private_key && !eb?.has_app_id) {
        sharedSetupStep = [
          'Shared ',
          { code: 'enable_banking:private_key_pem' },
          ' is stored. Finish one-time setup by saving your Enable Banking ',
          { code: 'app_id' },
          ' under shared slug ',
          { code: 'enable_banking' },
          ' in OS Keyring.',
        ];
      } else if (!eb?.has_private_key && eb?.has_app_id) {
        sharedSetupStep = [
          'Shared ',
          { code: 'enable_banking:app_id' },
          ' is stored. Finish one-time setup by uploading your RSA ',
          { code: 'private_key_pem' },
          ' (via ',
          { strong: 'Select PEM File' },
          ') under shared slug ',
          { code: 'enable_banking' },
          ' in OS Keyring.',
        ];
      } else {
        sharedSetupStep = [
          'One-time app setup: Create a free Restricted Production app in ',
          { strong: 'Enable Banking Control Panel' },
          ' (',
          { code: 'enablebanking.com/cp' },
          '), register an HTTPS Redirect URL, and store its ',
          { code: 'app_id' },
          ' and RSA ',
          { code: 'private_key_pem' },
          ' (using ',
          { strong: 'Select PEM File' },
          ') once under shared slug ',
          { code: 'enable_banking' },
          ' in OS Keyring.',
        ];
      }

      const euCountryHint: GuideSegment[] | undefined =
        country === 'US' || country === 'GLOBAL'
          ? [
              'Country / VPN Group is currently ',
              { code: country },
              ' — switch it to ',
              { code: 'ES' },
              ' or ',
              { code: 'EU' },
              ' for European PSD2 banks.',
            ]
          : undefined;

      return {
        connectorType,
        title: 'Enable Banking (EU PSD2/XS2A AIS)',
        postureBadge: 'AIS-Only PSD2 · Zero Payments',
        summary:
          'Connects European banks and cards via Enable Banking’s free Restricted Production AIS tier (balances & transactions only; up to 180-day consent).',
        steps: [
          sharedSetupStep,
          ctx.isEditing
            ? [
                'Verify Country ',
                { code: 'ES' },
                ' or ',
                { code: 'EU' },
                ' and click ',
                { strong: saveAction },
                ' if you updated any settings above.',
              ]
            : [
                'Enter a per-bank slug above (e.g. ',
                { code: 'openbank_es' },
                ', ',
                { code: 'revolut_es' },
                ' — never ',
                { code: 'enable_banking' },
                '), pick Country ',
                { code: 'ES' },
                ' or ',
                { code: 'EU' },
                ', and click ',
                { strong: saveAction },
                ' (leave per-bank App ID & Session ID blank).',
              ],
          [
            'In ',
            { strong: 'Linked Financial Institutions' },
            ' above, click ',
            { strong: 'Authorize SCA' },
            ' (or ',
            { strong: 'Renew SCA' },
            ') on ',
            { code: slugDisplay },
            ' → ',
            { strong: 'Load Banks' },
            ' → ',
            { strong: '1. Generate Bank Login Link' },
            ', approve read-only access in your browser, then paste the full redirect URL (',
            { code: '?code=...&state=...' },
            ') into ',
            { strong: '2. Complete Authorization' },
            ' (saves ',
            { code: `${slugDisplay}:session_id` },
            ' automatically).',
          ],
          [
            'Click ',
            ...buildEuSyncActionSegments(country, ctx.countryGroupCodes),
            ' at the top of this tab to pull balances and transactions (renew SCA every ~180 days when alerted).',
          ],
        ],
        keyringShortcuts: [
          {
            slugMode: 'shared_enable_banking',
            field: 'app_id',
            label: 'enable_banking · app_id',
            status: appIdStatus,
          },
          {
            slugMode: 'shared_enable_banking',
            field: 'private_key_pem',
            label: 'enable_banking · private_key_pem',
            status: keyStatus,
          },
          {
            slugMode: 'shared_enable_banking',
            field: 'redirect_url',
            label: 'enable_banking · redirect_url',
            optional: true,
          },
        ],
        countryHint: euCountryHint,
        reservedSlugWarning,
        safetyNote: {
          tone: 'info',
          segments: [
            'One shared ',
            { code: 'enable_banking' },
            ' key pair works across all your EU banks; each bank keeps its own ',
            { code: 'session_id' },
            ' created by ',
            { strong: 'Authorize SCA' },
            '.',
          ],
        },
        setupLink: {
          label: 'Open Enable Banking Control Panel',
          url: 'https://enablebanking.com/cp/',
        },
      };
    }

    case 'simplefin':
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

    case 'plaid': {
      const sharedPlaid = ctx.sharedPlaid;
      const plaidProdReady = Boolean(sharedPlaid?.production_ready ?? sharedPlaid?.ready);
      const plaidSandboxReady = Boolean(sharedPlaid?.sandbox_ready ?? plaidProdReady);
      const hasClientId = Boolean(sharedPlaid?.has_client_id);
      const hasSecret = Boolean(sharedPlaid?.has_secret);
      const hasSandboxSecret = Boolean(sharedPlaid?.has_sandbox_secret);
      const clientIdValid = sharedPlaid?.client_id_valid ?? (hasClientId && plaidProdReady);
      const secretValid = sharedPlaid?.secret_valid ?? (hasSecret && plaidProdReady);
      const sandboxSecretValid = sharedPlaid?.sandbox_secret_valid ?? false;
      const configuredGroups = new Set((ctx.countryGroupCodes || []).map((c) => c.trim().toUpperCase()));
      const hasCaGroup = configuredGroups.has('CA');
      const plaidSyncLabel =
        country === 'CA' ? 'Sync CA' : country === 'GLOBAL' ? 'Sync GLOBAL' : 'Sync US';
      const singleInvalid =
        (hasClientId && sharedPlaid?.client_id_valid === false) ||
        (hasSecret && sharedPlaid?.secret_valid === false);

      const sharedCredStep: GuideSegment[] = plaidProdReady
        ? [
            'Shared Plaid Production/Trial credentials (',
            { code: 'plaid:client_id' },
            ' + ',
            { code: 'plaid:secret' },
            ') are already stored in OS Keyring — all US/CA Plaid banks reuse them automatically.',
          ]
        : plaidSandboxReady && !plaidProdReady
          ? [
              'Shared Plaid Sandbox credentials (',
              { code: 'plaid:client_id' },
              ' + ',
              { code: 'plaid:sandbox_secret' },
              ') are ready for Sandbox testing, but Production/Trial ',
              { code: 'plaid:secret' },
              hasSecret
                ? ' failed format validation — re-save your Production secret below for live banks.'
                : ' is not set yet — save it below before connecting live banks in Production.',
            ]
          : hasClientId && hasSecret
            ? [
                'Shared Plaid ',
                { code: 'plaid:client_id' },
                ' and ',
                { code: 'plaid:secret' },
                ' are stored in OS Keyring, but one or both values failed format validation — re-save both from ',
                { strong: 'Plaid Dashboard → Developers → Keys' },
                ' using the Pre-fill shortcuts below.',
              ]
            : hasClientId || hasSecret
              ? singleInvalid
                ? [
                    'Shared ',
                    { code: hasClientId ? 'plaid:client_id' : 'plaid:secret' },
                    ' is stored in OS Keyring but failed format validation — re-save ',
                    { code: hasClientId ? 'plaid:client_id' : 'plaid:secret' },
                    ' and save ',
                    { code: hasClientId ? 'plaid:secret' : 'plaid:client_id' },
                    ' from ',
                    { strong: 'Plaid Dashboard → Developers → Keys' },
                    ' using the Pre-fill shortcuts below.',
                  ]
                : [
                    'Finish shared Plaid setup: ',
                    { code: hasClientId ? 'plaid:client_id' : 'plaid:secret' },
                    ' is already stored — save ',
                    { code: hasClientId ? 'plaid:secret' : 'plaid:client_id' },
                    ' in ',
                    { strong: 'Store API Token in OS Keyring' },
                    ' (copy from ',
                    { strong: 'Plaid Dashboard → Developers → Keys' },
                    ').',
                  ]
              : [
                  'Sign up for a free ',
                  { strong: 'Plaid Trial Plan' },
                  ' (',
                  { code: 'dashboard.plaid.com/signup' },
                  ' — up to 10 live US/CA bank connections, no business registration needed), copy your ',
                  { strong: 'client_id' },
                  ' and ',
                  { strong: 'Production secret' },
                  ' from Developers → Keys, and save both once in OS Keyring under shared slug ',
                  { code: 'plaid' },
                  '.',
                ];

      const countryStepSegments: GuideSegment[] = ctx.isEditing
        ? hasCaGroup
          ? [
              'Verify Country / VPN Group (',
              { code: 'US' },
              ' or ',
              { code: 'CA' },
              ') and Plaid Environment (',
              { code: 'production' },
              ' or ',
              { code: 'sandbox' },
              '), then click ',
              { strong: saveAction },
              ' if you updated any settings above.',
            ]
          : [
              'Verify Country / VPN Group (',
              { code: 'US' },
              ') and Plaid Environment (',
              { code: 'production' },
              ' or ',
              { code: 'sandbox' },
              '), then click ',
              { strong: saveAction },
              ' if you updated any settings above.',
            ]
        : hasCaGroup
          ? [
              'Pick a per-bank slug (e.g. ',
              { code: 'chase_us' },
              ' or ',
              { code: 'amex_us' },
              '), set Country / VPN Group to ',
              { code: 'US' },
              ' (or ',
              { code: 'CA' },
              '), choose ',
              { code: 'production' },
              ' (includes the free Trial plan) or ',
              { code: 'sandbox' },
              ', and click ',
              { strong: saveAction },
              ' above.',
            ]
          : [
              'Pick a per-bank slug (e.g. ',
              { code: 'chase_us' },
              ' or ',
              { code: 'amex_us' },
              '), set Country / VPN Group to ',
              { code: 'US' },
              ', choose ',
              { code: 'production' },
              ' (includes the free Trial plan) or ',
              { code: 'sandbox' },
              ', and click ',
              { strong: saveAction },
              ' above.',
            ];

      const plaidCountryHint: GuideSegment[] | undefined =
        country !== 'US' && country !== 'CA' && country !== 'GLOBAL'
          ? hasCaGroup
            ? [
                'Plaid banks typically belong in ',
                { code: 'US' },
                ' or ',
                { code: 'CA' },
                ' — switch Country / VPN Group above if this bank uses a US/CA VPN.',
              ]
            : usCountryHint
          : undefined;

      return {
        connectorType,
        title: 'Plaid (US/CA Banks & Cards)',
        postureBadge: 'Read-Only · Hosted Link + Shared Keys',
        summary:
          'Connects US and Canadian checking, savings, credit cards, loans, and investment accounts via Plaid Hosted Link (handles Chase, BofA, Wells Fargo, and Amex OAuth natively — zero transfers or payments).',
        steps: [
          sharedCredStep,
          countryStepSegments,
          [
            'Find this institution in ',
            { strong: 'Linked Financial Institutions' },
            ' above and click ',
            { strong: 'Connect Plaid' },
            ' (or ',
            { strong: 'Repair / Re-Link' },
            ') to open ',
            { strong: 'Plaid Hosted Link' },
            ' in your browser, sign in at your bank, and click ',
            { strong: '2. Complete Link' },
            ' — the per-bank ',
            { code: `${slugDisplay}:access_token` },
            ' is stored automatically in OS Keyring.',
          ],
          [
            'Connect your matching VPN (if enabled) and click ',
            { strong: plaidSyncLabel },
            ' at the top of this tab.',
          ],
        ],
        keyringShortcuts: [
          {
            slugMode: 'shared_plaid',
            field: 'client_id',
            label: 'plaid:client_id',
            status: hasClientId ? (clientIdValid ? 'set' : 'stored') : undefined,
          },
          {
            slugMode: 'shared_plaid',
            field: 'secret',
            label: 'plaid:secret (Production/Trial)',
            status: hasSecret ? (secretValid ? 'set' : 'stored') : undefined,
          },
          {
            slugMode: 'shared_plaid',
            field: 'sandbox_secret',
            label: 'plaid:sandbox_secret',
            optional: true,
            status: hasSandboxSecret ? (sandboxSecretValid ? 'set' : 'stored') : undefined,
          },
        ],
        countryHint: plaidCountryHint,
        reservedSlugWarning,
        safetyNote: {
          tone: 'info',
          segments: [
            'Strictly read-only (balances, incremental transactions sync, and optional investment holdings — zero transfer or payment endpoints). If a bank later asks to re-login (',
            { code: 'ITEM_LOGIN_REQUIRED' },
            '), click ',
            { strong: 'Repair / Re-Link' },
            ' in ',
            { strong: 'Update Mode' },
            ' so it repairs your existing connection without consuming another slot of Plaid’s 10-Item Trial cap.',
          ],
        },
        setupLink: {
          label: 'Open Plaid Dashboard',
          url: 'https://dashboard.plaid.com/signup',
        },
      };
    }

    case 'teller':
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

    case 'browser_fallback': {
      const manualPath = buildManualImportPath(ctx.importsDir, slugDisplay);
      return {
        connectorType,
        title: 'Browser Statement Download Portal',
        postureBadge: 'Human-in-the-Loop · No API Key',
        summary:
          'For portals without a read-only API or MCP (e.g. 401k, pensions, TreasuryDirect, or legacy brokers). You sign in manually and export read-only statements.',
        steps: [
          [
            'Paste the portal’s sign-in or statements page into ',
            { strong: 'Optional Portal URL' },
            ' above, pick its Country / VPN Group, and click ',
            { strong: saveAction },
            ' — no OS Keyring credential is needed.',
          ],
          [
            'Connect the matching VPN (if required), click ',
            { strong: 'Portal' },
            ' on the institution’s row above, and complete login, MFA, and any CAPTCHA yourself in your browser.',
          ],
          [
            'Export read-only statements (',
            { strong: 'OFX / QFX' },
            ' preferred → ',
            { strong: 'CSV' },
            ' → ',
            { strong: 'PDF' },
            ') into ',
            { code: manualPath },
            ' (or drop them into a linked Google Drive statement folder above).',
          ],
          [
            'Ask your advisor in chat to ingest the downloaded statements (runs deduplicated ',
            { code: 'ingest_documents' },
            '; unrecognized PDFs queue in ',
            { code: 'needs_review' },
            ' for confirmation).',
          ],
        ],
        keyringShortcuts: [],
        reservedSlugWarning,
        safetyNote: {
          tone: 'warn',
          segments: [
            { strong: 'Privacy & security:' },
            ' Never type or paste bank/broker passwords, PINs, or MFA codes into chat or OS Keyring.',
          ],
        },
      };
    }

    case 'gdrive_folder':
      return {
        connectorType,
        title: 'Google Drive Statement Folder',
        postureBadge: 'GLOBAL · Read-Only Drive',
        summary:
          'Managed through the Linked Google Drive Statement Folders panel above (uses Antigravity’s gdrive plugin or optional standalone Drive OAuth).',
        steps: [
          [
            'Link your statement folders in the ',
            { strong: 'Linked Google Drive Statement Folders' },
            ' panel above and click ',
            { strong: 'Sync Drive Statements' },
            '.',
          ],
          [
            'For direct sync outside chat (standalone mode), store ',
            { code: 'token_json' },
            ' under shared slug ',
            { code: 'gdrive_oauth' },
            ' in OS Keyring.',
          ],
        ],
        keyringShortcuts: [
          {
            slugMode: 'shared_gdrive_oauth',
            field: 'token_json',
            label: 'gdrive_oauth · token_json',
            optional: true,
            status: ctx.gdriveStandaloneOauthConfigured ? 'set' : undefined,
          },
        ],
        reservedSlugWarning,
      };

    case 'sheets_bootstrap':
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

    case 'manual':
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

    case 'market_data':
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

    default:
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
}

const PROMPT_DISALLOWED_CHARS_RE =
  /[\u0000-\u001F\u007F-\u009F\u061C\u200B-\u200F\u2028-\u202E\u2066-\u2069\uFEFF]+/g;

function sanitizePromptValue(raw: string | null | undefined, fallback = ''): string {
  const cleaned = (raw ?? '').replace(PROMPT_DISALLOWED_CHARS_RE, ' ').replace(/\s+/g, ' ').trim();
  return cleaned || fallback;
}

function sanitizeHttpPortalUrl(raw: string | null | undefined): string {
  const cleaned = sanitizePromptValue(raw);
  if (!cleaned || !isSafeHttpUrl(cleaned)) return '';
  try {
    return new URL(cleaned).href;
  } catch {
    return '';
  }
}

export interface BrowserSyncPromptInput {
  id: string;
  name?: string | null;
  country_group?: string | null;
  portal_url?: string | null;
  require_vpn_match?: boolean;
}

/** Builds a strictly read-only chat prompt for `browser-statement-sync`. */
export function buildBrowserSyncPrompt(
  inst: BrowserSyncPromptInput,
  importsDir?: string | null,
): string {
  const slug = sanitizePromptValue(inst.id, 'institution');
  const name = sanitizePromptValue(inst.name, slug);
  const country = sanitizePromptValue(inst.country_group, 'US').toUpperCase();
  const portalUrl = sanitizeHttpPortalUrl(inst.portal_url);
  const importPath = buildManualImportPath(sanitizePromptValue(importsDir) || undefined, slug);
  const portalPart = portalUrl ? `, portal_url: ${portalUrl}` : '';
  const vpnPart = inst.require_vpn_match
    ? ` Verify my VPN matches ${country} before opening the portal.`
    : '';
  return (
    `/browser Run a strictly read-only guided browser statement sync for ${JSON.stringify(name)} ` +
    `(institution_id: ${slug}, country_group: ${country}${portalPart}) ` +
    `using the browser-statement-sync workflow.${vpnPart} ` +
    `Pause for my manual login, MFA, or CAPTCHA, save exported statements to ${importPath}, ` +
    `and ingest them with ingest_documents(source="browser_download").`
  );
}

/** Builds a strictly read-only chat prompt for syncing linked Google Drive folders. */
export function buildDriveSyncPrompt(): string {
  return 'Sync new financial statements from my linked Google Drive folders using `gdrive readonly` and ingest them into my local ledger.';
}
