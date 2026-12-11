/**
 * Shared inputs and helpers for the per-connector linking guide builders in this folder.
 * `getInstitutionLinkingGuide` (`institutionGuides.ts`) derives the `GuideBase` values once and
 * dispatches on the connector type.
 */
import type { GuideSegment, LinkingGuideContext } from '../institutionGuides';

/** Values every builder may use, derived once from the connector type and context. */
export interface GuideBase {
  connectorType: string;
  ctx: LinkingGuideContext;
  /** Normalized slug, or `<your-slug>` when it is blank or a reserved shared slug for a new institution. */
  slugDisplay: string;
  /** Trimmed, uppercased country group (`GLOBAL` when blank). */
  country: string;
  /** `Save Changes` when editing, else `Save`. */
  saveAction: string;
  reservedSlugWarning: GuideSegment[] | undefined;
  /** Hint shown by US-only connectors when the country group is neither `US` nor `GLOBAL`. */
  usCountryHint: GuideSegment[] | undefined;
}

export function buildManualImportPath(importsDir: string | undefined, slugDisplay: string): string {
  const trimmed = (importsDir || '').trim().replace(/[\\/]+$/, '');
  if (!trimmed) {
    return `\${PLUGIN_DATA}/imports/manual/${slugDisplay}/`;
  }
  const sep = trimmed.includes('\\') && !trimmed.includes('/') ? '\\' : '/';
  return `${trimmed}${sep}manual${sep}${slugDisplay}${sep}`;
}

export function buildEuSyncActionSegments(country: string, countryGroupCodes?: string[]): GuideSegment[] {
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
