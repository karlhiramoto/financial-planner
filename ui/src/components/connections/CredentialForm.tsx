/**
 * The Connections tab's "Store API Token in OS Keyring" form: institution slug, field name (a known
 * field or a custom one), and a masked secret input or, for `*_pem` fields, PEM text with a local
 * file picker, Undo and Clear. State and handlers come from `useCredentialForm`.
 */
import { useId } from 'react';
import { Eye, EyeOff, FileText, KeyRound, RotateCcw, Upload, X } from 'lucide-react';
import { formatBytes } from '../../lib/format';
import type { KeyringStatus } from '../../types';
import { CREDENTIAL_FIELD_OPTIONS, CUSTOM_FIELD_OPTION, type CredentialFormState } from './useCredentialForm';

interface CredentialFormProps {
  form: CredentialFormState;
  keyringStatus?: KeyringStatus | null;
  dataMode?: 'demo' | 'live';
}

export function CredentialForm({ form, keyringStatus, dataMode = 'live' }: CredentialFormProps) {
  const credValueInputId = useId();
  const credStatusId = useId();
  const credErrorId = useId();
  const {
    credInst,
    setCredInst,
    credFieldMode,
    customFieldDraft,
    setCustomFieldDraft,
    credValue,
    setCredValue,
    showCredSecret,
    setShowCredSecret,
    previousPemValue,
    pemFileMeta,
    readingPemFile,
    savingCredential,
    credFeedback,
    setCredFeedback,
    pemFileInputRef,
    credInstInputRef,
    credValueInputRef,
    credPemTextareaRef,
    isPemField,
    handleCredFieldSelectChange,
    commitCustomField,
    handlePemFileChange,
    handlePemTextChange,
    handleClearPem,
    handleUndoPemReplace,
    handleStoreCredential,
  } = form;
  return (
    <form className="fp-card" aria-label="Store Credential in OS Keyring" onSubmit={handleStoreCredential}>
      <h3 className="fp-card-title">Store API Token in OS Keyring (Bypasses LLM)</h3>
      <p className="fp-kpi-sub" style={{ margin: 0 }}>
        Tokens and PEM keys entered or selected here go straight from this UI to your local OS Keyring via an app-only tool. The AI model never sees them. Choose a <code>*_pem</code> field (e.g. <code>private_key_pem</code>) to paste PEM text or select a <code>.pem</code> file.
      </p>
      {dataMode !== 'demo' && keyringStatus && !keyringStatus.available && (
        <div
          role="status"
          data-testid="credential-form-keyring-warning"
          className="fp-alert fp-alert--warn"
        >
          OS Keyring ({keyringStatus.backend}) is currently{' '}
          {keyringStatus.state === 'locked'
            ? 'locked. Unlock it before clicking Save to Keyring.'
            : 'unavailable. Start or configure your OS keyring service before clicking Save to Keyring.'}
        </div>
      )}
      <div className="fp-form-row">
        <input
          ref={credInstInputRef}
          aria-label="Credential Institution Slug"
          required
          readOnly={savingCredential}
          className="fp-input"
          placeholder="Institution slug (e.g. openbank_es)"
          value={credInst}
          onChange={(e) => setCredInst(e.target.value)}
        />
        <select
          aria-label="Credential Field Name"
          className="fp-select"
          value={credFieldMode}
          onChange={(e) => handleCredFieldSelectChange(e.target.value)}
        >
          {CREDENTIAL_FIELD_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
          <option value={CUSTOM_FIELD_OPTION}>Custom field...</option>
        </select>
        {credFieldMode === CUSTOM_FIELD_OPTION && (
          <input
            aria-label="Custom Credential Field Name"
            required
            readOnly={savingCredential}
            className="fp-input"
            placeholder="Custom field name (end with _pem for PEM mode)"
            value={customFieldDraft}
            onChange={(e) => setCustomFieldDraft(e.target.value)}
            onBlur={commitCustomField}
            onKeyDown={(e) => {
              if (e.key === 'Enter') commitCustomField();
            }}
          />
        )}
      </div>
      {isPemField ? (
        <>
          <div className="fp-form-row">
            <label
              aria-busy={readingPemFile || undefined}
              className={`fp-btn fp-file-btn${readingPemFile || savingCredential ? ' fp-file-btn--disabled' : ''}`}
            >
              <input
                ref={pemFileInputRef}
                type="file"
                accept=".pem,.key,.crt,.txt"
                className="fp-sr-only"
                disabled={readingPemFile || savingCredential}
                onChange={handlePemFileChange}
              />
              <Upload size={13} aria-hidden="true" />{' '}
              {readingPemFile ? 'Reading PEM file...' : 'Select PEM File'}
            </label>
            {pemFileMeta ? (
              <span className="fp-badge fp-badge--ok">
                <FileText size={12} aria-hidden="true" /> {pemFileMeta.name} ({formatBytes(pemFileMeta.bytes)})
              </span>
            ) : (
              <span className="fp-kpi-sub">
                Choose a local <code>.pem</code>/<code>.key</code>/<code>.crt</code> file or paste PEM contents below.
              </span>
            )}
            {previousPemValue !== null && (
              <button
                type="button"
                className="fp-btn"
                aria-label="Undo PEM file replacement"
                aria-disabled={savingCredential || undefined}
                onClick={handleUndoPemReplace}
              >
                <RotateCcw size={12} aria-hidden="true" /> Undo
              </button>
            )}
            {(credValue || pemFileMeta) && (
              <button
                type="button"
                className="fp-btn"
                aria-label="Clear PEM value"
                aria-disabled={savingCredential || undefined}
                onClick={handleClearPem}
              >
                <X size={12} aria-hidden="true" /> Clear
              </button>
            )}
          </div>
          <div className="fp-form-row">
            <textarea
              ref={credPemTextareaRef}
              aria-label="Secret Value"
              aria-invalid={credFeedback?.kind === 'error' ? true : undefined}
              aria-describedby={
                credFeedback?.kind === 'error'
                  ? credErrorId
                  : credFeedback
                    ? credStatusId
                    : undefined
              }
              required
              readOnly={savingCredential}
              rows={4}
              autoComplete="off"
              autoCapitalize="off"
              autoCorrect="off"
              spellCheck={false}
              className="fp-input fp-input--mono"
              style={{ flex: 1 }}
              placeholder="Paste multi-line PEM block here, or click Select PEM File above (newlines preserved)"
              value={credValue}
              onChange={handlePemTextChange}
            />
            <button
              type="submit"
              className="fp-btn fp-btn--primary"
              aria-disabled={readingPemFile || savingCredential || undefined}
            >
              <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
            </button>
          </div>
        </>
      ) : (
        <div className="fp-form-row">
          <div className="fp-secret-input-wrap">
            <input
              ref={credValueInputRef}
              id={credValueInputId}
              type={showCredSecret ? 'text' : 'password'}
              aria-label="Secret Value"
              aria-invalid={credFeedback?.kind === 'error' ? true : undefined}
              aria-describedby={
                credFeedback?.kind === 'error'
                  ? credErrorId
                  : credFeedback
                    ? credStatusId
                    : undefined
              }
              required
              readOnly={savingCredential}
              autoComplete="new-password"
              autoCapitalize="off"
              autoCorrect="off"
              spellCheck={false}
              data-1p-ignore="true"
              data-lpignore="true"
              className="fp-input fp-input--mono"
              style={{ flex: 1, minWidth: 0 }}
              placeholder="Secret token / URL"
              value={credValue}
              onChange={(e) => {
                setCredValue(e.target.value);
                if (credFeedback) setCredFeedback(null);
              }}
            />
            <button
              type="button"
              className="fp-btn fp-btn--icon"
              aria-label="Show secret"
              aria-pressed={showCredSecret}
              aria-controls={credValueInputId}
              aria-disabled={savingCredential || undefined}
              title="Show secret"
              onClick={() => {
                if (savingCredential) return;
                setShowCredSecret((v) => !v);
              }}
            >
              {showCredSecret ? (
                <EyeOff size={14} aria-hidden="true" />
              ) : (
                <Eye size={14} aria-hidden="true" />
              )}
            </button>
          </div>
          <button
            type="submit"
            className="fp-btn fp-btn--primary"
            aria-disabled={savingCredential || undefined}
          >
            <KeyRound size={13} aria-hidden="true" /> {savingCredential ? 'Saving...' : 'Save to Keyring'}
          </button>
        </div>
      )}
      <div id={credStatusId} role="status" aria-atomic="true">
        {credFeedback && credFeedback.kind !== 'error' && (
          <div className={`fp-alert ${credFeedback.kind === 'warn' ? 'fp-alert--warn' : ''}`}>
            {credFeedback.text}
          </div>
        )}
      </div>
      {credFeedback && credFeedback.kind === 'error' && (
        <div id={credErrorId} role="alert" className="fp-alert fp-alert--danger">
          {credFeedback.text}
        </div>
      )}
    </form>
  );
}
