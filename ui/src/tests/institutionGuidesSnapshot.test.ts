/**
 * TEMPORARY differential snapshot for the `institutionGuides.ts` split (refactor phase 6.12).
 *
 * Renders `getInstitutionLinkingGuide` for every connector case (plus an unknown and an empty
 * type) across slugs (blank, spaced, reserved, normal), country groups, Add vs. Edit, EU country
 * code lists, shared Enable Banking / Plaid credential states, standalone Drive OAuth, and imports
 * directories, and compares a SHA-256 digest of each connector's outputs with digests captured
 * from the code before the split. Undefined fields are serialized as a marker so key presence and
 * key order both count. Delete this file once the split has merged.
 */
import { describe, expect, it } from 'vitest';
import { CONNECTOR_TYPE_OPTIONS, getInstitutionLinkingGuide } from '../components/institutionGuides';
import type { LinkingGuideContext } from '../components/institutionGuides';

const CONNECTORS = [
  'ibkr_flex',
  'ibkr_mcp',
  'schwab_api',
  'schwab_mcp',
  'robinhood_mcp',
  'enable_banking',
  'simplefin',
  'plaid',
  'teller',
  'browser_fallback',
  'gdrive_folder',
  'sheets_bootstrap',
  'manual',
  'market_data',
  'synthetic_unknown',
  '',
];
const SLUGS = ['', '  My Bank ', 'plaid', 'enable_banking', 'gdrive_oauth', 'chase_us'];
const COUNTRIES = ['', 'US', 'GLOBAL', ' es ', 'EU', 'DE', 'CA'];
const COUNTRY_CODE_LISTS: Array<string[] | undefined> = [
  undefined,
  [],
  ['US', 'GLOBAL'],
  [' es ', 'EU', 'DE', 'FR'],
  ['de', 'DE', 'fr'],
  ['EU'],
  [' ca ', 'US'],
];
const SHARED_EB: Array<LinkingGuideContext['sharedEnableBanking']> = [
  undefined,
  { has_private_key: false, has_app_id: false, ready: false },
  { has_private_key: true, has_app_id: false, ready: false },
  { has_private_key: false, has_app_id: true, ready: false },
  { has_private_key: true, has_app_id: true, ready: false },
  { has_private_key: true, has_app_id: true, ready: true },
];
const SHARED_PLAID: Array<LinkingGuideContext['sharedPlaid']> = [
  undefined,
  { has_client_id: false, has_secret: false, ready: false },
  { has_client_id: true, has_secret: true, ready: true },
  { has_client_id: true, has_secret: false, has_sandbox_secret: true, sandbox_secret_valid: false, ready: false },
  {
    has_client_id: true,
    has_secret: true,
    has_sandbox_secret: true,
    client_id_valid: true,
    secret_valid: false,
    sandbox_secret_valid: true,
    production_ready: false,
    sandbox_ready: true,
    ready: false,
  },
  {
    has_client_id: true,
    has_secret: true,
    has_sandbox_secret: true,
    client_id_valid: true,
    secret_valid: true,
    sandbox_secret_valid: true,
    production_ready: true,
    sandbox_ready: true,
    ready: true,
  },
  { has_client_id: true, has_secret: true, client_id_valid: false, secret_valid: true, ready: false },
  { has_client_id: false, has_secret: true, secret_valid: false, ready: false },
  { has_client_id: true, has_secret: false, client_id_valid: false, ready: false },
  { has_client_id: false, has_secret: true, ready: false },
  { has_client_id: true, has_secret: true, production_ready: true, ready: false },
  { has_client_id: true, has_secret: true, production_ready: false, ready: true },
];
const IMPORTS_DIRS = [undefined, '', '/data/imports/', 'C:\\data\\imports\\', 'C:\\mixed/imports'];

