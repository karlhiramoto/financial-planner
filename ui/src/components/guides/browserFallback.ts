/**
 * Linking guide for browser statement download portals (`browser_fallback`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import { buildManualImportPath, type GuideBase } from './shared';

export function buildBrowserFallbackGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, ctx, slugDisplay, saveAction, reservedSlugWarning } = base;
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
