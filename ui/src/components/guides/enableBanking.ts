/**
 * Linking guide for Enable Banking (`enable_banking` PSD2 AIS).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { GuideSegment, InstitutionLinkingGuide } from '../institutionGuides';
import { buildEuSyncActionSegments, type GuideBase } from './shared';

export function buildEnableBankingGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, ctx, slugDisplay, country, saveAction, reservedSlugWarning } = base;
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
  } else if (ctx.keyringUnavailableState) {
    sharedSetupStep = [
      'Your OS Keyring is currently ',
      { strong: ctx.keyringUnavailableState === 'locked' ? 'locked' : 'unavailable' },
      ' — saved shared Enable Banking credentials (',
      { code: 'enable_banking:app_id' },
      ' / ',
      { code: 'enable_banking:private_key_pem' },
      ') cannot be verified right now. ',
      ctx.keyringUnavailableState === 'locked'
        ? 'Unlock your system keyring and click Re-check Keyring before repeating one-time app setup.'
        : 'Start or configure your OS keyring service and click Re-check Keyring before repeating one-time app setup.',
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
          ' or your bank’s 2-letter ISO country code (via ',
          { strong: 'Other' },
          ', e.g. ',
          { code: 'DE' },
          ', ',
          { code: 'FR' },
          ') for European PSD2 banks.',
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
            'Verify Country (',
            { code: 'ES' },
            ' or your bank’s 2-letter ISO code) and click ',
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
            { strong: 'Other' },
            ' (any 2-letter ISO country code), and click ',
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
