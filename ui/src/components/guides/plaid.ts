/**
 * Linking guide for Plaid (`plaid` Hosted Link).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { GuideSegment, InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildPlaidGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, ctx, slugDisplay, country, saveAction, reservedSlugWarning, usCountryHint } = base;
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
          : ctx.keyringUnavailableState
            ? [
                'Your OS Keyring is currently ',
                { strong: ctx.keyringUnavailableState === 'locked' ? 'locked' : 'unavailable' },
                ' — saved shared Plaid credentials (',
                { code: 'plaid:client_id' },
                ' / ',
                { code: 'plaid:secret' },
                ' / optional ',
                { code: 'plaid:sandbox_secret' },
                ') cannot be verified right now. ',
                ctx.keyringUnavailableState === 'locked'
                  ? 'Unlock your system keyring and click Re-check Keyring before repeating Plaid setup.'
                  : 'Start or configure your OS keyring service and click Re-check Keyring before repeating Plaid setup.',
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
