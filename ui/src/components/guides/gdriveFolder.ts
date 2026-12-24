/**
 * Linking guide for linked Google Drive statement folders (`gdrive_folder`).
 * Moved verbatim from `getInstitutionLinkingGuide` in `institutionGuides.ts`, which dispatches here.
 */
import type { InstitutionLinkingGuide } from '../institutionGuides';
import type { GuideBase } from './shared';

export function buildGdriveFolderGuide(base: GuideBase): InstitutionLinkingGuide {
  const { connectorType, ctx, reservedSlugWarning } = base;
  return {
    connectorType,
    title: 'Google Drive Statement Folder',
    postureBadge: 'GLOBAL · Read-Only Drive',
    summary:
      'Managed through the Linked Google Drive Statement Folders panel above (uses your agent app’s Google Drive access or optional standalone Drive OAuth).',
    steps: [
      [
        'Link your statement folders in the ',
        { strong: 'Linked Google Drive Statement Folders' },
        ' panel above and click ',
        { strong: 'Sync Drive Statements' },
        '.',
      ],
      !ctx.gdriveStandaloneOauthConfigured && ctx.keyringUnavailableState
        ? [
            'Optional standalone Drive OAuth (',
            { code: 'gdrive_oauth:token_json' },
            ') cannot be verified while your OS Keyring is ',
            { strong: ctx.keyringUnavailableState === 'locked' ? 'locked' : 'unavailable' },
            '; your agent app’s ',
            { code: 'gdrive' },
            ' plugin sync above remains available without OS Keyring access.',
          ]
        : [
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
}
