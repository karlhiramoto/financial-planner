/**
 * The Connections tab's Add / Edit Institution form with its live "Next Steps to Link" guide
 * (`getInstitutionLinkingGuide`), extracted from ConnectionsTab. State and handlers come from
 * `useInstitutionForm` (with secret-input masking and Show/Hide toggle on the Enable Banking
 * `session_id` credential field); the guide's Pre-fill buttons call the credential form's
 * `handlePreFillKeyring` and stay `aria-disabled` while a credential save runs.
 */
import React, { useId } from 'react';
import { CheckCircle2, ExternalLink, Eye, EyeOff, Info, KeyRound, Plus, X } from 'lucide-react';
import { getIsoCountryName, isValidIsoCountryCode } from '../../lib/isoCountries';
import type { ConnectionsPayload } from '../../types';
import {
  CONNECTOR_TYPE_OPTIONS,
  type GuideSegment,
  type KeyringShortcut,
  getInstitutionLinkingGuide,
  resolveKeyringShortcutSlug,
} from '../institutionGuides';
import {
  OTHER_COUNTRY_OPTION,
  getPresetCountryOptions,
  type InstitutionFormState,
} from './useInstitutionForm';

function renderGuideSegments(segments: ReadonlyArray<GuideSegment>): React.ReactNode {
  return segments.map((seg, idx) => {
    if (typeof seg === 'string') return <React.Fragment key={idx}>{seg}</React.Fragment>;
    if ('code' in seg) return <code key={idx}>{seg.code}</code>;
    return <strong key={idx}>{seg.strong}</strong>;
  });
}

interface InstitutionFormProps {
  form: InstitutionFormState;
  connections: ConnectionsPayload;
  canOpenLinks: boolean;
  /** A Live <-> Demo mode switch is in flight: lock submits and the session-ID reveal toggle. */
  modeSwitching?: boolean;
  /** The credential form's save is in flight: the guide's Pre-fill buttons are `aria-disabled`. */
  savingCredential: boolean;
  keyringUnavailableState?: 'locked' | 'unavailable' | false;
  handlePreFillKeyring: (shortcut: KeyringShortcut) => void;
}

