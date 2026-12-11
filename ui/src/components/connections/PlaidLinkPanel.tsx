/**
 * Inline Plaid Hosted Link (Read-Only) panel on the Connections tab: Step 1 picks the environment
 * and, for an already-linked institution, Update Mode, then generates the Hosted Link; Step 2
 * completes it (or exchanges an optional manual public_token). State and handlers come from
 * `usePlaidLink`.
 */
import { ExternalLink, KeyRound, Link2, X } from 'lucide-react';
import type { PlaidLink } from './usePlaidLink';

interface PlaidLinkPanelProps {
  link: PlaidLink;
  canOpenLinks: boolean;
}

export function PlaidLinkPanel({ link, canOpenLinks }: PlaidLinkPanelProps) {
  const {
    activePlaidTargetInst,
    plaidEnv,
    plaidUpdateMode,
    plaidStarting,
    plaidCompleting,
    plaidLinkData,
    plaidManualToken,
    setPlaidManualToken,
    plaidFeedback,
    plaidPanelHeadingRef,
    closePlaidLink,
    changePlaidEnv,
    changePlaidUpdateMode,
    handleStartPlaidLink,
    handleCompletePlaidLink,
    handleOpenPlaidHostedLink,
  } = link;
  if (!activePlaidTargetInst) return null;
  const isPlaidUpdateMode = Boolean(
    plaidLinkData
      ? plaidLinkData.update_mode
      : plaidUpdateMode && activePlaidTargetInst.has_credentials,
  );
  const plaidInstLinkedEnv: 'production' | 'sandbox' =
    String(activePlaidTargetInst.config?.environment || '').trim().toLowerCase() === 'sandbox'
      ? 'sandbox'
      : 'production';
  return (
    <div
      role="region"
      aria-label="Plaid Hosted Link Authorization"
      className="fp-subpanel"
    >
      <div className="fp-card-header">
        <h4
          ref={plaidPanelHeadingRef}
          tabIndex={-1}
          className="fp-card-title"
          style={{ margin: 0 }}
        >
          Plaid Hosted Link (Read-Only): {activePlaidTargetInst.name} (<code>{activePlaidTargetInst.id}</code>)
        </h4>
        <button
          type="button"
          className="fp-btn"
          aria-label="Close Plaid Link panel"
          onClick={closePlaidLink}
        >
          <X size={12} aria-hidden="true" /> Close
        </button>
      </div>
      <p className="fp-kpi-sub" style={{ margin: 0 }}>
        Strictly read-only (balances, incremental transactions sync, and optional investment holdings — zero
        transfers or payments). Uses shared <code>plaid:client_id</code> + <code>plaid:secret</code> from OS
        Keyring (or per-institution overrides) and Plaid Hosted Link so bank OAuth redirects work natively without
        a local HTTPS server.
      </p>
      <div
        aria-busy={(plaidStarting || plaidCompleting) || undefined}
        style={{ display: 'flex', flexDirection: 'column', gap: 8 }}
      >
        <form className="fp-form-row" onSubmit={handleStartPlaidLink}>
          <select
            aria-label="Plaid Link Environment"
            className="fp-select"
            disabled={plaidStarting || plaidCompleting}
            value={plaidEnv}
            onChange={(e) => changePlaidEnv(e.target.value, plaidInstLinkedEnv)}
          >
            <option value="production">Environment: Production (Live &amp; Free Trial)</option>
            <option value="sandbox">Environment: Sandbox (Mock Data)</option>
          </select>
          {activePlaidTargetInst.has_credentials && (
            <label
              className="fp-kpi-sub"
              style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}
              title="Update Mode repairs ITEM_LOGIN_REQUIRED on the existing Plaid Item without using another slot of Plaid's 10-Item Trial cap."
            >
              <input
                type="checkbox"
                disabled={plaidStarting || plaidCompleting}
                checked={plaidUpdateMode}
                onChange={(e) => changePlaidUpdateMode(e.target.checked, plaidInstLinkedEnv)}
              />
              Repair Login (Update Mode — preserves Trial slot)
            </label>
          )}
          <button
            type="submit"
            className="fp-btn fp-btn--primary"
            disabled={plaidStarting || plaidCompleting}
          >
            <Link2 size={13} aria-hidden="true" />{' '}
            {plaidStarting
              ? 'Creating Link...'
              : plaidUpdateMode && activePlaidTargetInst.has_credentials
                ? '1. Generate Repair Link'
                : '1. Generate Plaid Link'}
          </button>
        </form>

        {plaidLinkData && (
          <>
            <div className="fp-form-row">
              {canOpenLinks && (
                <button
                  type="button"
                  className="fp-btn fp-btn--primary"
                  disabled={plaidStarting || plaidCompleting}
                  onClick={() => handleOpenPlaidHostedLink(plaidLinkData.hosted_link_url)}
                >
                  <ExternalLink size={13} aria-hidden="true" /> Open Plaid Link
                </button>
              )}
              <input
                type="text"
                readOnly
                aria-label="Plaid Hosted Link URL"
                className="fp-input"
                style={{ flex: 1, fontFamily: 'monospace' }}
                value={plaidLinkData.hosted_link_url}
              />
            </div>
            <p className="fp-kpi-sub" style={{ margin: 0 }}>
              Complete bank sign-in and OAuth approval in the opened Plaid window, then return here and click{' '}
              <strong>{plaidLinkData.update_mode ? '2. Complete Repair' : '2. Complete Link'}</strong> — no
              redirect URL copy-paste needed.
              {plaidLinkData.expiration ? ` (Link expires ${plaidLinkData.expiration}.)` : ''}
            </p>
          </>
        )}

        <form className="fp-form-row" onSubmit={handleCompletePlaidLink}>
          <input
            type="text"
            aria-label="Optional Manual Plaid Public Token"
            autoComplete="off"
            autoCapitalize="off"
            autoCorrect="off"
            spellCheck={false}
            disabled={plaidStarting || plaidCompleting || isPlaidUpdateMode}
            className="fp-input"
            style={{ flex: 1, fontFamily: 'monospace' }}
            placeholder={
              isPlaidUpdateMode
                ? 'Disabled in Update Mode — uncheck Repair Login above to link a new Item with a manual public_token'
                : `Optional: leave blank for Hosted Link (or paste manual public-${plaidEnv}-... token)`
            }
            value={plaidManualToken}
            onChange={(e) => setPlaidManualToken(e.target.value)}
          />
          <button
            type="submit"
            className="fp-btn fp-btn--primary"
            disabled={plaidStarting || plaidCompleting}
          >
            <KeyRound size={13} aria-hidden="true" />{' '}
            {plaidCompleting
              ? isPlaidUpdateMode
                ? 'Completing Repair...'
                : 'Completing Link...'
              : isPlaidUpdateMode
                ? '2. Complete Repair'
                : '2. Complete Link'}
          </button>
        </form>
      </div>

      <div role="status" aria-atomic="true">
        {plaidFeedback && plaidFeedback.kind !== 'error' && (
          <div className={`fp-alert ${plaidFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
            {plaidFeedback.text}
          </div>
        )}
      </div>
      {plaidFeedback && plaidFeedback.kind === 'error' && (
        <div role="alert" className="fp-alert fp-alert--danger">
          {plaidFeedback.text}
        </div>
      )}
    </div>
  );
}
