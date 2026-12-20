import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { RotateCcw } from 'lucide-react';
import {
  ACCOUNT_TYPE_OPTIONS,
  AccountDetailItem,
  AccountType,
  AccountUpdateRequest,
  CurrencyCode,
  TAX_BUCKET_OPTIONS,
  TaxBucket,
} from '../../types';
import { CONTROL_CHAR_RE, errMsg } from '../../lib/format';
import { useMountedRef } from '../../hooks/useAsyncLifecycle';
import { DEFAULT_BUCKET_BY_TYPE, isKnownAccountType, isKnownTaxBucket } from './accountsUtils';

export interface InlineEditFormProps {
  account: AccountDetailItem;
  availableInstitutions: Array<{ id: string; name: string }>;
  currency: CurrencyCode;
  canEdit: boolean;
  isSaving: boolean;
  onSave: (req: AccountUpdateRequest) => Promise<void>;
  onCancel: () => void;
}

export const InlineAccountEditForm: React.FC<InlineEditFormProps> = ({
  account,
  availableInstitutions,
  currency,
  canEdit,
  isSaving,
  onSave,
  onCancel,
}) => {
  const formIdPrefix = useId();
  const [displayName, setDisplayName] = useState<string>(account.display_name ?? '');
  const [accountType, setAccountType] = useState<AccountType>(
    isKnownAccountType(account.account_type) ? account.account_type : 'other',
  );
  const [taxBucket, setTaxBucket] = useState<TaxBucket>(
    isKnownTaxBucket(account.tax_bucket)
      ? account.tax_bucket
      : (DEFAULT_BUCKET_BY_TYPE[account.account_type] ?? 'taxable'),
  );
  const [institutionId, setInstitutionId] = useState<string>(account.institution_id);
  const [includeInNetWorth, setIncludeInNetWorth] = useState<boolean>(account.include_in_net_worth);
  const [localSaving, setLocalSaving] = useState<boolean>(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const savingRef = useRef<boolean>(false);
  const mountedRef = useMountedRef();
  const nicknameInputRef = useRef<HTMLInputElement | null>(null);

  const saving = isSaving || localSaving;

  useEffect(() => {
    nicknameInputRef.current?.focus();
  }, []);

  const instOptions = useMemo(() => {
    const seen = new Set<string>();
    const list: Array<{ id: string; name: string }> = [];
    for (const item of availableInstitutions) {
      if (item.id && !seen.has(item.id)) {
        seen.add(item.id);
        list.push(item);
      }
    }
    if (account.institution_id && !seen.has(account.institution_id)) {
      list.unshift({ id: account.institution_id, name: account.institution_name || account.institution_id });
    }
    return list;
  }, [availableInstitutions, account.institution_id, account.institution_name]);

  const handleTypeChange = (nextType: AccountType) => {
    setAccountType(nextType);
    const defaultBucket = DEFAULT_BUCKET_BY_TYPE[nextType];
    if (defaultBucket) {
      setTaxBucket(defaultBucket);
    }
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canEdit || savingRef.current || isSaving) return;
    setErrorMsg(null);

    const trimmedName = displayName.trim();
    if (trimmedName.length > 80) {
      setErrorMsg('Custom nickname must be 80 characters or fewer.');
      return;
    }
    if (CONTROL_CHAR_RE.test(trimmedName)) {
      setErrorMsg('Custom nickname cannot contain control characters.');
      return;
    }

    const req: AccountUpdateRequest = {
      account_id: account.id,
      currency,
    };
    const origDisplay = (account.display_name ?? '').trim();
    let hasChange = false;

    if (trimmedName !== origDisplay) {
      req.display_name = trimmedName;
      hasChange = true;
    }
    const typeChanged = accountType !== account.account_type;
    const bucketChanged = taxBucket !== account.tax_bucket;
    if (typeChanged) {
      req.account_type = accountType;
      hasChange = true;
    }
    if (typeChanged || bucketChanged) {
      req.tax_bucket = taxBucket;
      hasChange = true;
    }
    if (institutionId !== account.institution_id) {
      req.institution_id = institutionId;
      hasChange = true;
    }
    if (includeInNetWorth !== account.include_in_net_worth) {
      req.include_in_net_worth = includeInNetWorth;
      hasChange = true;
    }

    if (!hasChange) {
      onCancel();
      return;
    }

    savingRef.current = true;
    setLocalSaving(true);
    try {
      await onSave(req);
    } catch (err) {
      if (mountedRef.current) {
        setErrorMsg(errMsg(err));
      }
    } finally {
      savingRef.current = false;
      if (mountedRef.current) {
        setLocalSaving(false);
      }
    }
  };

  const handleResetOverrides = async () => {
    if (!canEdit || savingRef.current || isSaving) return;
    setErrorMsg(null);
    savingRef.current = true;
    setLocalSaving(true);
    try {
      await onSave({
        account_id: account.id,
        reset_overrides: true,
        currency,
      });
    } catch (err) {
      if (mountedRef.current) {
        setErrorMsg(errMsg(err));
      }
    } finally {
      savingRef.current = false;
      if (mountedRef.current) {
        setLocalSaving(false);
      }
    }
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      if (savingRef.current || saving) return;
      onCancel();
    }
  };

  const nameId = `${formIdPrefix}-name`;
  const typeId = `${formIdPrefix}-type`;
  const bucketId = `${formIdPrefix}-bucket`;
  const instId = `${formIdPrefix}-inst`;
  const nwId = `${formIdPrefix}-nw`;

  return (
    <form
      className="fp-acct-edit"
      aria-label={`Edit account ${account.effective_name}`}
      onSubmit={(e) => void handleSubmit(e)}
      onKeyDown={handleKeyDown}
    >
      <div className="fp-acct-edit-header">
        <strong>Sync-Safe Account Settings — {account.effective_name}</strong>
        <span className="fp-kpi-sub">
          Synced name: <code>{account.name}</code>
          {account.account_suffix ? ` • ${account.account_suffix}` : ''}
        </span>
      </div>

      {errorMsg && (
        <div role="alert" className="fp-alert fp-alert--danger">
          {errorMsg}
        </div>
      )}

      <div className="fp-acct-edit-grid">
        <div className="fp-acct-edit-field">
          <label htmlFor={nameId}>Custom Nickname</label>
          <input
            ref={nicknameInputRef}
            id={nameId}
            type="text"
            className="fp-input"
            maxLength={80}
            value={displayName}
            placeholder={account.name}
            onChange={(e) => setDisplayName(e.target.value)}
            disabled={saving || !canEdit}
          />
          <span className="fp-kpi-sub">Preserved across syncs. Leave blank to use synced name.</span>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={typeId}>Account Type</label>
          <select
            id={typeId}
            className="fp-select"
            value={accountType}
            onChange={(e) => handleTypeChange(e.target.value as AccountType)}
            disabled={saving || !canEdit}
          >
            {ACCOUNT_TYPE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={bucketId}>Tax Bucket</label>
          <select
            id={bucketId}
            className="fp-select"
            value={taxBucket}
            onChange={(e) => setTaxBucket(e.target.value as TaxBucket)}
            disabled={saving || !canEdit}
          >
            {TAX_BUCKET_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>

        <div className="fp-acct-edit-field">
          <label htmlFor={instId}>Move to Institution</label>
          <select
            id={instId}
            className="fp-select"
            value={institutionId}
            onChange={(e) => setInstitutionId(e.target.value)}
            disabled={saving || !canEdit}
          >
            {instOptions.map((opt) => (
              <option key={opt.id} value={opt.id}>
                {opt.name}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="fp-acct-edit-footer">
        <label htmlFor={nwId} className="fp-acct-checkbox">
          <input
            id={nwId}
            type="checkbox"
            checked={includeInNetWorth}
            onChange={(e) => setIncludeInNetWorth(e.target.checked)}
            disabled={saving || !canEdit}
          />
          <span>Include in Net Worth totals</span>
        </label>

        <div className="fp-controls fp-wrap">
          <button
            type="button"
            className="fp-btn"
            aria-disabled={saving || !canEdit}
            onClick={() => void handleResetOverrides()}
          >
            <RotateCcw size={12} aria-hidden="true" /> Reset Overrides
          </button>
          <button type="button" className="fp-btn" disabled={saving} onClick={onCancel}>
            Cancel
          </button>
          <button type="submit" className="fp-btn fp-btn--primary" aria-disabled={saving || !canEdit}>
            {saving ? 'Saving…' : 'Save'}
          </button>
        </div>
      </div>
    </form>
  );
};
