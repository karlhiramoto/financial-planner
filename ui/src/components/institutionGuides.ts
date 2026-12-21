import { isSafeHttpUrl } from '../types';
import { buildBrowserFallbackGuide } from './guides/browserFallback';
import { buildCustomGuide } from './guides/custom';
import { buildEnableBankingGuide } from './guides/enableBanking';
import { buildGdriveFolderGuide } from './guides/gdriveFolder';
import { buildIbkrFlexGuide, buildIbkrMcpGuide } from './guides/ibkr';
import { buildManualGuide } from './guides/manual';
import { buildMarketDataGuide } from './guides/marketData';
import { buildPlaidGuide } from './guides/plaid';
import { buildRobinhoodMcpGuide } from './guides/robinhood';
import { buildSchwabApiGuide, buildSchwabMcpGuide } from './guides/schwab';
import { buildSheetsBootstrapGuide } from './guides/sheetsBootstrap';
import { buildSimplefinGuide } from './guides/simplefin';
import { buildTellerGuide } from './guides/teller';
import { buildManualImportPath, type GuideBase } from './guides/shared';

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
  keyringUnavailableState?: 'locked' | 'unavailable' | false;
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

  const base: GuideBase = { connectorType, ctx, slugDisplay, country, saveAction, reservedSlugWarning, usCountryHint };

  switch (connectorType) {
    case 'ibkr_flex':
      return buildIbkrFlexGuide(base);
    case 'ibkr_mcp':
      return buildIbkrMcpGuide(base);
    case 'schwab_api':
      return buildSchwabApiGuide(base);
    case 'schwab_mcp':
      return buildSchwabMcpGuide(base);
    case 'robinhood_mcp':
      return buildRobinhoodMcpGuide(base);
    case 'enable_banking':
      return buildEnableBankingGuide(base);
    case 'simplefin':
      return buildSimplefinGuide(base);
    case 'plaid':
      return buildPlaidGuide(base);
    case 'teller':
      return buildTellerGuide(base);
    case 'browser_fallback':
      return buildBrowserFallbackGuide(base);
    case 'gdrive_folder':
      return buildGdriveFolderGuide(base);
    case 'sheets_bootstrap':
      return buildSheetsBootstrapGuide(base);
    case 'manual':
      return buildManualGuide(base);
    case 'market_data':
      return buildMarketDataGuide(base);
    default:
      return buildCustomGuide(base);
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
    `Run a strictly read-only guided browser statement sync for ${JSON.stringify(name)} ` +
    `(institution_id: ${slug}, country_group: ${country}${portalPart}) ` +
    `using the browser-statement-sync workflow (open the portal in an external browser window by default).${vpnPart} ` +
    `Pause for my manual login, MFA, or CAPTCHA, save exported statements to ${importPath}, ` +
    `and ingest them with ingest_documents(source="browser_download").`
  );
}

/** Builds a strictly read-only chat prompt for syncing linked Google Drive folders. */
export function buildDriveSyncPrompt(): string {
  return 'Sync new financial statements from my linked Google Drive folders using `gdrive readonly` and ingest them into my local ledger.';
}