function contexts(): LinkingGuideContext[] {
  const out: LinkingGuideContext[] = [];
  for (const slug of SLUGS) {
    for (const countryGroup of COUNTRIES) {
      for (const isEditing of [false, true]) {
        out.push({ slug, countryGroup, isEditing });
      }
    }
  }
  for (const countryGroupCodes of COUNTRY_CODE_LISTS) {
    for (const countryGroup of COUNTRIES) {
      out.push({ slug: 'chase_us', countryGroup, isEditing: false, countryGroupCodes });
    }
  }
  for (const isEditing of [false, true]) {
    for (const slug of ['', 'openbank_es', 'enable_banking', 'plaid']) {
      for (const countryGroup of ['ES', 'GLOBAL', 'US', 'CA']) {
        for (const sharedEnableBanking of SHARED_EB) {
          out.push({ slug, countryGroup, isEditing, sharedEnableBanking, countryGroupCodes: ['ES', 'EU'] });
        }
        for (const sharedPlaid of SHARED_PLAID) {
          out.push({ slug, countryGroup, isEditing, sharedPlaid });
          out.push({ slug, countryGroup, isEditing, sharedPlaid, countryGroupCodes: ['US', 'CA'] });
        }
      }
    }
  }
  for (const gdriveStandaloneOauthConfigured of [undefined, false, true]) {
    for (const isEditing of [false, true]) {
      out.push({ slug: 'my_statements', countryGroup: 'GLOBAL', isEditing, gdriveStandaloneOauthConfigured });
    }
  }
  for (const importsDir of IMPORTS_DIRS) {
    for (const slug of SLUGS) {
      out.push({ slug, countryGroup: 'US', isEditing: false, importsDir });
    }
  }
  return out;
}

function serialize(value: unknown): string {
  return JSON.stringify(value, (_key, v: unknown) => (v === undefined ? '__undefined__' : v));
}

async function sha256(text: string): Promise<string> {
  const bytes = Uint8Array.from(new TextEncoder().encode(text));
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

/** Captured from `institutionGuides.ts` before the split (main 73a568b). */
const EXPECTED: Record<string, string> = {
  ibkr_flex: '8b1a58a9e645a5d2bfbe1d62577567fc4dd23571dd5489fdf38116572e13382c',
  ibkr_mcp: '0def6bd015448237d1e3245fe6f5faf515619885675b08020722aae4cbf889ad',
  schwab_api: '50025089e619f2b7a4c75bac5a7969d8b2a5dca76711e6485cf455788beb382b',
  schwab_mcp: '2bed39a761d632180b12da57578cc2ba97abb7e5bb86492f571935bfedf0100e',
  robinhood_mcp: '7c7b8edd9773f46a728ce4d557a340d93f810d9788de162b96084f6ba9c08ae2',
  enable_banking: '430bee6028f54a4d6836c66e04d740cdcabaa4bbeb6f5ccfd9b24897583b6913',
  simplefin: 'c6065931b5df614e84f95fabcafed30d6600729bad8c3e312331e94de0b9136c',
  plaid: 'a9d0f7e16b2b8d375451bad0654146e608b0cd7b3436f450979711aa4c193957',
  teller: '9f077cf4f80b2ce6814f6594c8c53c04cb3f6404eef5d2229e6e71f7cac9b489',
  browser_fallback: 'f7780eb0f689919adc4f8fe240268d342f306ce09a03ea418e038b08ea729934',
  gdrive_folder: '8bc5cc266c09110a2d8a0eb3299d510e289a94608633efb9ee5338bb31c767e8',
  sheets_bootstrap: '3b62189506f0f96e3514e5a629a9dd2a2827c029724c1a5b61ac8b6181da5412',
  manual: '24b5264e49e89e1e57ffc14832fdee987e7fc646753a3849883958fdda6469bc',
  market_data: '2475b286ad8f4ea5a25ee0a874718246e68abc8d96970aea327ea03f59f96e72',
  synthetic_unknown: '22b4a6c54a91848300ce962adb7ae68e7de6102c879e80b89335a8316b3e7e9e',
  '(empty)': '67038915b62fc675e7452ae0adbffaffb67bbef59d79c6c56f99bdb4ac4f6cd3',
};

describe('institutionGuides differential snapshot (temporary, phase 6.12)', () => {
  it('covers every connector type option', () => {
    for (const opt of CONNECTOR_TYPE_OPTIONS) {
      expect(CONNECTORS).toContain(opt.value);
    }
  });

  it('renders byte-identical guides for every connector across the context matrix', async () => {
    const ctxs = contexts();
    const actual: Record<string, string> = {};
    for (const connector of CONNECTORS) {
      const outputs = ctxs.map((ctx) => getInstitutionLinkingGuide(connector, ctx));
      actual[connector || '(empty)'] = await sha256(serialize(outputs));
    }
    expect(actual).toEqual(EXPECTED);
  });
});
