/**
 * Inline Enable Banking AIS Consent (Read-Only) panel on the Connections tab: ASPSP country and
 * Load Banks, bank name, redirect URL and consent days for Step 1 (the bank login link), and the
 * pasted redirect URL for Step 2. State and handlers come from `useEnableBankingAuth`.
 */
import { useId } from 'react';
import { ExternalLink, KeyRound, Link2, X } from 'lucide-react';
import type { EnableBankingAuth } from './useEnableBankingAuth';

interface EnableBankingAuthPanelProps {
  auth: EnableBankingAuth;
  canOpenLinks: boolean;
  /** ConnectionsTab's shared link opener; a failure shows in the tab banner. */
  onOpenExternal: (url: string) => void | Promise<void>;
}

export function EnableBankingAuthPanel({ auth, canOpenLinks, onOpenExternal }: EnableBankingAuthPanelProps) {
  const ebAspspListId = useId();
  const {
    authTargetInst,
    authAspspName,
    setAuthAspspName,
    authAspspCountry,
    setAuthAspspCountry,
    authRedirectUrl,
    setAuthRedirectUrl,
    authValidDays,
    setAuthValidDays,
    authAvailableAspsps,
    setAuthAvailableAspsps,
    loadingAspsps,
    startingAuth,
    completingAuth,
    authLinkData,
    authCallbackInput,
    setAuthCallbackInput,
    authFeedback,
    authPanelHeadingRef,
    closeEnableBankingAuth,
    handleLoadAspsps,
    handleStartEnableBankingAuth,
    handleCompleteEnableBankingAuth,
  } = auth;
  if (!authTargetInst) return null;
  return (
    <div
      role="region"
      aria-label="Enable Banking AIS Authorization"
      aria-busy={(loadingAspsps || startingAuth || completingAuth) || undefined}
      className="fp-subpanel"
    >
      <div className="fp-card-header">
        <h4
          ref={authPanelHeadingRef}
          tabIndex={-1}
          className="fp-card-title"
          style={{ margin: 0 }}
        >
          Enable Banking AIS Consent (Read-Only): {authTargetInst.name} (<code>{authTargetInst.id}</code>)
        </h4>
        <button
          type="button"
          className="fp-btn"
          aria-label="Close authorization panel"
          onClick={closeEnableBankingAuth}
        >
          <X size={12} aria-hidden="true" /> Close
        </button>
      </div>
      <p className="fp-kpi-sub" style={{ margin: 0 }}>
        Strictly Account Information Services (balances + transactions only — zero payments). Uses{' '}
        <code>{authTargetInst.id}</code> credentials or falls back automatically to shared{' '}
        <code>enable_banking</code> OS Keyring credentials.
      </p>
      <form className="fp-form-row" onSubmit={handleStartEnableBankingAuth}>
        <input
          aria-label="ASPSP Country"
          required
          maxLength={2}
          className="fp-input"
          style={{ width: 70 }}
          placeholder="ES"
          value={authAspspCountry}
          onChange={(e) => {
            const nextCc = e.target.value.toUpperCase();
            setAuthAspspCountry(nextCc);
            setAuthAvailableAspsps([]);
          }}
        />
        <button
          type="button"
          className="fp-btn"
          disabled={loadingAspsps}
          onClick={handleLoadAspsps}
        >
          {loadingAspsps ? 'Loading...' : 'Load Banks'}
        </button>
        <input
          aria-label="ASPSP Bank Name"
          list={ebAspspListId}
          required
          className="fp-input"
          style={{ flex: '1 1 160px' }}
          placeholder="Bank name (e.g. Openbank, Kutxabank, Revolut, N26, ING)"
          value={authAspspName}
          onChange={(e) => setAuthAspspName(e.target.value)}
        />
        <datalist id={ebAspspListId}>
          {authAvailableAspsps.map((b) => (
            <option key={`${b.country}:${b.name}`} value={b.name} />
          ))}
        </datalist>
        <input
          aria-label="Allowed Redirect URL"
          className="fp-input"
          style={{ flex: '1 1 200px' }}
          placeholder="Allowed Redirect URL (https://...)"
          value={authRedirectUrl}
          onChange={(e) => setAuthRedirectUrl(e.target.value)}
        />
        <input
          type="number"
          aria-label="Consent Days"
          min={1}
          max={180}
          className="fp-input"
          style={{ width: 80 }}
          value={authValidDays}
          onChange={(e) => setAuthValidDays(e.target.value)}
        />
        <button
          type="submit"
          className="fp-btn fp-btn--primary"
          disabled={startingAuth}
        >
          <Link2 size={13} aria-hidden="true" />{' '}
          {startingAuth ? 'Generating...' : '1. Generate Bank Login Link'}
        </button>
      </form>

      {authLinkData && (
        <div className="fp-form-row">
          {canOpenLinks && (
            <button
              type="button"
              className="fp-btn fp-btn--primary"
              onClick={() => onOpenExternal(authLinkData.auth_url)}
            >
              <ExternalLink size={13} aria-hidden="true" /> Open Bank Login
            </button>
          )}
          <input
            type="text"
            readOnly
            aria-label="Bank Authorization URL"
            className="fp-input"
            style={{ flex: 1, fontFamily: 'monospace' }}
            value={authLinkData.auth_url}
          />
        </div>
      )}

      <form className="fp-form-row" onSubmit={handleCompleteEnableBankingAuth}>
        <input
          type="text"
          aria-label="Enable Banking Callback URL"
          required
          autoComplete="off"
          className="fp-input"
          style={{ flex: 1 }}
          placeholder="2. After approving at your bank, paste the full redirect URL (https://.../?code=...&state=...)"
          value={authCallbackInput}
          onChange={(e) => setAuthCallbackInput(e.target.value)}
        />
        <button
          type="submit"
          className="fp-btn fp-btn--primary"
          disabled={completingAuth}
        >
          <KeyRound size={13} aria-hidden="true" />{' '}
          {completingAuth ? 'Saving Session...' : '2. Complete Authorization'}
        </button>
      </form>

      <div role="status" aria-atomic="true">
        {authFeedback && authFeedback.kind !== 'error' && (
          <div className={`fp-alert ${authFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
            {authFeedback.text}
          </div>
        )}
      </div>
      {authFeedback && authFeedback.kind === 'error' && (
        <div role="alert" className="fp-alert fp-alert--danger">
          {authFeedback.text}
        </div>
      )}
    </div>
  );
}