export function InstitutionForm({
  form,
  connections,
  canOpenLinks,
  modeSwitching = false,
  savingCredential,
  keyringUnavailableState = false,
  handlePreFillKeyring,
}: InstitutionFormProps) {
  const linkingGuideHeadingId = useId();
  const enableSessionInputId = useId();
  const {
    editingInstId,
    savingInst,
    instId,
    setInstId,
    instName,
    setInstName,
    instConnector,
    handleConnectorChange,
    instCountry,
    instCountrySelect,
    instCustomCountry,
    instInitialCountry,
    countryError,
    handleCountryChange,
    handleCustomCountryChange,
    instVpn,
    setInstVpn,
    instPortal,
    setInstPortal,
    instExtraConfig,
    setInstExtraConfig,
    instEnableAppId,
    setInstEnableAppId,
    instEnableSessionId,
    setInstEnableSessionId,
    showEnableSessionId,
    setShowEnableSessionId,
    instEnableAspspName,
    setInstEnableAspspName,
    instEnableAspspCountry,
    setInstEnableAspspCountry,
    instEnableRedirectUrl,
    setInstEnableRedirectUrl,
    instEnableLookbackDays,
    setInstEnableLookbackDays,
    initialEnableLookbackDays,
    instPlaidEnv,
    setInstPlaidEnv,
    guideLinkError,
    instNameInputRef,
    resetInstitutionForm,
    handleAddInstitution,
    handleOpenGuideLink,
  } = form;

  const presetCountryOptions = getPresetCountryOptions(connections.country_groups);
  const showLegacyCountryOption =
    editingInstId !== null &&
    Boolean(instInitialCountry) &&
    !presetCountryOptions.includes(instInitialCountry) &&
    !isValidIsoCountryCode(instInitialCountry);
  const customCountryName =
    instCountrySelect === OTHER_COUNTRY_OPTION ? getIsoCountryName(instCustomCountry) : null;

  const linkingGuide = getInstitutionLinkingGuide(instConnector, {
    slug: instId,
    countryGroup: instCountry || 'GLOBAL',
    countryGroupCodes: Object.keys(connections.country_groups).filter(
      (c) => c.trim().toUpperCase() !== 'EU',
    ),
    isEditing: editingInstId !== null,
    sharedEnableBanking: connections.shared_enable_banking,
    sharedPlaid: connections.shared_plaid,
    gdriveStandaloneOauthConfigured: connections.gdrive_standalone_oauth_configured,
    keyringUnavailableState,
    importsDir: connections.imports_dir,
  });

  return (
    <form
      className="fp-card"
      aria-label={editingInstId ? 'Edit Institution' : 'Add Institution'}
      onSubmit={handleAddInstitution}
    >
      <div className="fp-card-header">
        <h3 className="fp-card-title">
          {editingInstId ? `Edit Institution (${editingInstId})` : 'Add Institution'}
        </h3>
        {editingInstId && (
          <button type="button" className="fp-btn" onClick={resetInstitutionForm}>
            <X size={12} aria-hidden="true" /> Cancel Edit
          </button>
        )}
      </div>
      <div className="fp-form-row">
        <input
          aria-label="Institution Slug"
          required
          readOnly={editingInstId !== null}
          className="fp-input"
          placeholder="Slug (e.g. openbank_es)"
          value={instId}
          onChange={(e) => setInstId(e.target.value)}
        />
        <input
          ref={instNameInputRef}
          aria-label="Institution Display Name"
          required
          className="fp-input"
          style={{ flex: 1 }}
          placeholder="Display Name (e.g. Openbank Spain)"
          value={instName}
          onChange={(e) => setInstName(e.target.value)}
        />
      </div>
      <div className="fp-form-row">
        <select
          aria-label="Connector Type"
          disabled={editingInstId !== null}
          className="fp-select"
          value={instConnector}
          onChange={(e) => handleConnectorChange(e.target.value)}
        >
          {CONNECTOR_TYPE_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
          {!CONNECTOR_TYPE_OPTIONS.some((opt) => opt.value === instConnector) && (
            <option value={instConnector}>
              {instConnector === 'teller'
                ? 'Teller.io (Discontinued — API Shut Down July 2026)'
                : instConnector}
            </option>
          )}
        </select>
        <select
          aria-label="Country / VPN Group"
          className="fp-select"
          value={instCountrySelect}
          onChange={(e) => handleCountryChange(e.target.value)}
        >
          {presetCountryOptions.map((code) => (
            <option key={code} value={code}>
              Country: {code}
            </option>
          ))}
          {showLegacyCountryOption && (
            <option value={instInitialCountry}>Country: {instInitialCountry} (Legacy)</option>
          )}
          <option value={OTHER_COUNTRY_OPTION}>Other (2-letter ISO code)…</option>
        </select>
        {instCountrySelect === OTHER_COUNTRY_OPTION && (
          <>
            <input
              aria-label="Other ISO Country Code"
              aria-invalid={countryError ? true : undefined}
              required
              maxLength={2}
              autoComplete="off"
              autoCapitalize="characters"
              spellCheck={false}
              className="fp-input"
              style={{ width: 145 }}
              placeholder="ISO code (e.g. DE)"
              value={instCustomCountry}
              onChange={(e) => handleCustomCountryChange(e.target.value)}
            />
            {customCountryName && (
              <span className="fp-kpi-sub" style={{ alignSelf: 'center' }}>
                {customCountryName}
              </span>
            )}
          </>
        )}
      </div>
      {countryError && (
        <div role="alert" className="fp-alert fp-alert--danger" style={{ marginTop: 4 }}>
          {countryError}
        </div>
      )}
      {(instConnector === 'ibkr_flex' || instConnector.endsWith('_mcp')) && (
        <div className="fp-form-row">
          <input
            aria-label={instConnector === 'ibkr_flex' ? 'IBKR Flex Query ID' : 'Optional Custom MCP Endpoint URL'}
            className="fp-input"
            style={{ flex: 1 }}
            placeholder={
              instConnector === 'ibkr_flex'
                ? 'IBKR Flex Query ID (e.g. 123456)'
                : 'Optional Remote MCP URL (required for schwab_mcp pilot)'
            }
            value={instExtraConfig}
            onChange={(e) => setInstExtraConfig(e.target.value)}
          />
        </div>
      )}
      {instConnector === 'enable_banking' && (
        <>
          <div className="fp-form-row">
            <input
              aria-label="Enable Banking Bank Name"
              className="fp-input"
              style={{ flex: '1 1 150px' }}
              placeholder="Optional Bank / ASPSP Name (e.g. Openbank)"
              value={instEnableAspspName}
              onChange={(e) => setInstEnableAspspName(e.target.value)}
            />
            <input
              aria-label="Enable Banking Bank Country"
              maxLength={2}
              className="fp-input"
              style={{ width: 88 }}
              placeholder="Country (ES)"
              value={instEnableAspspCountry}
              onChange={(e) => setInstEnableAspspCountry(e.target.value.toUpperCase())}
            />
            <input
              aria-label="Enable Banking Redirect URL"
              className="fp-input"
              style={{ flex: '1 1 180px' }}
              placeholder="Optional Redirect URL (https://...)"
              value={instEnableRedirectUrl}
              onChange={(e) => setInstEnableRedirectUrl(e.target.value)}
            />
            <select
              aria-label="Transaction History Lookback"
              className="fp-select"
              value={instEnableLookbackDays}
              onChange={(e) => setInstEnableLookbackDays(e.target.value)}
            >
              <option value="">History: Default (90 days)</option>
              <option value="180">History: 6 months (180 days)</option>
              <option value="365">History: 1 year (365 days)</option>
              <option value="730">History: 2 years (730 days)</option>
              {Array.from(new Set([initialEnableLookbackDays, instEnableLookbackDays]))
                .filter((v) => v && !['180', '365', '730'].includes(v))
                .map((v) => (
                  <option key={v} value={v}>
                    History: {v} days
                  </option>
                ))}
            </select>
          </div>
          <div className="fp-form-row">
            <input
              aria-label="Enable Banking Application ID"
              className="fp-input"
              style={{ flex: 1 }}
              placeholder="Optional App ID (leave blank to use shared enable_banking:app_id)"
              value={instEnableAppId}
              onChange={(e) => setInstEnableAppId(e.target.value)}
            />
            <div className="fp-secret-input-wrap">
              <input
                id={enableSessionInputId}
                type={showEnableSessionId ? 'text' : 'password'}
                aria-label="Enable Banking Session ID"
                readOnly={savingInst || modeSwitching}
                autoComplete="new-password"
                autoCapitalize="off"
                autoCorrect="off"
                spellCheck={false}
                data-1p-ignore="true"
                data-lpignore="true"
                className="fp-input fp-input--mono"
                style={{ flex: 1, minWidth: 0 }}
                placeholder="Optional Session ID (or click Authorize SCA after saving)"
                value={instEnableSessionId}
                onChange={(e) => setInstEnableSessionId(e.target.value)}
              />
              <button
                type="button"
                className="fp-btn fp-btn--icon"
                aria-label="Show session ID"
                aria-pressed={showEnableSessionId}
                aria-controls={enableSessionInputId}
                aria-disabled={savingInst || modeSwitching || undefined}
                title="Show session ID"
                onClick={() => {
                  if (savingInst || modeSwitching) return;
                  setShowEnableSessionId((v) => !v);
                }}
              >
                {showEnableSessionId ? (
                  <EyeOff size={14} aria-hidden="true" />
                ) : (
                  <Eye size={14} aria-hidden="true" />
                )}
              </button>
            </div>
          </div>
        </>
      )}
      {instConnector === 'plaid' && (
        <div className="fp-form-row">
          <select
            aria-label="Plaid Environment"
            className="fp-select"
            style={{ flex: 1 }}
            value={instPlaidEnv}
            onChange={(e) => setInstPlaidEnv(e.target.value === 'sandbox' ? 'sandbox' : 'production')}
          >
            <option value="production">Plaid Environment: Production (Live &amp; Free Trial Plan)</option>
            <option value="sandbox">Plaid Environment: Sandbox (Mock Test Data)</option>
          </select>
        </div>
      )}
      <div className="fp-form-row">
        <input
          aria-label="Optional Portal URL"
          className="fp-input"
          style={{ flex: 1 }}
          placeholder="Optional Portal URL (https://...)"
          value={instPortal}
          onChange={(e) => setInstPortal(e.target.value)}
        />
        <label className="fp-kpi-sub" style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          <input
            type="checkbox"
            checked={instVpn}
            disabled={instCountry === 'GLOBAL'}
            onChange={(e) => setInstVpn(e.target.checked)}
          />
          Require VPN match
        </label>
        <button type="submit" className="fp-btn fp-btn--primary" disabled={savingInst || modeSwitching}>
          <Plus size={13} aria-hidden="true" />{' '}
          {savingInst ? 'Saving...' : editingInstId ? 'Save Changes' : 'Save'}
        </button>
      </div>
      <section
        aria-labelledby={linkingGuideHeadingId}
        className="fp-subpanel fp-linking-guide"
      >
        <div className="fp-card-header fp-guide-header">
          <h4 id={linkingGuideHeadingId} className="fp-guide-heading">
            <Info size={13} aria-hidden="true" /> Next Steps to Link: {linkingGuide.title}
          </h4>
          <span className="fp-badge fp-badge--readonly">{linkingGuide.postureBadge}</span>
        </div>
        <p className="fp-kpi-sub" style={{ margin: 0 }}>
          {linkingGuide.summary}
        </p>
        {linkingGuide.reservedSlugWarning && (
          <p className="fp-guide-note fp-guide-note--warn">
            {renderGuideSegments(linkingGuide.reservedSlugWarning)}
          </p>
        )}
        {linkingGuide.countryHint && (
          <p className="fp-guide-note">
            {renderGuideSegments(linkingGuide.countryHint)}
          </p>
        )}
        <ol className="fp-guide-steps">
          {linkingGuide.steps.map((step, idx) => (
            <li key={idx}>{renderGuideSegments(step)}</li>
          ))}
        </ol>
        {linkingGuide.safetyNote && (
          <p
            className={`fp-guide-note ${
              linkingGuide.safetyNote.tone === 'warn' ? 'fp-guide-note--warn' : ''
            }`}
          >
            {renderGuideSegments(linkingGuide.safetyNote.segments)}
          </p>
        )}
        {(linkingGuide.keyringShortcuts.length > 0 ||
          (linkingGuide.setupLink && canOpenLinks)) && (
          <div className="fp-form-row fp-guide-actions">
            {linkingGuide.keyringShortcuts.map((sc) => {
              const targetSlug = resolveKeyringShortcutSlug(sc, instId, editingInstId !== null);
              const ariaTarget = targetSlug
                ? `${targetSlug} field ${sc.field}`
                : `field ${sc.field}`;
              const ariaStatus =
                sc.status === 'set'
                  ? ' (already set)'
                  : sc.status === 'stored'
                    ? ' (stored)'
                    : sc.optional
                      ? ' (optional)'
                      : '';
              const visibleStatus =
                sc.status === 'set'
                  ? ' (set)'
                  : sc.status === 'stored'
                    ? ' (stored)'
                    : sc.optional
                      ? ' (optional)'
                      : '';
              return (
                <button
                  key={`${sc.slugMode}:${sc.field}`}
                  type="button"
                  className="fp-btn"
                  aria-disabled={savingCredential || undefined}
                  aria-label={`Pre-fill OS Keyring for ${ariaTarget}${ariaStatus}`}
                  onClick={() => handlePreFillKeyring(sc)}
                >
                  {sc.status === 'set' ? (
                    <CheckCircle2 size={12} aria-hidden="true" />
                  ) : (
                    <KeyRound size={12} aria-hidden="true" />
                  )}{' '}
                  Pre-fill: {sc.label}
                  {visibleStatus}
                </button>
              );
            })}
            {linkingGuide.setupLink && canOpenLinks && (
              <button
                type="button"
                className="fp-btn"
                onClick={() => handleOpenGuideLink(linkingGuide.setupLink!.url)}
              >
                <ExternalLink size={12} aria-hidden="true" /> {linkingGuide.setupLink.label}
              </button>
            )}
          </div>
        )}
        {guideLinkError && linkingGuide.setupLink && canOpenLinks && (
          <div role="alert" className="fp-alert fp-alert--danger">
            {guideLinkError}
          </div>
        )}
      </section>
    </form>
  );
}
