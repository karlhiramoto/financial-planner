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
  // Sandbox ready while the Production `secret` is not stored yet
  {
    has_client_id: true,
    has_secret: false,
    has_sandbox_secret: true,
    client_id_valid: true,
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

/** Captured from `institutionGuides.ts` before the split (main 73a568b), including the Sandbox-only Plaid case. */
const EXPECTED: Record<string, string> = {
  ibkr_flex: '897278c9110b5e57233a44134bbb1aa7741f1ace7ecad30a275edfb45189f424',
  ibkr_mcp: 'd4ce05ee3f6c37e2e069a81662adfbf3e39549c288cc0d0dbd59c8d1f5fb63e9',
  schwab_api: '049b2e5da7c5bc980e6623dd3a1d1a3f8dd068c9587e999a237fb71de3488e8b',
  schwab_mcp: 'a635796e5086d7d2f3a36d3116f8a549ec0d497cae8a5ad10271d39b430d7012',
  robinhood_mcp: '336bbee0ce0b8219c4e91304682323393891a80b3c170d239bfe0307d708991c',
  enable_banking: '6e1730abacf8837d2efad72542c0eb1a96855e78be01b418eed98c0b3818a142',
  simplefin: '8cbaf01d49abcc8daa1dec1de36a3c021b5fc79f10e13b2d6bb6c5ff77c95263',
  plaid: '2d64d4ca8aefee24039df27db980099a9ea3573d94679d293bff291d5490236e',
  teller: 'ca77276a06ff4b9a4b3ccfd1b94b160bba86b7926fb1fec0468f4aae7c7f5104',
  browser_fallback: 'ed49356d9d7d3c675eea70c05ae52b9706d7cae4df14bb3b43aa9bdbbd8618ae',
  gdrive_folder: '7bbb806d5c9fb61b780d2e933939863dcda7c901c8dc63366b2ac36eb87de328',
  sheets_bootstrap: 'b9b51284793dadaab3f2925e2fe472f3dd70f5baefc06579dbe5744f43924b32',
  manual: '26d845ed2b97d7e57fc752de5b2986cc273f9a70e9f77be3464f37af562332b1',
  market_data: '0c02dbc9ba737594a76879812619a87314f91e97fbb4d44cc62091bb23b539ee',
  synthetic_unknown: '8edac140d6d14945ada17080deb647d27630422ac91ae21ca0b9fe182345ac58',
  '(empty)': '82221bd261e1fd114bd1eadfc5f986add5259afce1f3108d645f5e3be4cf8808',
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
