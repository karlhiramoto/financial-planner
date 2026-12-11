/**
 * Inline Robinhood Official MCP OAuth (Read-Only) panel on the Connections tab: the safety
 * checklist, Step 1 (register the client and generate the PKCE login link), and Step 2 (paste the
 * redirect URL to exchange tokens). State and handlers come from `useRobinhoodAuth`.
 */
import { ExternalLink, KeyRound, Link2, X } from 'lucide-react';
import type { RobinhoodAuth } from './useRobinhoodAuth';

interface RobinhoodAuthPanelProps {
  auth: RobinhoodAuth;
  canOpenLinks: boolean;
}

export function RobinhoodAuthPanel({ auth, canOpenLinks }: RobinhoodAuthPanelProps) {
  const {
    rhAuthTargetInst,
    rhRedirectUrl,
    setRhRedirectUrl,
    rhStartingAuth,
    rhCompletingAuth,
    rhAuthLinkData,
    rhCallbackInput,
    setRhCallbackInput,
    rhAuthFeedback,
    rhAuthPanelHeadingRef,
    closeRobinhoodAuth,
    handleStartRobinhoodAuth,
    handleCompleteRobinhoodAuth,
    handleOpenRobinhoodLogin,
  } = auth;
  if (!rhAuthTargetInst) return null;
  return (
    <div
      role="region"
      aria-label="Robinhood Official MCP OAuth Authorization"
      aria-busy={(rhStartingAuth || rhCompletingAuth) || undefined}
      className="fp-subpanel"
    >
      <div className="fp-card-header">
        <h4
          ref={rhAuthPanelHeadingRef}
          tabIndex={-1}
          className="fp-card-title"
          style={{ margin: 0 }}
        >
          Robinhood Official MCP OAuth (Read-Only): {rhAuthTargetInst.name} (<code>{rhAuthTargetInst.id}</code>)
        </h4>
        <button
          type="button"
          className="fp-btn"
          aria-label="Close Robinhood authorization panel"
          onClick={closeRobinhoodAuth}
        >
          <X size={12} aria-hidden="true" /> Close
        </button>
      </div>
      <p className="fp-guide-note fp-guide-note--warn" style={{ margin: 0 }}>
        <strong>Safety checklist:</strong> Financial Planner enforces a strict read-only tool allowlist (zero
        order/trade calls). If Robinhood prompts you to open a dedicated MCP / Agentic sub-account during login,
        keep it <strong>unfunded ($0)</strong> and toggle <strong>Trade approvals ON</strong> in the Robinhood app
        (MCP account → Agent Settings → Safety Controls).
      </p>
      <form className="fp-form-row" onSubmit={handleStartRobinhoodAuth}>
        <input
          type="text"
          aria-label="Robinhood OAuth Redirect URL"
          className="fp-input"
          style={{ flex: '1 1 240px', fontFamily: 'monospace' }}
          placeholder="http://localhost:8766/callback"
          value={rhRedirectUrl}
          onChange={(e) => setRhRedirectUrl(e.target.value)}
        />
        <button
          type="submit"
          className="fp-btn fp-btn--primary"
          disabled={rhStartingAuth}
        >
          <Link2 size={13} aria-hidden="true" />{' '}
          {rhStartingAuth ? 'Registering & Generating...' : '1. Generate Robinhood Login Link'}
        </button>
      </form>

      {rhAuthLinkData && (
        <>
          <div className="fp-form-row">
            {canOpenLinks && (
              <button
                type="button"
                className="fp-btn fp-btn--primary"
                onClick={() => handleOpenRobinhoodLogin(rhAuthLinkData.auth_url)}
              >
                <ExternalLink size={13} aria-hidden="true" /> Open Robinhood Login
              </button>
            )}
            <input
              type="text"
              readOnly
              aria-label="Robinhood Authorization URL"
              className="fp-input"
              style={{ flex: 1, fontFamily: 'monospace' }}
              value={rhAuthLinkData.auth_url}
            />
          </div>
          <p className="fp-kpi-sub" style={{ margin: 0 }}>
            After signing in and approving 2FA in the Robinhood mobile app, your browser will redirect to{' '}
            <code>{rhAuthLinkData.redirect_uri}?code=...&amp;state=...</code> (a &ldquo;site can&rsquo;t be
            reached&rdquo; page is normal). Copy the full URL from your browser&rsquo;s address bar and paste it
            below.
          </p>
        </>
      )}

      <form className="fp-form-row" onSubmit={handleCompleteRobinhoodAuth}>
        <input
          type="text"
          aria-label="Robinhood OAuth Callback URL"
          required
          autoComplete="off"
          className="fp-input"
          style={{ flex: 1 }}
          placeholder="2. Paste the full redirect URL (http://localhost:8766/callback?code=...&state=...)"
          value={rhCallbackInput}
          onChange={(e) => setRhCallbackInput(e.target.value)}
        />
        <button
          type="submit"
          className="fp-btn fp-btn--primary"
          disabled={rhCompletingAuth}
        >
          <KeyRound size={13} aria-hidden="true" />{' '}
          {rhCompletingAuth ? 'Exchanging Tokens...' : '2. Complete Authorization'}
        </button>
      </form>

      <div role="status" aria-atomic="true">
        {rhAuthFeedback && rhAuthFeedback.kind !== 'error' && (
          <div className={`fp-alert ${rhAuthFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
            {rhAuthFeedback.text}
          </div>
        )}
      </div>
      {rhAuthFeedback && rhAuthFeedback.kind === 'error' && (
        <div role="alert" className="fp-alert fp-alert--danger">
          {rhAuthFeedback.text}
        </div>
      )}
    </div>
  );
}
